# Báo cáo kiểm tải hệ thống đặt vé concert

Đợt kiểm tải ngày **04/12/2026** dùng nhánh `main` tại commit `d45c1b0`. API chạy trên Windows với một Uvicorn worker và PostgreSQL 17 trong Docker. S0 dùng một tiến trình Locust. Các lượt khác dùng một master và bốn worker. Mỗi lượt dùng một cơ sở dữ liệu riêng. Pool mặc định của đợt đo là 20 và overflow là 10. S9 thay đổi pool, giữ overflow ở 10. Runner dùng thanh toán mock và tắt rate limit, load shedding theo cấu hình kiểm tải.

**Kết quả tổng quan.** Đã có kết quả **28/28 lượt**, trong đó **1 lượt đạt** và **27 lượt trượt** theo runner. Đối soát tồn kho đạt ở **28/28 lượt**. Pytest đạt 207 bài, gồm 15 bài đồng thời trên PostgreSQL. Các kịch bản ngoài S9 chạy một lượt, còn S9 chạy ba lượt mỗi cấu hình. Lượt S9 phễu mua vé thứ hai với pool 10 được chạy lại sau khi tiến trình bị gián đoạn. Báo cáo dùng kết quả của lần chạy hoàn tất.

## 1. Kịch bản

| Mã | Tải cấu hình | Hành vi kiểm tra |
| --- | --- | --- |
| S0 | 10 người, 60 giây | Giữ vé, thanh toán mock, cấp QR và hủy hoàn tiền. |
| S1 | 3.000 người, 120 giây | Đọc concert và hạng vé. |
| S2 | 3.000 người, 60 giây | Gửi yêu cầu giữ đồng loạt vào một hạng có 500 vé. |
| S3 | 1.000 người, 10 phút | Xem, giữ vé, bỏ 20% đơn và mô phỏng thanh toán. |
| S4 | 500 người, 160 giây | Giữ vé rồi chờ hết hạn, đo thời gian thu hồi kho. |
| S5 | 500 người, 120 giây | Gửi ba yêu cầu song song cùng khóa idempotency. |
| S6 | 200 người, 180 giây | Gửi đồng thời các yêu cầu hủy, hoàn tiền và thanh toán sát hạn. |
| S7 | 300 người, 120 giây | Gửi năm webhook giống nhau cho mỗi giao dịch. |
| S8 | 300 người, 30 phút | So sánh p95, RAM và kết nối DB giữa 5 phút đầu và cuối. |
| S9 | 18 lượt, 3 lượt mỗi cấu hình | Mở bán và phễu mua vé với pool 5, 10 và 20. |
| S10 | 1.000 người, 10 phút | Dừng PostgreSQL khoảng 10 giây ở giây thứ 180 để đo phục hồi. |

## 2. Hiệu năng và khả năng chịu tải

Thông lượng là số lượt gửi HTTP trong pha steady chia cho thời lượng steady. Tỷ lệ lỗi dùng cờ lỗi của Locust. Các mẫu QUEUE, INBOX, VERIFY và SWEEPER được đo riêng. Độ trễ dùng phân vị nearest-rank. Bảng dùng khoảng nhỏ nhất–lớn nhất khi có nhiều lượt.

| Kịch bản / cấu hình | Lượt đo | Người dùng thực tế | HTTP req/s | Lỗi HTTP (%) | Lượt ≤ 1% | Kết quả runner |
| --- | --- | --- | --- | --- | --- | --- |
| S0 | 1 | 10 | 31,43 | 0,00 | 1/1 | PASS × 1 |
| S1 | 1 | 3.000 | 948,93 | 0,00 | 1/1 | FAIL × 1 |
| S2 | 1 | 3.000 | 107,92 | 38,10 | 0/1 | FAIL × 1 |
| S3 | 1 | 1.000 | 233,83 | 0,42 | 1/1 | FAIL × 1 |
| S4 | 1 | 500 | 112,70 | 0,03 | 1/1 | FAIL × 1 |
| S5 | 1 | 500 | 146,42 | 6,00 | 0/1 | FAIL × 1 |
| S6 | 1 | 200 | 36,56 | 16,35 | 0/1 | FAIL × 1 |
| S7 | 1 | 300 | 33,68 | 1,86 | 0/1 | FAIL × 1 |
| S8 | 1 | 300 | 311,50 | 0,00 | 1/1 | FAIL × 1 |
| S9 flash/5 | 3 | 3.000 | 107,53–108,70 | 37,70–38,15 | 0/3 | FAIL × 3 |
| S9 flash/10 | 3 | 3.000 | 106,32–108,35 | 37,90–38,71 | 0/3 | FAIL × 3 |
| S9 flash/20 | 3 | 3.000 | 105,33–110,05 | 37,20–38,70 | 0/3 | FAIL × 3 |
| S9 funnel/5 | 3 | 1.000 | 193,81–196,88 | 0,52–0,63 | 3/3 | FAIL × 3 |
| S9 funnel/10 | 3 | 1.000 | 223,01–238,60 | 0,39–0,45 | 3/3 | FAIL × 3 |
| S9 funnel/20 | 3 | 1.000 | 247,38–253,30 | 0,35–0,41 | 3/3 | FAIL × 3 |
| S10 | 1 | 1.000 | 229,28 | 1,69 | 0/1 | FAIL × 1 |

S1 đạt 948,93 lượt gửi/giây và có 0 lỗi HTTP. p95 đọc cao nhất là **2.276,51 ms**, vượt ngưỡng 300 ms.

S2 có **2.467** mẫu mất phản hồi và p95 `POST /orders` là **2.988,70 ms**, vượt ngưỡng 1.000 ms. [Xem phụ lục từng endpoint](#phụ-lục-số-đo-theo-endpoint).

## 3. Đúng đắn dưới tranh chấp

- SQL đối soát kho đạt **28/28 lượt**. Kiểm tra cân bằng lượng vé còn, vé giữ và vé đã bán, liên kết vé–đơn và mã QR của vé đã bán.
- S2 giữ đúng **500/500 vé** ở hạng mở bán.
- S5 không phát hiện đơn trùng theo khóa idempotency trong PostgreSQL. Locust ghi nhận 370 nhóm retry thiếu phản hồi cần thiết.
- S6 ghi nhận 300 lời gọi cổng hoàn tiền mock. Đối chiếu giao dịch xác nhận mỗi khoản hoàn tiền khớp một lời gọi.
- S7 ghi nhận 300 đơn đã thanh toán và 300 vé đã bán, không phát hiện giao dịch trùng.

## 4. Phân loại lỗi

Bảng cộng các lượt theo cấu hình, chỉ dùng mẫu HTTP trong pha steady. Mã 0 nghĩa là Locust chưa nhận được mã HTTP. Một số mẫu chỉ có `unexpected 0` nên được ghi ở cột mất phản hồi còn lại.

| Kịch bản / cấu hình | 503 | 5xx khác | Từ chối kết nối | Timeout nhận diện | Mất phản hồi còn lại | Lỗi khác | 400/409 nghiệp vụ được chấp nhận |
| --- | --- | --- | --- | --- | --- | --- | --- |
| S0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| S1 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| S2 | 0 | 0 | 0 | 0 | 2.467 | 0 | 0 |
| S3 | 0 | 0 | 510 | 0 | 85 | 0 | 18.151 |
| S4 | 0 | 0 | 0 | 0 | 6 | 0 | 0 |
| S5 | 0 | 0 | 0 | 0 | 1.055 | 0 | 0 |
| S6 | 0 | 0 | 0 | 0 | 1.076 | 0 | 2.345 |
| S7 | 0 | 0 | 0 | 0 | 75 | 0 | 0 |
| S8 | 0 | 0 | 0 | 0 | 0 | 0 | 117.347 |
| S9 flash/5 | 0 | 0 | 0 | 0 | 7.383 | 0 | 0 |
| S9 flash/10 | 0 | 0 | 0 | 0 | 7.394 | 0 | 0 |
| S9 flash/20 | 0 | 0 | 0 | 0 | 7.360 | 0 | 0 |
| S9 funnel/5 | 0 | 0 | 1.704 | 0 | 307 | 0 | 37.233 |
| S9 funnel/10 | 0 | 0 | 1.480 | 0 | 229 | 0 | 53.736 |
| S9 funnel/20 | 0 | 0 | 1.424 | 0 | 230 | 0 | 60.477 |
| S10 | 1.768 | 0 | 479 | 0 | 78 | 0 | 16.665 |

## 5. Tài nguyên

CPU có thể vượt 100% khi dùng nhiều lõi. Các cột biểu diễn khoảng đỉnh quan sát trong pha steady qua từng lượt, riêng pool timeout là số lần được ghi log.

| Kịch bản / cấu hình | CPU API (%) | RAM API (MiB) | CPU DB (%) | RAM DB (MiB) | Kết nối PG | Chờ khóa PG | Deadlock PG | Pool timeout |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| S0 | 64,5 | 115,3 | 25,7 | 91,3 | 11 | 0 | 0 | 0 |
| S1 | 136,8 | 385,7 | 16,3 | 86,3 | 6 | 0 | 0 | 0 |
| S2 | 156,0 | 372,2 | 73,7 | 135,0 | 26 | 1 | 0 | 0 |
| S3 | 166,4 | 676,5 | 74,0 | 222,7 | 31 | 2 | 0 | 0 |
| S4 | 256,8 | 188,9 | 85,7 | 176,9 | 31 | 1 | 0 | 0 |
| S5 | 214,5 | 488,3 | 59,9 | 164,8 | 32 | 29 | 0 | 0 |
| S6 | 149,0 | 346,9 | 48,8 | 197,9 | 31 | 29 | 0 | 0 |
| S7 | 193,9 | 232,5 | 51,8 | 162,6 | 30 | 1 | 0 | 0 |
| S8 | 162,9 | 495,1 | 75,2 | 148,2 | 31 | 2 | 0 | 0 |
| S9 flash/5 | 173,4–312,3 | 373,4–375,3 | 95,8–97,5 | 130,8–151,4 | 16 | 1–2 | 0 | 0 |
| S9 flash/10 | 162,3–424,2 | 367,3–374,3 | 76,5–92,2 | 211,0–221,0 | 21 | 1 | 0 | 0 |
| S9 flash/20 | 206,4–359,6 | 365,0–371,2 | 51,4–57,5 | 182,2–207,7 | 27–31 | 1–2 | 0 | 0 |
| S9 funnel/5 | 168,9–236,5 | 481,7–551,6 | 110,2–115,3 | 179,2–202,4 | 16–17 | 2 | 0 | 0 |
| S9 funnel/10 | 166,4–221,5 | 643,8–696,9 | 75,0–84,9 | 135,1–226,3 | 21–22 | 2–3 | 0 | 0 |
| S9 funnel/20 | 163,4–406,4 | 710,5–753,3 | 62,5–69,7 | 238,1–273,0 | 28–31 | 2 | 0 | 0 |
| S10 | 238,7 | 720,1 | 72,7 | 243,1 | 31 | 2 | 0 | 0 |

**S8** ghi nhận 0 lỗi HTTP trong 30 phút. Trung vị RSS API đổi từ **158,8 lên 469,0 MiB** và trung vị kết nối PG đổi từ **24 xuống 21** trong 5 phút đầu và cuối. p95 giảm ở các endpoint có mẫu trong cả hai cửa sổ.

## 6. Khả năng mở rộng

S9 đo trên một API worker. Mỗi hàng dùng trung bình của các lượt đã hoàn thành. CPU DB biểu diễn khoảng của các đỉnh từng lượt.

| Workload | Pool + overflow | Lượt đã đo | HTTP req/s | p95 POST /orders (ms) | Lỗi HTTP (%) | CPU DB đỉnh (%) |
| --- | --- | --- | --- | --- | --- | --- |
| flash | 5 + 10 | 3/3 | 107,96 | 3.230,94 | 37,99 | 95,81–97,54 |
| flash | 10 + 10 | 3/3 | 107,60 | 3.071,51 | 38,18 | 76,51–92,24 |
| flash | 20 + 10 | 3/3 | 107,91 | 2.743,84 | 37,90 | 51,43–57,50 |
| funnel | 5 + 10 | 3/3 | 195,63 | 7.005,43 | 0,57 | 110,22–115,33 |
| funnel | 10 + 10 | 3/3 | 229,67 | 6.283,60 | 0,41 | 75,04–84,93 |
| funnel | 20 + 10 | 3/3 | 249,52 | 5.707,26 | 0,37 | 62,51–69,72 |

Từ pool 5 đến pool 20, thông lượng phễu mua vé đổi từ **195,63 thành 249,52 req/s** và p95 gửi yêu cầu đặt vé đổi từ **7.005,43 thành 5.707,26 ms**. [Số liệu từng lượt](../../loadtest/results/full_dto_ramp_20261204/scalability.csv) · [Biểu đồ S9](../../loadtest/results/full_dto_ramp_20261204/scalability.svg)

## 7. Chịu lỗi và phục hồi

Cửa sổ sự cố bắt đầu khi yêu cầu dừng DB và kết thúc 15 giây sau khi DB sẵn sàng. Mốc phục hồi dùng phản hồi HTTP thành công đầu tiên sau `db_ready`.

| Lượt | Yêu cầu dừng → 503 (s) | Xác nhận dừng → 503 (s) | 503 trước xác nhận dừng | DB sẵn sàng → HTTP thành công (s) | Lỗi bất thường trong sự cố | Lỗi ngoài sự cố (%) | Kho |
| --- | --- | --- | --- | --- | --- | --- | --- |
| S10 · lượt 1 | 0,657 | 0,003 | 396 | 0,027 | 0 | 0,42 | Đạt |

Bộ đánh giá ghi nhận 1.768 phản hồi 503 có `Retry-After` và circuit breaker mở rồi đóng. S10 đạt các tiêu chí phục hồi. Kết quả tổng vẫn trượt vì độ trễ và tỷ lệ thanh toán Locust quan sát được.

## 8. Độ trễ nghiệp vụ

- **Hồi kho S4.** SQL thấy kho hồi đủ sau 0,97 giây tính từ hạn giữ cuối. Phép đo SWEEPER có p95 2,02 giây.
- **Giữ vé S2.** p95 từ lúc gửi yêu cầu đến khi Locust đọc kết quả cuối là 25,45 giây.
- **Giữ vé S3.** p95 từ lúc gửi yêu cầu đến khi Locust đọc kết quả cuối là 48,14 giây.
- **Webhook đến QR S3.** Log sự kiện ghi 3.237 mẫu, p95 **143,53 giây**.
- **Webhook đến QR S8.** Log sự kiện ghi 4.280 mẫu, p95 **14,31 giây**.
- **Webhook đến QR S10.** Log sự kiện ghi 3.095 mẫu, p95 **137,19 giây**.
- **Chốt thanh toán S3.** Locust hết thời gian chờ ở 3.455 lượt hỏi. Sau khi hàng đợi được xử lý, PostgreSQL ghi 3.237 đơn đã thanh toán trong 4.477 đơn giữ, khoảng 72,3%.

## Kết luận

Đối soát kho đạt ở 28/28 lượt. Tải đọc S1 vượt mục tiêu p95 và S2 mất phản hồi ở tải mở bán đồng thời. S3 cho thấy thời gian chốt thanh toán tăng khi hàng đợi tích tụ. S10 xác nhận hệ thống phục hồi sau sự cố PostgreSQL.

Thư mục log lưu báo cáo Locust, cấu hình và dữ liệu từng lượt. `progress.json` chỉ tới `nfr_results.json` của các lượt đã hoàn thành. [Thư mục log](../../loadtest/results/full_dto_ramp_20261204) · [Tiến độ](../../loadtest/results/full_dto_ramp_20261204/progress.json)

## Phụ lục số đo theo endpoint

Các cột phân vị tính bằng mili giây. Với cấu hình có ba lượt, bảng dùng khoảng nhỏ nhất–lớn nhất của các giá trị theo lượt.

<details>
<summary>S0</summary>

| Endpoint | Lượt có mẫu | Số mẫu | Req/s | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| `DELETE /orders/{id} [DELETE]` | 1/1 | 206 | 3,43 | 32,86 | 49,19 | 59,45 |
| `GET /concerts` | 1/1 | 211 | 3,52 | 3,46 | 15,85 | 23,16 |
| `GET /orders/requests/{id} [GET]` | 1/1 | 207 | 3,45 | 17,09 | 32,35 | 44,98 |
| `GET /orders/{id} [settle poll]` | 1/1 | 411 | 6,85 | 15,60 | 29,10 | 36,02 |
| `GET /orders/{id}/tickets [GET]` | 1/1 | 206 | 3,43 | 15,40 | 24,99 | 42,49 |
| `POST /concerts/{id}/waiting-room [POST]` | 1/1 | 20 | 0,33 | 24,26 | 62,73 | 90,74 |
| `POST /mock-gateway/pay [POST]` | 1/1 | 207 | 3,45 | 13,77 | 23,10 | 42,91 |
| `POST /orders [POST]` | 1/1 | 211 | 3,52 | 26,13 | 65,08 | 91,16 |
| `POST /orders/{id}/pay [POST]` | 1/1 | 207 | 3,45 | 24,37 | 40,43 | 47,57 |

</details>

<details>
<summary>S1</summary>

| Endpoint | Lượt có mẫu | Số mẫu | Req/s | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| `GET /concerts` | 1/1 | 65.135 | 542,79 | 1.849,70 | 2.275,30 | 2.506,95 |
| `GET /concerts/{id}/ticket-types` | 1/1 | 48.737 | 406,14 | 1.851,55 | 2.276,51 | 2.501,63 |

</details>

<details>
<summary>S2</summary>

| Endpoint | Lượt có mẫu | Số mẫu | Req/s | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| `GET /orders/requests/{id} [GET]` | 1/1 | 2.942 | 49,03 | 835,86 | 2.835,85 | 2.966,87 |
| `POST /concerts/{id}/waiting-room [POST]` | 1/1 | 3.000 | 50,00 | 2.709,51 | 5.513,13 | 8.034,09 |
| `POST /orders [POST flash]` | 1/1 | 533 | 8,88 | 2.260,22 | 2.988,70 | 3.006,49 |

</details>

<details>
<summary>S3</summary>

| Endpoint | Lượt có mẫu | Số mẫu | Req/s | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| `GET /concerts` | 1/1 | 14.372 | 23,95 | 1.664,57 | 3.142,64 | 3.433,85 |
| `GET /concerts/{id}` | 1/1 | 14.288 | 23,81 | 1.658,54 | 3.119,13 | 3.373,41 |
| `GET /concerts/{id}/ticket-types` | 1/1 | 34.119 | 56,87 | 1.663,64 | 3.132,40 | 3.436,63 |
| `GET /orders/me` | 1/1 | 4.890 | 8,15 | 2.740,87 | 5.121,61 | 5.470,65 |
| `GET /orders/requests/{id} [GET]` | 1/1 | 20.931 | 34,88 | 5.794,13 | 6.399,98 | 6.708,84 |
| `GET /orders/{id} [settle poll]` | 1/1 | 9.256 | 15,43 | 4.813,06 | 5.355,06 | 5.650,95 |
| `GET /orders/{id}/tickets [GET]` | 1/1 | 136 | 0,23 | 4.793,02 | 5.200,02 | 5.234,78 |
| `POST /concerts/{id}/waiting-room [POST]` | 1/1 | 11.266 | 18,78 | 5.398,82 | 6.274,71 | 6.786,08 |
| `POST /mock-gateway/pay [POST]` | 1/1 | 3.608 | 6,01 | 4.785,15 | 5.365,11 | 5.694,85 |
| `POST /orders [POST]` | 1/1 | 23.824 | 39,71 | 3.274,38 | 6.089,67 | 6.415,58 |
| `POST /orders/{id}/pay [POST]` | 1/1 | 3.608 | 6,01 | 5.804,99 | 6.415,71 | 6.743,75 |

</details>

<details>
<summary>S4</summary>

| Endpoint | Lượt có mẫu | Số mẫu | Req/s | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| `GET /orders/requests/{id} [GET]` | 1/1 | 2.800 | 17,50 | 1.611,61 | 2.968,94 | 3.107,17 |
| `GET /orders/{id} [expiry]` | 1/1 | 14.238 | 88,99 | 1.117,91 | 1.640,13 | 1.834,86 |
| `POST /concerts/{id}/waiting-room [POST]` | 1/1 | 500 | 3,12 | 3.085,70 | 6.979,47 | 7.321,19 |
| `POST /orders [POST abandon]` | 1/1 | 494 | 3,09 | 2.379,66 | 3.134,57 | 3.177,71 |

</details>

<details>
<summary>S5</summary>

| Endpoint | Lượt có mẫu | Số mẫu | Req/s | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| `DELETE /orders/{id} [DELETE]` | 1/1 | 1.839 | 15,32 | 5.633,81 | 8.036,09 | 9.178,55 |
| `GET /orders/requests/{id} [GET]` | 1/1 | 5.347 | 44,56 | 4.241,54 | 5.592,91 | 6.049,46 |
| `POST /concerts/{id}/waiting-room [POST]` | 1/1 | 4.349 | 36,24 | 4.453,10 | 7.244,61 | 8.416,10 |
| `POST /orders [POST retry x3]` | 1/1 | 6.035 | 50,29 | 4.388,88 | 5.638,66 | 6.097,73 |

</details>

<details>
<summary>S6</summary>

| Endpoint | Lượt có mẫu | Số mẫu | Req/s | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| `DELETE /orders/{id} [DELETE x10 held]` | 1/1 | 2.000 | 11,11 | 5.052,37 | 7.646,89 | 8.124,46 |
| `DELETE /orders/{id} [DELETE x10 paid]` | 1/1 | 2.000 | 11,11 | 3.906,97 | 5.782,44 | 6.118,17 |
| `DELETE /orders/{id} [DELETE]` | 1/1 | 39 | 0,22 | 34,87 | 68,10 | 139,72 |
| `GET /orders/requests/{id} [GET]` | 1/1 | 802 | 4,46 | 2.691,89 | 4.051,26 | 4.210,15 |
| `GET /orders/{id} [race result]` | 1/1 | 100 | 0,56 | 17,50 | 29,73 | 47,86 |
| `GET /orders/{id} [settle poll]` | 1/1 | 200 | 1,11 | 2.183,66 | 2.980,79 | 3.107,13 |
| `GET /orders/{id}/tickets [GET]` | 1/1 | 39 | 0,22 | 15,57 | 21,70 | 25,80 |
| `POST /concerts/{id}/waiting-room [POST]` | 1/1 | 300 | 1,67 | 1.284,72 | 3.108,91 | 3.288,17 |
| `POST /mock-gateway/pay [POST pay-vs-expire]` | 1/1 | 100 | 0,56 | 17,01 | 24,33 | 28,44 |
| `POST /mock-gateway/pay [POST]` | 1/1 | 200 | 1,11 | 2.321,91 | 3.125,48 | 3.346,29 |
| `POST /orders [POST]` | 1/1 | 500 | 2,78 | 1.755,96 | 3.843,28 | 4.019,75 |
| `POST /orders/{id}/pay [POST]` | 1/1 | 300 | 1,67 | 2.143,43 | 3.617,45 | 4.097,24 |

</details>

<details>
<summary>S7</summary>

| Endpoint | Lượt có mẫu | Số mẫu | Req/s | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| `GET /orders/requests/{id} [GET]` | 1/1 | 1.075 | 8,96 | 1.959,94 | 2.987,96 | 3.029,22 |
| `GET /orders/{id} [settle poll]` | 1/1 | 282 | 2,35 | 1.424,14 | 2.354,08 | 2.624,85 |
| `GET /orders/{id}/tickets [GET]` | 1/1 | 282 | 2,35 | 1.281,11 | 2.483,56 | 2.646,86 |
| `POST /concerts/{id}/waiting-room [POST]` | 1/1 | 303 | 2,52 | 960,28 | 3.098,83 | 3.161,50 |
| `POST /orders [POST]` | 1/1 | 300 | 2,50 | 1.787,99 | 1.931,78 | 1.971,40 |
| `POST /orders/{id}/pay [POST]` | 1/1 | 300 | 2,50 | 1.774,04 | 2.577,49 | 2.779,10 |
| `POST /payments/webhook [POST x5]` | 1/1 | 1.500 | 12,50 | 2.275,21 | 4.547,25 | 4.970,02 |

</details>

<details>
<summary>S8</summary>

| Endpoint | Lượt có mẫu | Số mẫu | Req/s | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| `GET /concerts` | 1/1 | 77.324 | 42,96 | 89,08 | 533,60 | 836,92 |
| `GET /concerts/{id}` | 1/1 | 77.324 | 42,96 | 86,87 | 523,16 | 831,70 |
| `GET /concerts/{id}/ticket-types` | 1/1 | 180.347 | 100,19 | 89,48 | 555,48 | 837,35 |
| `GET /orders/me` | 1/1 | 25.607 | 14,23 | 163,10 | 945,50 | 1.403,76 |
| `GET /orders/requests/{id} [GET]` | 1/1 | 13.848 | 7,69 | 1.259,83 | 1.713,15 | 1.840,40 |
| `GET /orders/{id} [settle poll]` | 1/1 | 28.558 | 15,87 | 1.268,33 | 1.515,12 | 1.608,55 |
| `GET /orders/{id}/tickets [GET]` | 1/1 | 4.003 | 2,22 | 1.208,22 | 1.485,62 | 1.601,52 |
| `POST /concerts/{id}/waiting-room [POST]` | 1/1 | 15.658 | 8,70 | 236,82 | 1.603,44 | 1.744,07 |
| `POST /mock-gateway/pay [POST]` | 1/1 | 4.737 | 2,63 | 1.161,79 | 1.464,52 | 1.565,03 |
| `POST /orders [POST]` | 1/1 | 128.548 | 71,42 | 187,21 | 1.084,89 | 1.667,30 |
| `POST /orders/{id}/pay [POST]` | 1/1 | 4.737 | 2,63 | 1.435,36 | 1.775,84 | 1.885,14 |

</details>

<details>
<summary>S9 flash/5</summary>

| Endpoint | Lượt có mẫu | Số mẫu | Req/s | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| `GET /orders/requests/{id} [GET]` | 3/3 | 2.912–2.981 | 48,53–49,68 | 1.039,68–1.261,01 | 2.929,06–3.111,76 | 3.118,77–3.338,02 |
| `POST /concerts/{id}/waiting-room [POST]` | 3/3 | 3.000 | 50,00 | 2.572,88–2.647,12 | 5.772,68–5.987,30 | 8.184,44–8.589,65 |
| `POST /orders [POST flash]` | 3/3 | 536–541 | 8,93–9,02 | 2.583,36–2.717,37 | 3.143,97–3.314,37 | 3.176,86–3.401,34 |

</details>

<details>
<summary>S9 flash/10</summary>

| Endpoint | Lượt có mẫu | Số mẫu | Req/s | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| `GET /orders/requests/{id} [GET]` | 3/3 | 2.848–2.967 | 47,47–49,45 | 926,71–983,22 | 2.803,81–2.899,86 | 2.972,76–3.148,93 |
| `POST /concerts/{id}/waiting-room [POST]` | 3/3 | 3.000 | 50,00 | 2.571,11–2.617,45 | 5.599,00–5.738,15 | 8.114,39–8.123,30 |
| `POST /orders [POST flash]` | 3/3 | 531–541 | 8,85–9,02 | 2.231,75–2.696,65 | 2.981,50–3.163,80 | 3.019,25–3.196,00 |

</details>

<details>
<summary>S9 flash/20</summary>

| Endpoint | Lượt có mẫu | Số mẫu | Req/s | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| `GET /orders/requests/{id} [GET]` | 3/3 | 2.766–3.059 | 46,10–50,98 | 594,41–763,66 | 2.578,60–2.673,29 | 2.677,01–2.805,27 |
| `POST /concerts/{id}/waiting-room [POST]` | 3/3 | 3.000 | 50,00 | 2.543,95–2.562,61 | 5.088,74–5.312,07 | 7.313,94–7.643,51 |
| `POST /orders [POST flash]` | 3/3 | 542–554 | 9,03–9,23 | 2.144,46–2.208,95 | 2.695,27–2.814,80 | 2.719,20–2.842,36 |

</details>

<details>
<summary>S9 funnel/5</summary>

| Endpoint | Lượt có mẫu | Số mẫu | Req/s | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| `GET /concerts` | 3/3 | 11.062–11.470 | 18,44–19,12 | 2.787,33–2.881,26 | 3.523,82–3.665,30 | 3.828,75–3.949,49 |
| `GET /concerts/{id}` | 3/3 | 10.968–11.365 | 18,28–18,94 | 2.781,57–2.895,48 | 3.500,52–3.635,69 | 3.752,36–3.917,74 |
| `GET /concerts/{id}/ticket-types` | 3/3 | 25.820–26.490 | 43,03–44,15 | 2.778,37–2.865,61 | 3.516,85–3.679,89 | 3.835,32–4.085,75 |
| `GET /orders/me` | 3/3 | 3.603–3.736 | 6,00–6,23 | 4.802,69–4.933,27 | 5.753,35–6.034,72 | 6.032,91–6.425,85 |
| `GET /orders/requests/{id} [GET]` | 3/3 | 21.588–22.297 | 35,98–37,16 | 6.402,33–6.479,69 | 6.971,70–7.146,85 | 7.263,41–7.513,96 |
| `GET /orders/{id} [settle poll]` | 3/3 | 7.016–7.250 | 11,69–12,08 | 5.352,95–5.421,36 | 5.872,51–5.998,35 | 6.074,70–6.214,77 |
| `GET /orders/{id}/tickets [GET]` | 3/3 | 123–171 | 0,20–0,28 | 5.048,78–5.351,73 | 5.899,36–5.996,85 | 5.929,58–6.030,74 |
| `POST /concerts/{id}/waiting-room [POST]` | 3/3 | 10.214–10.347 | 17,02–17,25 | 6.195,68–6.262,76 | 6.930,66–7.233,22 | 7.391,58–7.739,14 |
| `POST /mock-gateway/pay [POST]` | 3/3 | 3.557–3.654 | 5,93–6,09 | 5.332,41–5.396,64 | 5.853,45–5.971,87 | 6.069,84–6.175,75 |
| `POST /orders [POST]` | 3/3 | 17.950–18.494 | 29,92–30,82 | 5.749,58–5.959,78 | 6.821,14–7.186,64 | 7.098,90–7.553,95 |
| `POST /orders/{id}/pay [POST]` | 3/3 | 3.557–3.654 | 5,93–6,09 | 6.434,74–6.493,06 | 6.957,08–7.159,03 | 7.256,76–7.523,86 |

</details>

<details>
<summary>S9 funnel/10</summary>

| Endpoint | Lượt có mẫu | Số mẫu | Req/s | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| `GET /concerts` | 3/3 | 13.670–14.733 | 22,78–24,55 | 1.649,95–1.761,56 | 3.049,66–3.364,85 | 3.396,61–4.187,18 |
| `GET /concerts/{id}` | 3/3 | 13.588–14.660 | 22,65–24,43 | 1.640,28–1.747,10 | 3.050,01–3.301,92 | 3.333,56–4.043,47 |
| `GET /concerts/{id}/ticket-types` | 3/3 | 32.192–35.032 | 53,65–58,39 | 1.649,39–1.750,30 | 3.060,74–3.350,80 | 3.384,11–4.210,31 |
| `GET /orders/me` | 3/3 | 4.405–5.017 | 7,34–8,36 | 2.692,49–2.878,63 | 5.030,90–5.509,53 | 5.322,84–6.416,34 |
| `GET /orders/requests/{id} [GET]` | 3/3 | 20.464–21.759 | 34,11–36,27 | 5.741,67–6.035,43 | 6.278,68–6.885,30 | 6.465,28–7.384,54 |
| `GET /orders/{id} [settle poll]` | 3/3 | 7.373–9.691 | 12,29–16,15 | 4.766,29–5.033,82 | 5.216,76–5.793,46 | 5.418,54–6.424,47 |
| `GET /orders/{id}/tickets [GET]` | 3/3 | 110–205 | 0,18–0,34 | 4.786,61–5.024,91 | 5.233,46–5.889,81 | 5.276,32–5.922,63 |
| `POST /concerts/{id}/waiting-room [POST]` | 3/3 | 10.945–11.454 | 18,24–19,09 | 5.310,71–5.629,64 | 6.178,87–6.744,17 | 6.744,78–7.465,77 |
| `POST /mock-gateway/pay [POST]` | 3/3 | 3.523–3.593 | 5,87–5,99 | 4.772,96–5.024,13 | 5.235,85–5.856,27 | 5.469,26–6.183,55 |
| `POST /orders [POST]` | 3/3 | 22.621–24.724 | 37,70–41,21 | 3.213,54–3.435,05 | 5.989,91–6.508,88 | 6.394,16–7.292,33 |
| `POST /orders/{id}/pay [POST]` | 3/3 | 3.523–3.593 | 5,87–5,99 | 5.724,71–6.058,37 | 6.234,03–6.955,28 | 6.721,69–7.316,22 |

</details>

<details>
<summary>S9 funnel/20</summary>

| Endpoint | Lượt có mẫu | Số mẫu | Req/s | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| `GET /concerts` | 3/3 | 15.551–16.368 | 25,92–27,28 | 1.614,61–1.622,37 | 2.891,96–2.967,88 | 3.152,15–3.378,41 |
| `GET /concerts/{id}` | 3/3 | 15.459–16.308 | 25,77–27,18 | 1.606,80–1.616,78 | 2.880,87–2.933,19 | 3.099,77–3.294,90 |
| `GET /concerts/{id}/ticket-types` | 3/3 | 36.276–37.810 | 60,46–63,02 | 1.614,40–1.620,19 | 2.890,81–2.974,32 | 3.214,51–3.353,09 |
| `GET /orders/me` | 3/3 | 5.121–5.350 | 8,54–8,92 | 2.633,27–2.679,83 | 4.736,64–4.891,36 | 4.993,03–5.335,31 |
| `GET /orders/requests/{id} [GET]` | 3/3 | 19.731–20.741 | 32,88–34,57 | 5.358,06–5.401,08 | 5.850,15–5.941,84 | 6.132,73–6.262,52 |
| `GET /orders/{id} [settle poll]` | 3/3 | 10.442–10.737 | 17,40–17,89 | 4.463,45–4.510,31 | 4.899,64–5.015,67 | 5.151,71–5.291,71 |
| `GET /orders/{id}/tickets [GET]` | 3/3 | 134–218 | 0,22–0,36 | 4.274,83–4.331,48 | 4.681,01–5.125,11 | 4.697,48–5.159,21 |
| `POST /concerts/{id}/waiting-room [POST]` | 3/3 | 11.677–11.882 | 19,46–19,80 | 5.011,90–5.128,86 | 5.744,89–5.902,16 | 6.085,84–6.312,10 |
| `POST /mock-gateway/pay [POST]` | 3/3 | 3.572–3.720 | 5,95–6,20 | 4.453,26–4.506,72 | 4.862,64–5.021,11 | 5.061,58–5.229,17 |
| `POST /orders [POST]` | 3/3 | 25.464–26.709 | 42,44–44,52 | 3.136,55–3.195,48 | 5.635,19–5.768,69 | 5.863,47–6.168,71 |
| `POST /orders/{id}/pay [POST]` | 3/3 | 3.572–3.720 | 5,95–6,20 | 5.390,41–5.418,96 | 5.930,22–6.031,04 | 6.145,93–6.305,75 |

</details>

<details>
<summary>S10</summary>

| Endpoint | Lượt có mẫu | Số mẫu | Req/s | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| `GET /concerts` | 1/1 | 13.783 | 22,97 | 1.712,49 | 3.118,45 | 3.639,30 |
| `GET /concerts/{id}` | 1/1 | 13.632 | 22,72 | 1.708,57 | 3.109,02 | 3.420,99 |
| `GET /concerts/{id}/ticket-types` | 1/1 | 32.141 | 53,57 | 1.717,52 | 3.116,56 | 3.505,35 |
| `GET /orders/me` | 1/1 | 4.624 | 7,71 | 2.818,41 | 5.113,44 | 5.605,56 |
| `GET /orders/requests/{id} [GET]` | 1/1 | 23.547 | 39,24 | 5.637,55 | 6.391,11 | 6.656,08 |
| `GET /orders/{id} [settle poll]` | 1/1 | 9.225 | 15,38 | 4.703,41 | 5.355,16 | 5.531,15 |
| `GET /orders/{id}/tickets [GET]` | 1/1 | 191 | 0,32 | 4.698,86 | 5.216,65 | 5.523,23 |
| `POST /concerts/{id}/waiting-room [POST]` | 1/1 | 10.988 | 18,31 | 5.334,53 | 6.262,61 | 6.828,38 |
| `POST /mock-gateway/pay [POST]` | 1/1 | 3.492 | 5,82 | 4.704,93 | 5.352,43 | 5.538,30 |
| `POST /orders [POST]` | 1/1 | 22.374 | 37,29 | 3.401,88 | 6.053,34 | 6.598,99 |
| `POST /orders/{id}/pay [POST]` | 1/1 | 3.574 | 5,96 | 5.679,20 | 6.605,48 | 6.779,22 |

</details>

