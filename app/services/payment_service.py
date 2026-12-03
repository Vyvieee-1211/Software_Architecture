"""Nghiệp vụ thanh toán: tạo giao dịch, xử lý phản hồi của cổng, chốt đơn hoặc hoàn kho.

Nguyên tắc:
- KHÔNG gọi cổng thanh toán bên trong transaction DB. Mỗi bước là một UoW ngắn; lời gọi
  ra ngoài nằm giữa các UoW, nên cổng chậm/treo không giữ khóa hay kết nối DB.
- Mọi sự kiện tiền đều được ghi vào `transactions` (chỉ ghi thêm). Ràng buộc duy nhất
  trên sự kiện làm webhook gửi lặp trở thành thao tác không có tác dụng.
- Tiền về mà không chốt được đơn (đơn đã hết hạn/bị hủy/đã được trả bằng giao dịch
  khác, hoặc sai số tiền) thì KHÔNG xuất vé; ghi yêu cầu hoàn tiền vào outbox.
- Khách hủy đơn đã thanh toán: đơn chuyển `paid → refunded`, vé về kho (không còn quét
  được) và lệnh hoàn tiền vào outbox, tất cả trong MỘT transaction.
- Inbox (docs/adr-001-payment-inbox-outbox.md): webhook / IPN / trang quay về chỉ kiểm chữ
  ký và ghi nguyên văn sự kiện vào `payment_inbox` (khóa duy nhất), rồi trả lời cổng ngay.
  Worker (`process_next_inbox`) chốt đơn sau đó, trong cùng transaction đánh dấu sự kiện
  đã xử lý. Webhook trùng chỉ còn là một INSERT bị bỏ qua.
- Transactional Outbox: không đường request nào gọi cổng hoàn tiền. Lệnh hoàn được commit
  cùng thay đổi trạng thái đơn, rồi relay (`relay_next`) gửi đi, thử lại có backoff; tiến
  trình chết giữa chừng thì lệnh vẫn còn. Mã yêu cầu hoàn gửi cổng cố định theo giao dịch
  thu tiền, nên gửi lại không hoàn hai lần.
"""
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app.services.domain_events import DomainEvent, DomainEvents
from app.services.errors import (
    BusinessError, Forbidden, HoldExpired, InvalidState, NotFound, PaymentGatewayError,
    UnsupportedPaymentProvider,
)
from app.services.infrastructure_errors import DatabaseUnavailable
from app.services.inventory import release_hold
from app.services.order_data import OrderData
from app.services.order_states import PAID, CancelContext
from app.services.payment_gateway import PaymentEvent, PaymentGateway
from app.services.single_flight import SingleFlight
from app.services.unit_of_work import UnitOfWork

logger = logging.getLogger(__name__)

# Backoff giữa các lần thử lại một việc trong outbox / inbox không vượt quá chừng này.
_MAX_RETRY_DELAY = timedelta(minutes=15)

# Khóa sự kiện trong inbox: mỗi giao dịch có tối đa một sự kiện "thành công" và một "thất bại".
_EVENT_SUCCEEDED = "payment:succeeded"
_EVENT_FAILED = "payment:failed"


def _backoff(base: timedelta, attempt: int) -> timedelta:
    """Chờ trước lần thử thứ `attempt + 1`: base × 2^(attempt-1), tối đa _MAX_RETRY_DELAY."""
    return min(base * 2 ** (attempt - 1), _MAX_RETRY_DELAY)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def refund_request_id(provider: str, payment_id: str) -> str:
    """Mã yêu cầu hoàn gửi cổng: cố định theo giao dịch thu tiền (mỗi giao dịch hoàn tối đa
    một lần), nên mọi lần gửi lại của cùng lệnh hoàn mang cùng một mã."""
    return f"refund:{provider}:{payment_id}"


@dataclass(frozen=True)
class OutboxMessage:
    """Bản chụp một dòng outbox relay vừa nhận (dùng sau khi UoW đã đóng)."""
    id: int
    kind: str
    order_id: int
    provider: str
    payment_id: str
    amount: Decimal
    payload: dict
    attempt: int
    created_at: datetime


@dataclass(frozen=True)
class PaymentData:
    order_id: int
    payment_id: str
    payment_url: str
    amount: Decimal
    provider: str


@dataclass(frozen=True)
class WebhookReceipt:
    """Trả lời cổng ngay khi nhận sự kiện: đã ghi vào inbox (accepted) hay đã có từ trước
    (duplicate). Kết quả chốt đơn có sau, khi worker xử lý inbox."""
    order_id: int
    result: str  # accepted | duplicate


@dataclass(frozen=True)
class WebhookOutcome:
    """Kết quả worker xử lý một sự kiện trong inbox."""
    order: OrderData
    result: str  # paid | failed | refund_pending | duplicate
    refund_amount: Decimal | None = None


class PaymentService:
    def __init__(self, uow_factory: Callable[[], UnitOfWork],
                 gateway: PaymentGateway | Mapping[str, PaymentGateway],
                 make_ticket_code: Callable[[int], str], clock=_utcnow, execute=None, *,
                 refund_cutoff_hours: float = 24,
                 on_outbox: Callable[[], None] | None = None,
                 outbox_max_attempts: int = 8,
                 outbox_lease_seconds: float = 60,
                 outbox_retry_base_seconds: float = 5,
                 on_inbox: Callable[[], None] | None = None,
                 inbox_max_attempts: int = 5,
                 inbox_retry_base_seconds: float = 2,
                 events: DomainEvents | None = None,
                 flights: SingleFlight | None = None):
        """`gateway`: một cổng, hoặc nhiều cổng {tên: cổng} để khách chọn (cổng đầu là mặc định).

        `on_outbox` / `on_inbox`: gọi sau khi commit việc mới vào outbox / sự kiện mới vào
        inbox (đánh thức relay / worker trong cùng tiến trình).
        `outbox_lease_seconds` phải lớn hơn thời gian chờ tối đa của một lời gọi cổng.
        `events`: nơi phát sự kiện nghiệp vụ (OrderPaid, TicketsIssued) sau khi đã commit.
        `flights`: bộ gộp request trùng dùng chung cả tiến trình (xem single_flight.py).
        """
        self.uow_factory = uow_factory
        self.gateways = dict(gateway) if isinstance(gateway, Mapping) else {gateway.name: gateway}
        if not self.gateways:
            raise ValueError("at least one payment gateway is required")
        self.gateway = next(iter(self.gateways.values()))  # cổng mặc định
        self.make_ticket_code = make_ticket_code
        self.clock = clock
        self.execute = execute or (lambda operation: operation())
        self.events = events if events is not None else DomainEvents()
        # Chỉ hoàn tiền khi còn cách giờ diễn ít nhất chừng này.
        self.refund_cutoff = timedelta(hours=refund_cutoff_hours)
        self.on_outbox = on_outbox or (lambda: None)
        self.outbox_max_attempts = outbox_max_attempts
        self.outbox_lease = timedelta(seconds=outbox_lease_seconds)
        self.outbox_retry_base = timedelta(seconds=outbox_retry_base_seconds)
        self.on_inbox = on_inbox or (lambda: None)
        self.inbox_max_attempts = inbox_max_attempts
        self.inbox_retry_base = timedelta(seconds=inbox_retry_base_seconds)
        # Dùng chung một SingleFlight cho cả tiến trình thì mới gộp được request trùng.
        self.flights = flights or SingleFlight()

    @property
    def providers(self) -> list[str]:
        """Các cổng khách được chọn, cổng mặc định đứng đầu."""
        return list(self.gateways)

    def gateway_for(self, provider: str | None) -> PaymentGateway:
        if provider is None:
            return self.gateway
        try:
            return self.gateways[provider]
        except KeyError:
            raise UnsupportedPaymentProvider(provider) from None

    # --- Bắt đầu thanh toán ------------------------------------------------

    def start_payment(self, user_id: int, order_id: int, provider: str | None = None) -> PaymentData:
        """Tạo giao dịch ở cổng `provider` (mặc định: cổng đầu tiên) cho đơn đang giữ chỗ.

        Gọi lại SAU KHI lần trước xong với cùng cổng trả về cùng giao dịch đang chờ (đọc từ
        DB). Gọi TRONG LÚC lần trước còn chạy (bấm "Thanh toán" hai lần) được gộp bằng
        single-flight: không có nó, cả hai cùng thấy "chưa có giao dịch" và tạo hai giao dịch
        ở cổng. Đổi sang cổng khác thì tạo giao dịch mới; nếu khách lỡ trả ở cả hai cổng, giao
        dịch tới sau không chốt được đơn nên tự động được hoàn tiền (xem `_apply_in`).
        """
        gateway = self.gateway_for(provider)
        payment, _shared = self.flights.do(("pay", user_id, order_id, gateway.name),
                                           lambda: self._start_payment(user_id, order_id, gateway))
        return payment

    def _start_payment(self, user_id: int, order_id: int, gateway: PaymentGateway) -> PaymentData:
        order, pending = self.execute(lambda: self._payable_order(user_id, order_id, gateway.name))
        if pending is not None:
            return pending

        intent = gateway.create_payment(
            order.id, order.total_amount, f"Thanh toan don ve #{order.id}"
        )
        payment = PaymentData(order.id, intent.payment_id, intent.payment_url,
                              order.total_amount, gateway.name)
        raw_log = json.dumps({"event": "payment_created", "payment_url": intent.payment_url,
                              "gateway": intent.raw}, ensure_ascii=False, default=str)
        self.execute(lambda: self._record(payment.order_id, payment.payment_id, gateway.name,
                                          "payment", "pending", payment.amount, raw_log))
        return payment

    def _payable_order(self, user_id, order_id, provider):
        with self.uow_factory() as uow:
            order = uow.orders.get_by_id(order_id)
            if order is None:
                raise NotFound(f"order {order_id}")
            if order.user_id != user_id:
                raise Forbidden("not your order")
            if order.status != "held":
                raise InvalidState(f"order already {order.status}")
            if order.expires_at <= self.clock():
                raise HoldExpired(order.expires_at.isoformat())

            pending = uow.transactions.latest_pending_payment(order_id, provider)
            if pending is not None:
                pending = PaymentData(order_id, pending.payment_id,
                                      json.loads(pending.raw_log)["payment_url"],
                                      pending.amount, pending.provider)
            return OrderData.from_order(order), pending

    def _record(self, order_id, payment_id, provider, type, status, amount, raw_log) -> bool:
        with self.uow_factory() as uow:
            recorded = uow.transactions.record(
                order_id=order_id, payment_id=payment_id, provider=provider,
                type=type, status=status, amount=amount, raw_log=raw_log,
            )
            uow.commit()
        return recorded

    # --- Nhận phản hồi từ cổng thanh toán (Inbox) ---------------------------

    def receive_webhook(self, headers: Mapping[str, str], body: bytes,
                        provider: str | None = None) -> WebhookReceipt:
        """Nhận webhook / IPN: kiểm chữ ký, ghi vào inbox, trả lời ngay.

        Ném InvalidWebhookSignature nếu sai chữ ký, NotFound nếu không có giao dịch đang chờ
        tương ứng (không ghi gì vào inbox trong cả hai trường hợp).
        """
        gateway = self.gateway_for(provider)
        event = gateway.parse_webhook(headers, body)  # ném lỗi nếu sai chữ ký
        return self._receive(gateway.name, event)

    def receive_return(self, query: str, provider: str | None = None) -> WebhookReceipt | None:
        """Khách quay về từ cổng thật kèm kết quả đã ký (VNPay vnp_ReturnUrl).

        Ghi vào inbox đúng như IPN: cần cho sandbox chạy trên localhost, nơi IPN không gọi
        tới được; khi IPN cũng tới, khóa duy nhất của inbox biến lần sau thành "duplicate".
        Cổng không hỗ trợ (giả lập) → None.
        """
        gateway = self.gateway_for(provider)
        parse = getattr(gateway, "parse_return", None)
        if parse is None:
            return None
        return self._receive(gateway.name, parse(query))  # parse ném InvalidWebhookSignature nếu sai chữ ký

    def _receive(self, provider: str, event: PaymentEvent) -> WebhookReceipt:
        receipt = self.execute(lambda: self._record_inbox(provider, event))
        if receipt.result == "accepted":
            self.on_inbox()
        return receipt

    def _record_inbox(self, provider: str, event: PaymentEvent) -> WebhookReceipt:
        with self.uow_factory() as uow:
            # Tra nhanh để trả lời "không có giao dịch" (VNPay chờ mã 01) thay vì nhận bừa.
            pending = uow.transactions.get_event(provider, event.payment_id, "payment", "pending")
            if pending is None:
                raise NotFound(f"payment {event.payment_id}")
            order_id = pending.order_id
            event_id = uow.payment_inbox.add(
                provider=provider, payment_id=event.payment_id,
                event_key=_EVENT_SUCCEEDED if event.succeeded else _EVENT_FAILED,
                order_id=order_id, amount=event.amount, raw=event.raw, now=self.clock(),
            )
            uow.commit()
        return WebhookReceipt(order_id, "duplicate" if event_id is None else "accepted")

    # --- Xử lý inbox (worker nền) --------------------------------------------

    def process_next_inbox(self) -> bool:
        """Xử lý MỘT sự kiện đến hạn trong inbox. Trả False khi không còn sự kiện đến hạn.

        Nhận sự kiện (SKIP LOCKED), chốt đơn và đánh dấu `done` trong CÙNG một transaction.
        Lỗi nghiệp vụ (vd. không còn giao dịch) → `failed` ngay; lỗi bất ngờ → thử lại có
        backoff, quá `inbox_max_attempts` thì `failed`. DB không dùng được → ném
        DatabaseUnavailable (worker nghỉ rồi thử lại), sự kiện vẫn `pending` vì đã rollback.
        """
        claimed: list[tuple[int, int]] = []  # (id, attempts) của lần thử gần nhất

        def attempt() -> tuple[WebhookOutcome, datetime, float] | None:
            """Trả (kết quả, thời điểm chốt, độ trễ webhook → chốt tính bằng ms) khi đã commit."""
            claimed.clear()
            with self.uow_factory() as uow:
                row = uow.payment_inbox.claim_next(self.clock())
                if row is None:
                    return None
                event_id, attempts, received_at = row.id, row.attempts, row.received_at
                claimed.append((event_id, attempts))
                event = PaymentEvent(row.payment_id, row.event_key == _EVENT_SUCCEEDED,
                                     row.amount, row.raw)
                outcome = self._apply_in(uow, event, row.provider)
                now = self.clock()
                # False chỉ xảy ra khi worker khác đã xử lý xong sự kiện này (SQLite): bỏ phần của mình.
                if not uow.payment_inbox.mark_done(event_id, attempts, outcome.result, now):
                    return outcome, now, None
                uow.commit()
            latency_ms = (now - received_at).total_seconds() * 1000
            logger.info("payment_inbox_done id=%s order=%s result=%s inbox_latency=%.3fs",
                        event_id, outcome.order.id, outcome.result, latency_ms / 1000)
            return outcome, now, latency_ms

        try:
            settled = self.execute(attempt)
        except DatabaseUnavailable:
            raise
        except Exception as exc:
            if not claimed:
                raise
            event_id, attempts = claimed[0]
            logger.warning("payment_inbox_error id=%s attempt=%s", event_id, attempts + 1, exc_info=True)
            self.execute(lambda: self._record_inbox_failure(
                event_id, attempts, f"{type(exc).__name__}: {exc}",
                give_up=isinstance(exc, BusinessError) or attempts + 1 >= self.inbox_max_attempts))
            return True
        if settled is None:
            return False
        outcome, settled_at, latency_ms = settled
        if outcome.result in ("paid", "refund_pending"):  # đã ghi việc mới vào outbox
            self.on_outbox()
        if outcome.result == "paid" and latency_ms is not None:
            # Phát SAU commit: người nghe không bao giờ thấy sự kiện của một đơn bị rollback.
            # webhook_to_qr_ms tính từ lúc webhook được ghi vào inbox (received_at), nên gồm cả
            # thời gian chờ trong hàng đợi, đúng độ trễ khách thật cảm nhận.
            order = outcome.order
            self.events.publish(DomainEvent("OrderPaid", order.id, settled_at, order.quantity))
            self.events.publish(DomainEvent("TicketsIssued", order.id, settled_at, order.quantity,
                                            webhook_to_qr_ms=latency_ms))
        return True

    def drain_inbox(self) -> int:
        """Xử lý hết các sự kiện đang đến hạn (test và công cụ vận hành dùng)."""
        processed = 0
        while self.process_next_inbox():
            processed += 1
        return processed

    def _record_inbox_failure(self, event_id: int, attempts: int, error: str, give_up: bool) -> None:
        with self.uow_factory() as uow:
            now = self.clock()
            if give_up:
                recorded = uow.payment_inbox.mark_failed(event_id, attempts, error, now)
                logger.error("payment_inbox_failed id=%s error=%s", event_id, error)
            else:
                recorded = uow.payment_inbox.mark_retry(
                    event_id, attempts, error, now + _backoff(self.inbox_retry_base, attempts + 1))
            if recorded:
                uow.commit()

    def _apply_in(self, uow: UnitOfWork, event: PaymentEvent, provider: str) -> WebhookOutcome:
        """Chốt một sự kiện thanh toán trong transaction của người gọi (không commit)."""
        pending = uow.transactions.get_event(provider, event.payment_id, "payment", "pending")
        if pending is None:
            raise NotFound(f"payment {event.payment_id}")
        order_id = pending.order_id

        recorded = uow.transactions.record(
            order_id=order_id, payment_id=event.payment_id, provider=provider,
            type="payment", status="succeeded" if event.succeeded else "failed",
            amount=event.amount, raw_log=event.raw,
        )
        if not recorded:  # sự kiện này đã được chốt trước đó
            return WebhookOutcome(OrderData.from_order(uow.orders.get_by_id(order_id)), "duplicate")

        refund_amount = None
        if not event.succeeded:
            result = "failed"
            if uow.orders.mark_failed(order_id):
                release_hold(uow, uow.orders.get_by_id(order_id))
        elif event.amount == pending.amount and uow.orders.mark_paid(order_id, self.clock()):
            result = "paid"
            order = uow.orders.get_by_id(order_id)
            tickets = uow.tickets.sell(order_id, self.make_ticket_code)
            if len(tickets) != order.quantity:
                raise RuntimeError(f"order {order_id}: expected {order.quantity} held tickets, "
                                   f"found {len(tickets)}")
            uow.payment_outbox.add(
                kind="tickets_issued", order_id=order_id, provider=provider,
                payment_id=event.payment_id, amount=event.amount,
                payload=json.dumps({"ticket_ids": [t.id for t in tickets]}), now=self.clock(),
            )
        else:
            # Tiền đã về nhưng không chốt được đơn → không xuất vé, phải hoàn tiền.
            result, refund_amount = "refund_pending", event.amount
            self._request_refund(uow, order_id, event.payment_id, provider, event.amount,
                                 "payment could not be applied to the order", event.raw)

        return WebhookOutcome(OrderData.from_order(uow.orders.get_by_id(order_id)),
                              result, refund_amount)

    def _request_refund(self, uow: UnitOfWork, order_id: int, payment_id: str, provider: str,
                        amount: Decimal, reason: str, payment_raw: str) -> None:
        """Ghi `refund/pending` vào sổ và lệnh hoàn vào outbox, trong transaction của người gọi.

        `payment_raw`: nguyên văn webhook thu tiền, cổng thật cần mã giao dịch trong đó."""
        uow.transactions.record(
            order_id=order_id, payment_id=payment_id, provider=provider,
            type="refund", status="pending", amount=amount,
            raw_log=json.dumps({"event": "refund_requested", "reason": reason}),
        )
        uow.payment_outbox.add(
            kind="refund", order_id=order_id, provider=provider, payment_id=payment_id,
            amount=amount, payload=json.dumps({"reason": reason, "payment_raw": payment_raw},
                                              ensure_ascii=False),
            now=self.clock(),
        )

    # --- Outbox relay --------------------------------------------------------

    def relay_next(self) -> bool:
        """Gửi một việc đến hạn trong outbox. Trả False khi không còn việc đến hạn.

        Ba bước, chỉ bước giữa chạm hệ thống ngoài và nằm ngoài mọi transaction:
        (1) nhận việc (tăng `attempts`, thuê tới `now + lease`); (2) gửi; (3) ghi kết quả.
        """
        message = self.execute(self._claim_outbox)
        if message is None:
            return False
        try:
            succeeded, raw, error = self._send(message)
        except Exception as exc:  # lỗi bất ngờ của adapter: coi như một lần gửi thất bại
            logger.warning("outbox_send_crashed id=%s kind=%s", message.id, message.kind, exc_info=True)
            succeeded, raw, error = False, {"error": repr(exc)}, repr(exc)
        self.execute(lambda: self._finish_outbox(message, succeeded, raw, error))
        return True

    def drain_outbox(self) -> int:
        """Gửi hết các việc đang đến hạn (test và công cụ vận hành dùng)."""
        sent = 0
        while self.relay_next():
            sent += 1
        return sent

    def _claim_outbox(self) -> OutboxMessage | None:
        with self.uow_factory() as uow:
            now = self.clock()
            row = uow.payment_outbox.claim_next(now, now + self.outbox_lease)
            if row is None:
                return None
            message = OutboxMessage(row.id, row.kind, row.order_id, row.provider, row.payment_id,
                                    row.amount, json.loads(row.payload or "{}"), row.attempts,
                                    row.created_at)
            uow.commit()
        return message

    def _send(self, message: OutboxMessage) -> tuple[bool, dict, str | None]:
        if message.kind == "tickets_issued":
            # Chưa có hệ thống ngoài nhận sự kiện này (email, thông báo...): chỉ ghi log để đo.
            latency = (self.clock() - message.created_at).total_seconds()
            logger.info("tickets_issued order=%s tickets=%s outbox_latency=%.3fs", message.order_id,
                        message.payload.get("ticket_ids"), latency)
            return True, {}, None
        if message.kind != "refund":
            return False, {}, f"unknown outbox kind {message.kind!r}"

        gateway = self.gateways.get(message.provider)
        if gateway is None:  # cổng đã bị tắt sau khi thu tiền: thử lại, hết lượt thì xử lý tay
            return False, {}, f"payment provider {message.provider!r} is not configured"
        try:
            refund = gateway.refund(
                message.payment_id, message.amount, message.payload.get("reason", ""),
                payment_raw=message.payload.get("payment_raw", ""),
                request_id=refund_request_id(message.provider, message.payment_id),
            )
        except PaymentGatewayError as exc:
            return False, {"error": str(exc)}, str(exc)
        if not refund.succeeded:
            return False, refund.raw, f"gateway rejected refund: {json.dumps(refund.raw, default=str)}"
        return True, refund.raw, None

    def _finish_outbox(self, message: OutboxMessage, succeeded: bool, raw: dict,
                       error: str | None) -> None:
        with self.uow_factory() as uow:
            outbox = uow.payment_outbox
            now = self.clock()
            if succeeded:
                finished, status = outbox.mark_sent(message.id, message.attempt, now), "succeeded"
            elif message.attempt >= self.outbox_max_attempts:
                finished, status = outbox.mark_dead(message.id, message.attempt, error or ""), "failed"
                logger.error("outbox_dead id=%s kind=%s order=%s error=%s", message.id, message.kind,
                             message.order_id, error)
            else:
                outbox.mark_retry(message.id, message.attempt, error or "",
                                  now + _backoff(self.outbox_retry_base, message.attempt))
                finished, status = False, None
            # Sổ `transactions` chỉ nhận kết quả cuối của lệnh hoàn (thành công, hoặc bỏ cuộc).
            if finished and message.kind == "refund":
                uow.transactions.record(
                    order_id=message.order_id, payment_id=message.payment_id,
                    provider=message.provider, type="refund", status=status, amount=message.amount,
                    raw_log=json.dumps({"event": "refund_result", "attempts": message.attempt,
                                        "gateway": raw}, ensure_ascii=False, default=str),
                )
            uow.commit()

    # --- Khách hủy đơn đã thanh toán ----------------------------------------

    def refund_order(self, user_id: int, order_id: int) -> OrderData:
        """Hủy đơn `paid` và hoàn toàn bộ tiền. Chỉ nhận trước giờ diễn `refund_cutoff`.

        Một transaction: chuyển `paid → refunded`, thu hồi vé, ghi `refund/pending` và lệnh
        hoàn vào outbox. Relay gọi cổng sau đó, nên request không chờ cổng.
        Hai request hủy cùng lúc: chỉ request đổi được dòng đơn mới hoàn kho và ghi lệnh hoàn.
        """
        order = self.execute(lambda: self._begin_refund(user_id, order_id))
        self.on_outbox()
        return order

    def _begin_refund(self, user_id, order_id):
        with self.uow_factory() as uow:
            order = uow.orders.get_by_id(order_id)
            if order is None:
                raise NotFound(f"order {order_id}")
            if order.user_id != user_id:
                raise Forbidden("not your order")
            if order.status != "paid":
                raise InvalidState(f"order already {order.status}")
            # Logic huỷ đơn đã thanh toán nằm ở PaidState (State pattern): kiểm hạn hoàn tiền,
            # `paid → refunded`, thu hồi vé, ghi `refund/pending` và lệnh hoàn vào outbox.
            cancellation = PAID.cancel(self.cancel_context(user_id), uow, order)
            uow.commit()
        return cancellation.order

    def cancel_context(self, user_id: int) -> CancelContext:
        """Ngữ cảnh cho các lớp trạng thái đơn: giờ hiện tại, hạn hoàn tiền và cách ghi lệnh hoàn."""
        return CancelContext(user_id, self.clock(), self.refund_cutoff, self._request_refund)
