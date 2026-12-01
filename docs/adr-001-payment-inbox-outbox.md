# ADR-001: Thiết kế lại luồng thanh toán bằng Inbox và Transactional Outbox

- **Trạng thái:** Đã triển khai: Outbox (mục 8), Inbox (mục 9)
- **Ngày:** 2026-11-25
- **Phạm vi:** `app/services/payment_service.py`, `app/api/routers/payments.py`, `app/integrations/vnpay.py`, `app/repositories/`
- **Sửa lỗi:** #6 (webhook làm việc nặng ngay trong request), #8 (lệnh hoàn tiền có thể bị mất)

## 1. Bối cảnh

Luồng hiện tại là giữ chỗ rồi thanh toán: đơn `held` được cổng thanh toán (mock, VNPay) báo kết quả qua webhook/IPN hoặc trang return. Kết quả được chốt trong `PaymentService._settle`:

1. `_apply` mở một transaction: ghi `transactions`, chuyển trạng thái đơn, bán N vé, sinh N mã QR.
2. Nếu tiền về mà không chốt được đơn (`refund_pending`), commit dòng `refund/pending` rồi **gọi ngay** `gateway.refund()` qua HTTP (timeout 10 s), sau đó ghi kết quả.

Khách huỷ đơn đã trả (`refund_order`) đi theo đúng mẫu đó: commit `paid → refunded` + `refund/pending`, gọi cổng, ghi kết quả.

### 1.1. Lỗi #6: webhook làm việc nặng ngay trong request

| Hiện tượng | Vị trí | Hậu quả |
|---|---|---|
| Request webhook chạy cả `_apply` lẫn lời gọi hoàn tiền | `payments.py:67`, `payments.py:88`, `payment_service.py:142` | IPN của VNPay có thể quá hạn chờ, cổng gửi lại; hết lượt gửi lại thì tiền đã thu mà đơn vẫn `held`, rồi bị sweeper chuyển `expired` |
| Lỗi DB tạm thời trả 500 về cổng | `database_policy.run` hết lượt thử lại | Việc giao lại phụ thuộc chính sách của cổng, hệ thống không kiểm soát |
| Trang return và IPN cùng chạy `_apply` | `payments.py:108` | Ràng buộc unique giữ kết quả đúng nhưng tốn gấp đôi kết nối; khách chờ redirect tới 10 s nếu phải hoàn tiền |
| Webhook trùng vẫn mở UoW, đọc, thử INSERT | `payment_service.py:164-175` | Tốn tài nguyên DB lúc tải cao |

### 1.2. Lỗi #8: lệnh hoàn tiền không bền

| Hiện tượng | Vị trí | Hậu quả |
|---|---|---|
| Commit `refund/pending` rồi mới gọi cổng, ngoài transaction | `payment_service.py:143-146`, `233-236` | Tiến trình chết giữa hai bước thì dòng `refund/pending` nằm đó mãi; docstring nói "để đối soát" nhưng **không có job đối soát nào** |
| `refund/failed` không được thử lại | `_refund` | Khách thấy đơn `refunded` nhưng không nhận lại tiền |
| Khoá unique `(provider, payment_id, type, status)` | `models.py:170` | Lần thất bại thứ hai không ghi được, `record()` âm thầm trả `False` |
| `vnp_RequestId = uuid4()` | `vnpay.py:150` | Gọi lại không idempotent; nếu VNPay đã hoàn mà ghi kết quả lỗi thì thử lại thành **hoàn tiền hai lần** |

### 1.3. Thiếu số đo

Không lưu thời điểm webhook tới và thời điểm vé được xuất, nên báo cáo không đo được độ trễ webhook → QR.

## 2. Quyết định

Tách việc **nhận** sự kiện thanh toán khỏi việc **xử lý** nó, và tách việc **quyết định** gọi hệ thống ngoài khỏi việc **thực hiện** lời gọi đó:

1. **Inbox** (`payment_inbox`): webhook, IPN và trang return chỉ kiểm chữ ký, ghi nguyên văn sự kiện vào inbox với ràng buộc unique, rồi trả lời ngay. Một worker xử lý `_apply` sau đó.
2. **Transactional Outbox** (`payment_outbox`): lệnh hoàn tiền và sự kiện "vé đã xuất" được ghi vào outbox **trong cùng transaction** với thay đổi trạng thái đơn. Một relay gửi đi, thử lại có backoff, và chống gửi trùng bằng khoá idempotency.
3. Cả hai bảng có timestamp đủ để đo độ trễ từng chặng.

Worker và relay dùng lại khung của `OrderRequestWorker` (Competing Consumers, `FOR UPDATE SKIP LOCKED`, `wakeup` + polling, `attempts` + giới hạn).

## 3. Thiết kế chi tiết

### 3.1. Lược đồ

```text
payment_inbox
  id               PK
  provider         VARCHAR(30)
  payment_id       VARCHAR(64)
  event_key        VARCHAR(40)      -- "payment:succeeded" | "payment:failed"
  raw              TEXT             -- nguyên văn đã kiểm chữ ký (headers + body / query)
  status           VARCHAR(20)      -- pending | done | failed
  attempts         INT DEFAULT 0
  last_error       TEXT NULL
  received_at      TIMESTAMP
  next_attempt_at  TIMESTAMP
  processed_at     TIMESTAMP NULL
  UNIQUE (provider, payment_id, event_key)
  INDEX  (status, next_attempt_at)

payment_outbox
  id               PK
  kind             VARCHAR(30)      -- refund | tickets_issued
  order_id         FK orders.id
  provider         VARCHAR(30)
  payment_id       VARCHAR(64)
  amount           NUMERIC(14,2)
  payload          TEXT (JSON)      -- lý do, payment_raw cho VNPay, ticket_ids...
  status           VARCHAR(20)      -- pending | sent | dead
  attempts         INT DEFAULT 0
  last_error       TEXT NULL
  created_at       TIMESTAMP
  next_attempt_at  TIMESTAMP
  sent_at          TIMESTAMP NULL
  UNIQUE (kind, provider, payment_id)  -- một lệnh hoàn / một sự kiện xuất vé cho mỗi giao dịch
  INDEX  (status, next_attempt_at)
```

Bảng `transactions` giữ nguyên vai trò sổ cái chỉ ghi thêm; `refund/succeeded` vẫn chỉ được ghi một lần, còn các lần thử thất bại nằm ở `payment_outbox.attempts` / `last_error`.

### 3.2. Luồng nhận webhook (Inbox)

```mermaid
sequenceDiagram
    participant G as Cổng (VNPay/mock)
    participant R as Router /payments
    participant DB as PostgreSQL
    participant W as Inbox worker
    G->>R: IPN / webhook / return
    R->>R: parse_webhook (kiểm chữ ký)
    R->>DB: INSERT payment_inbox ON CONFLICT DO NOTHING RETURNING id
    R-->>G: 00 (mới) / 02 (trùng) / 97 (sai chữ ký)
    R->>W: wakeup()
    W->>DB: SELECT ... FOR UPDATE SKIP LOCKED
    W->>DB: _apply + ghi outbox + processed_at (một transaction)
```

- Phát hiện trùng bằng `RETURNING id`, không dùng `rowcount` (psycopg báo -1, xem CLAUDE.md).
- Trả `"01"` khi không có dòng `payment/pending` tương ứng: tra nhanh trước khi INSERT.
- **Đánh đổi:** VNPay muốn `"04"` khi sai số tiền. Với inbox, hệ thống trả `"00"` vì sự kiện đã được ghi bền; sai số tiền vẫn đi qua nhánh hoàn tiền như hiện nay.
- Trang return chỉ ghi inbox rồi redirect tới `PAYMENT_RETURN_URL/{order_id}`. Frontend đã poll `GET /orders/{id}` mỗi 3 s khi đơn `held`, nên khách vẫn thấy `paid` gần như ngay.

### 3.3. Inbox worker

```text
loop:
  with uow:
    rows = SELECT * FROM payment_inbox
           WHERE status='pending' AND next_attempt_at <= now
           ORDER BY id LIMIT n FOR UPDATE SKIP LOCKED
    for row:
      outcome = _apply(event_from(row))       # như hiện nay, nhưng không gọi cổng
      UPDATE payment_inbox SET status='done', processed_at=now WHERE id=row.id
    commit
  lỗi nghiệp vụ / bất ngờ → transaction khác: attempts += 1,
      next_attempt_at = now + backoff(attempts); đủ MAX thì status='failed' + log cảnh báo
```

`_apply` vẫn giữ mọi chuyển trạng thái là `UPDATE ... WHERE status = '<from>'` có điều kiện, nên chạy lại an toàn.

### 3.4. Ghi outbox trong transaction nghiệp vụ

| Nơi | Trước | Sau |
|---|---|---|
| `_apply`, nhánh `refund_pending` | ghi `refund/pending`, commit, gọi `gateway.refund` | ghi `refund/pending` **và** `outbox(kind='refund')` rồi commit |
| `_apply`, nhánh `paid` | bán vé, commit | bán vé **và** `outbox(kind='tickets_issued')` rồi commit |
| `_begin_refund` (khách huỷ) | commit, `refund_order` gọi cổng | ghi `outbox(kind='refund')` cùng transaction; `refund_order` trả ngay |

`PaymentService` không còn gọi `gateway.refund` ở bất kỳ đường request nào.

### 3.5. Outbox relay

```text
loop:
  with uow:                           # transaction 1: nhận việc
    row = SELECT ... WHERE status='pending' AND next_attempt_at <= now
          FOR UPDATE SKIP LOCKED LIMIT 1
    UPDATE SET attempts = attempts + 1,
               next_attempt_at = now + lease      # cho thuê, tránh relay khác lấy trùng
    commit
  gửi đi (ngoài transaction):
    refund         → gateway.refund(..., request_id=f"rf{row.id}")
    tickets_issued → (hiện tại) chỉ ghi log / về sau là email, thông báo
  with uow:                           # transaction 2: ghi kết quả
    thành công → status='sent', sent_at=now; refund thì ghi transactions refund/succeeded
    thất bại   → last_error, next_attempt_at = now + backoff(attempts);
                 attempts >= MAX → status='dead' + log cảnh báo để xử lý tay
```

**Chống hoàn tiền hai lần** (giao hàng *at-least-once* nên phía nhận phải idempotent):

1. `vnp_RequestId` cố định theo dòng outbox (`rf{outbox_id}`) thay cho `uuid4()`; `VNPayGateway.refund` nhận thêm tham số `request_id`.
2. Từ lần thử thứ hai, gọi `querydr` của VNPay trước; nếu giao dịch đã được hoàn thì chỉ ghi `sent` mà không gửi lại.
3. Mock gateway lưu lệnh hoàn theo `request_id` để test được tính idempotent.

### 3.6. Cấu hình mới (`app/config.py`)

| Biến | Mặc định | Ý nghĩa |
|---|---|---|
| `PAYMENT_INBOX_WORKERS` | 1 | số luồng worker inbox mỗi tiến trình; tests đặt 0 |
| `PAYMENT_OUTBOX_WORKERS` | 1 | số luồng relay mỗi tiến trình; tests đặt 0 |
| `PAYMENT_OUTBOX_POLL_SECONDS` | 1 | relay ngủ tối đa chừng này khi không có việc |
| `PAYMENT_OUTBOX_RETRY_BASE_SECONDS` | 5 | backoff base × 2^(n-1), tối đa 15 phút |
| `PAYMENT_INBOX_MAX_ATTEMPTS` | 5 | quá số này thì inbox `failed` |
| `PAYMENT_OUTBOX_MAX_ATTEMPTS` | 8 | quá số này thì outbox `dead` |
| `PAYMENT_OUTBOX_LEASE_SECONDS` | 60 | thời gian giữ việc khi đang gọi cổng |

### 3.7. Đo độ trễ

```sql
-- webhook tới → vé xuất (p50, p95)
SELECT percentile_cont(ARRAY[0.5, 0.95]) WITHIN GROUP (ORDER BY i.processed_at - i.received_at)
FROM payment_inbox i WHERE i.status = 'done';

-- chờ trong hàng đợi refund
SELECT percentile_cont(0.95) WITHIN GROUP (ORDER BY sent_at - created_at)
FROM payment_outbox WHERE kind = 'refund' AND status = 'sent';

-- việc tồn đọng / chết cần báo động
SELECT kind, status, count(*) FROM payment_outbox GROUP BY 1, 2;
```

## 4. Các phương án đã cân nhắc

| Phương án | Lý do không chọn |
|---|---|
| Giữ nguyên, thêm job đối soát quét `refund/pending` | Vá được #8 một phần nhưng không sửa #6; vẫn không idempotent (`uuid4`), vẫn vướng khoá unique khi ghi lần thất bại thứ hai |
| Gọi cổng hoàn tiền **trong** transaction | Vi phạm nguyên tắc hiện có: cổng chậm giữ khoá và kết nối DB |
| Hàng đợi ngoài (Redis/RabbitMQ) như `phase2-architecture.drawio` | Không ghi nguyên tử được cùng transaction nghiệp vụ (vấn đề dual-write); thêm hạ tầng trong khi PostgreSQL đã có sẵn `SKIP LOCKED` và dự án đã dùng mẫu này cho `order_requests` |
| Chỉ Outbox, không Inbox | Sửa được #8 nhưng webhook vẫn làm việc nặng trong request (#6) |

## 5. Hệ quả

**Tích cực**
- Webhook trả lời trong vài ms, chỉ một INSERT; webhook trùng là một INSERT bị bỏ qua.
- Không còn lời gọi cổng thanh toán trong request nào.
- Lệnh hoàn tiền sống sót qua sự cố tiến trình; có thử lại, có trạng thái `dead` để xử lý tay.
- Không hoàn tiền hai lần nhờ `request_id` cố định và `querydr`.
- Có số đo độ trễ webhook → QR cho báo cáo.

**Tiêu cực / cần chấp nhận**
- Nhất quán cuối cùng: giữa lúc IPN được ghi và lúc worker xử lý, đơn vẫn `held`. Khoảng này thường dưới 1 s nhờ `wakeup`; frontend đã poll nên khách không phải làm gì.
- Đơn có thể hết hạn giữ chỗ trong khoảng chờ đó nếu tiền về sát giờ; khi ấy nhánh `refund_pending` hoàn tiền tự động như hiện nay. Có thể cân nhắc chốt theo `received_at` thay cho `now` để công bằng với khách.
- IPN luôn trả `"00"` thay vì `"04"` khi sai số tiền.
- Thêm hai bảng, hai loại luồng nền và cần giám sát hàng tồn.
- `init_db` chỉ chạy `create_all`: cần reset DB và seed lại sau khi đổi `models.py`.

## 6. Kế hoạch triển khai

1. **Outbox** (sửa #8, không đổi hợp đồng với cổng): bảng `payment_outbox`, repository, relay, `request_id` cố định cho VNPay và mock, bỏ lời gọi `_refund` trong `_settle` và `refund_order`.
2. **Inbox** (sửa #6): bảng `payment_inbox`, router chỉ ghi inbox, worker xử lý `_apply`, trang return chỉ ghi rồi redirect.
3. Khởi động / dừng worker và relay trong `app/main.py` (lifespan) cạnh `HoldSweeper` và `OrderRequestWorker`.
4. Cập nhật CLAUDE.md (mục Payments) và README.

## 7. Kiểm thử

**SQLite (`TestClient`, worker = 0, gọi `drain()`):**
- Webhook trùng: lần hai trả `duplicate`/`"02"`, inbox chỉ có một dòng.
- Webhook hợp lệ → `drain()` inbox → đơn `paid`, có outbox `tickets_issued`.
- Tiền về sau khi hết hạn → outbox `refund` → relay gửi, `transactions` có `refund/succeeded`.
- Cổng hoàn tiền lỗi hai lần rồi thành công → `attempts = 3`, `sent`, chỉ một `refund/succeeded`.
- Mô phỏng "chết" sau commit, trước khi gửi: dòng outbox vẫn `pending` và được relay gửi ở lượt sau.
- Vượt `MAX_ATTEMPTS` → `dead`.

**PostgreSQL (`test_postgres_concurrency.py`):**
- Nhiều relay song song trên cùng tập outbox: mỗi lệnh hoàn được gửi đúng một lần.
- IPN và trang return tới cùng lúc: một dòng inbox, một lần `_apply`.
- Nhiều inbox worker song song: bất biến kho `remaining + held/paid == total_quantity` vẫn đúng.

## 8. Ghi chú triển khai Outbox

Đã làm (bước 1 của mục 6):

- Bảng `payment_outbox` (`app/repositories/models.py`), `PaymentOutboxRepository` (`claim_next`, `mark_sent`, `mark_retry`, `mark_dead`), relay `app/outbox_relay.py` dùng lại vòng lặp `OrderRequestWorker`.
- `PaymentService`: `_request_refund` ghi `refund/pending` và outbox trong transaction nghiệp vụ; `relay_next()` / `drain_outbox()`; `refund_order` và webhook không còn gọi cổng.
- `attempts` là mã rào: relay chỉ ghi được kết quả nếu dòng vẫn đúng lần thử nó đã nhận, nên relay chậm quá hạn thuê không ghi đè kết quả của relay mới.
- `request_id = refund:{provider}:{payment_id}` cho mọi lần gửi; VNPay dùng `md5(request_id)` (32 ký tự) làm `vnp_RequestId`, mock trả cùng `refund_id` cho cùng `request_id`.
- Sổ `transactions` chỉ nhận kết quả cuối của lệnh hoàn: `refund/succeeded`, hoặc `refund/failed` khi dòng outbox thành `dead`. Các lần thất bại giữa chừng nằm ở `attempts` / `last_error`.

Khác với thiết kế ở mục 3.5:

- **Chưa gọi `querydr`.** Chống hoàn hai lần hiện chỉ dựa vào `vnp_RequestId` cố định. Cần kiểm tra trên sandbox VNPay xem yêu cầu trùng mã bị từ chối với mã lỗi nào; nếu cổng trả lỗi "trùng" cho một lệnh đã hoàn thành công trước đó thì relay sẽ thử lại tới `dead` (an toàn về tiền, nhưng cần xử lý tay). Bổ sung `querydr` trước lần thử thứ hai sẽ loại bỏ trường hợp này.
- `tickets_issued` hiện chỉ ghi log `outbox_latency`; chưa có hệ thống nhận.

Kiểm thử: `tests/test_payment_service.py` (repo giả: backoff, bỏ cuộc, chết sau khi nhận việc, relay cũ không ghi đè), `tests/test_payment_outbox.py` (SQL thật trên SQLite), `tests/test_postgres_concurrency.py::test_competing_relays_send_each_refund_once` (8 relay song song trên PostgreSQL, mỗi lệnh hoàn tới cổng đúng một lần).

## 9. Ghi chú triển khai Inbox

Đã làm (bước 2–3 của mục 6):

- Bảng `payment_inbox` (`app/repositories/models.py`), `PaymentInboxRepository` (`add` = `INSERT ... ON CONFLICT DO NOTHING RETURNING id`, `claim_next` = `FOR UPDATE SKIP LOCKED`, `mark_done` / `mark_retry` / `mark_failed` có điều kiện `status = 'pending' AND attempts = :đã đọc`).
- `PaymentService.receive_webhook` / `receive_return`: kiểm chữ ký, tra `payment/pending` (không có → `NotFound`, IPN trả `"01"`), ghi inbox, trả `WebhookReceipt(order_id, "accepted" | "duplicate")`. Webhook POST trả `{"result", "order_id"}`; IPN trả `"00"` / `"02"`; trang return ghi inbox rồi redirect.
- `PaymentService.process_next_inbox`: nhận một sự kiện, chạy `_apply_in` (phần thân `_apply` cũ, không tự commit) và `mark_done(result)` trong **một** transaction. Lỗi nghiệp vụ → `failed` ngay; lỗi bất ngờ → `attempts += 1`, `next_attempt_at = now + base × 2^(n-1)`, quá `PAYMENT_INBOX_MAX_ATTEMPTS` thì `failed`; `DatabaseUnavailable` → để worker nghỉ, sự kiện vẫn `pending`.
- `app/inbox_worker.py` dùng lại vòng lặp `OrderRequestWorker`, chạy `PAYMENT_INBOX_WORKERS` luồng, được đánh thức qua `on_inbox`; khởi động trong lifespan của `app/main.py`.
- Bảng có thêm `order_id`, `amount` (để dựng lại `PaymentEvent` không cần parse lại `raw`) và `result` (kết quả chốt, phục vụ đối soát và đo đạc). Log `payment_inbox_done ... inbox_latency=` cho từng sự kiện.

Khác với thiết kế ở mục 3:

- Worker lấy **một** sự kiện mỗi transaction thay vì một lô, để một sự kiện lỗi không kéo cả lô rollback.
- Không cần hạn thuê như outbox: việc chốt đơn chỉ chạm DB, nên khóa dòng (`FOR UPDATE`) giữ tới hết transaction là đủ; tiến trình chết thì rollback và khóa tự nhả.
- Đơn vẫn chốt theo `now` của worker, chưa theo `received_at` (mục 5).

Kiểm thử: `tests/test_payment_inbox.py` (webhook chỉ ghi inbox, trùng là một INSERT bị bỏ qua, thử lại có backoff và rollback sạch, `failed` sau số lần tối đa, sai số tiền → lệnh hoàn), các test luồng đặt vé / VNPay / nhiều cổng gọi `drain_inbox()`, `tests/test_postgres_concurrency.py::test_competing_inbox_workers_apply_each_event_once` (8 worker song song trên PostgreSQL) và `test_duplicate_webhooks_in_parallel_apply_once` (8 webhook trùng song song → một dòng inbox).
