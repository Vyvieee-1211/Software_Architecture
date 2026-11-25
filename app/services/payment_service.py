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
- Transactional Outbox (docs/adr-001-payment-inbox-outbox.md): không đường request nào
  gọi cổng hoàn tiền. Lệnh hoàn được commit cùng thay đổi trạng thái đơn, rồi relay
  (`relay_next`) gửi đi, thử lại có backoff; tiến trình chết giữa chừng thì lệnh vẫn còn.
  Mã yêu cầu hoàn gửi cổng cố định theo giao dịch thu tiền, nên gửi lại không hoàn hai lần.
"""
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app.services.errors import (
    Forbidden, HoldExpired, InvalidState, NotFound, PaymentGatewayError, RefundWindowClosed,
    UnsupportedPaymentProvider,
)
from app.services.order_data import OrderData
from app.services.order_service import release_hold, release_sold
from app.services.payment_gateway import PaymentEvent, PaymentGateway
from app.services.unit_of_work import UnitOfWork

logger = logging.getLogger(__name__)

# Backoff giữa các lần gửi lại một việc trong outbox không vượt quá chừng này.
_MAX_RETRY_DELAY = timedelta(minutes=15)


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
class WebhookOutcome:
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
                 outbox_retry_base_seconds: float = 5):
        """`gateway`: một cổng, hoặc nhiều cổng {tên: cổng} để khách chọn (cổng đầu là mặc định).

        `on_outbox`: gọi sau khi commit việc mới vào outbox (đánh thức relay trong tiến trình).
        `outbox_lease_seconds` phải lớn hơn thời gian chờ tối đa của một lời gọi cổng.
        """
        self.uow_factory = uow_factory
        self.gateways = dict(gateway) if isinstance(gateway, Mapping) else {gateway.name: gateway}
        if not self.gateways:
            raise ValueError("at least one payment gateway is required")
        self.gateway = next(iter(self.gateways.values()))  # cổng mặc định
        self.make_ticket_code = make_ticket_code
        self.clock = clock
        self.execute = execute or (lambda operation: operation())
        # Chỉ hoàn tiền khi còn cách giờ diễn ít nhất chừng này.
        self.refund_cutoff = timedelta(hours=refund_cutoff_hours)
        self.on_outbox = on_outbox or (lambda: None)
        self.outbox_max_attempts = outbox_max_attempts
        self.outbox_lease = timedelta(seconds=outbox_lease_seconds)
        self.outbox_retry_base = timedelta(seconds=outbox_retry_base_seconds)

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

        Gọi lại nhiều lần với cùng cổng (bấm "Thanh toán" hai lần) trả về cùng giao dịch đang
        chờ. Đổi sang cổng khác thì tạo giao dịch mới; nếu khách lỡ trả ở cả hai cổng, giao
        dịch tới sau không chốt được đơn nên tự động được hoàn tiền (xem `_apply`).
        """
        gateway = self.gateway_for(provider)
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

    # --- Phản hồi từ cổng thanh toán ---------------------------------------

    def handle_webhook(self, headers: Mapping[str, str], body: bytes,
                       provider: str | None = None) -> WebhookOutcome:
        """Xử lý phản hồi của bên thứ ba: chốt đơn và xuất vé, hoặc hoàn kho."""
        gateway = self.gateway_for(provider)
        event = gateway.parse_webhook(headers, body)  # ném lỗi nếu sai chữ ký
        return self._settle(gateway, event)

    def _settle(self, gateway: PaymentGateway, event: PaymentEvent) -> WebhookOutcome:
        outcome = self.execute(lambda: self._apply(event, gateway.name))
        if outcome.result in ("paid", "refund_pending"):  # đã ghi việc mới vào outbox
            self.on_outbox()
        return outcome

    def handle_return(self, query: str, provider: str | None = None) -> WebhookOutcome | None:
        """Khách quay về từ cổng thật kèm kết quả đã ký (VNPay vnp_ReturnUrl).

        Chốt đơn qua đúng đường của webhook. Cần cho sandbox chạy trên localhost, nơi IPN
        không gọi tới được; khi IPN cũng tới, khoá duy nhất trên transactions biến lần sau
        thành "duplicate". Cổng không hỗ trợ (giả lập) → None.
        """
        gateway = self.gateway_for(provider)
        parse = getattr(gateway, "parse_return", None)
        if parse is None:
            return None
        return self._settle(gateway, parse(query))  # parse ném InvalidWebhookSignature nếu sai chữ ký

    def _apply(self, event: PaymentEvent, provider: str) -> WebhookOutcome:
        with self.uow_factory() as uow:
            pending = uow.transactions.get_event(provider, event.payment_id, "payment", "pending")
            if pending is None:
                raise NotFound(f"payment {event.payment_id}")
            order_id = pending.order_id

            recorded = uow.transactions.record(
                order_id=order_id, payment_id=event.payment_id, provider=provider,
                type="payment", status="succeeded" if event.succeeded else "failed",
                amount=event.amount, raw_log=event.raw,
            )
            if not recorded:  # webhook gửi lặp: đã xử lý ở lần trước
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

            outcome = WebhookOutcome(OrderData.from_order(uow.orders.get_by_id(order_id)),
                                     result, refund_amount)
            uow.commit()
        return outcome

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
                delay = min(self.outbox_retry_base * 2 ** (message.attempt - 1), _MAX_RETRY_DELAY)
                outbox.mark_retry(message.id, message.attempt, error or "", now + delay)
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

            concert = uow.concerts.get_by_id(uow.ticket_types.get_by_id(order.ticket_type_id).concert_id)
            if self.clock() + self.refund_cutoff > concert.start_time:
                raise RefundWindowClosed(
                    f"refunds close {self.refund_cutoff.total_seconds() / 3600:g} hours before "
                    f"the concert starts at {concert.start_time.isoformat()}"
                )

            payment = uow.transactions.succeeded_payment(order_id)
            if payment is None:  # đơn paid luôn có giao dịch thu tiền; thiếu là dữ liệu hỏng
                raise InvalidState("order has no settled payment to refund")
            # Trạng thái đã đọc có thể cũ; DB quyết định request nào được hoàn kho.
            if not uow.orders.mark_refunded(order_id, user_id):
                raise InvalidState("order is no longer paid")
            release_sold(uow, order)
            self._request_refund(uow, order_id, payment.payment_id, payment.provider,
                                 order.total_amount, "cancelled by customer", payment.raw_log)
            result = OrderData.from_order(order)
            uow.commit()
        return result
