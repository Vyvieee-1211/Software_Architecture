"""Vòng đời đơn hàng theo State pattern: mỗi trạng thái là một lớp tự biết thao tác nào
hợp lệ và làm gì.

Trước đây router đọc đơn (một lần lấy kết nối), rẽ nhánh `if status == "paid"` rồi gọi
service tương ứng (service lại đọc đơn lần nữa). Giờ một use case đọc đơn MỘT lần, hỏi
`state_of(order)` và giao việc cho đối tượng trạng thái, tất cả trong cùng một UoW.

Bất biến giữ nguyên: mỗi lớp chuyển trạng thái bằng UPDATE có điều kiện trong
OrderRepository và chỉ hoàn kho khi câu đó đổi đúng một dòng. Trạng thái đọc lúc đầu
chỉ dùng để CHỌN lớp; đọc cũ (đơn vừa đổi trạng thái ở request khác) chỉ dẫn tới
InvalidState, không bao giờ hoàn kho hai lần.

Thêm thao tác mới cho mọi trạng thái (vd. đổi vé) = thêm một phương thức ở lớp gốc và
ghi đè ở trạng thái cho phép, không phải rải thêm `if/elif` khắp router và service.
"""
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from app.services.errors import InvalidState, RefundWindowClosed
from app.services.order_data import OrderData
from app.services.inventory import release_hold, release_sold
from app.services.unit_of_work import UnitOfWork


@dataclass(frozen=True)
class CancelContext:
    """Những gì một trạng thái cần biết để huỷ đơn, không phụ thuộc HTTP hay DB."""
    user_id: int
    now: datetime
    refund_cutoff: timedelta
    provider: str  # tên cổng thanh toán, để ghi dòng refund/pending


@dataclass(frozen=True)
class RefundRequest:
    """Việc còn phải làm SAU khi transaction commit: gọi cổng hoàn tiền.
    Không gọi cổng trong transaction (nguyên tắc của PaymentService)."""
    payment_id: str
    amount: Decimal
    reason: str


@dataclass(frozen=True)
class Cancellation:
    order: OrderData
    refund: RefundRequest | None = None


class OrderState:
    """Trạng thái gốc: mặc định không cho huỷ. Trạng thái kết thúc dùng nguyên lớp này."""

    def __init__(self, name: str):
        self.name = name

    def cancel(self, ctx: CancelContext, uow: UnitOfWork, order) -> Cancellation:
        raise InvalidState(f"order already {self.name}")


class HeldState(OrderState):
    """Đang giữ chỗ, chưa trả tiền: huỷ = trả vé về kho, không có tiền để hoàn."""

    def __init__(self):
        super().__init__("held")

    def cancel(self, ctx, uow, order):
        if not uow.orders.cancel_hold(order.id, ctx.user_id):
            raise InvalidState("order is no longer held")
        release_hold(uow, order)
        return Cancellation(OrderData.from_order(order))


class PaidState(OrderState):
    """Đã thanh toán: huỷ = thu hồi vé (QR hết hiệu lực), trả vé về kho, ghi yêu cầu hoàn
    tiền; lời gọi cổng hoàn tiền là việc của người gọi sau khi commit."""

    def __init__(self):
        super().__init__("paid")

    def cancel(self, ctx, uow, order):
        concert = uow.concerts.get_by_id(uow.ticket_types.get_by_id(order.ticket_type_id).concert_id)
        if ctx.now + ctx.refund_cutoff > concert.start_time:
            raise RefundWindowClosed(
                f"refunds close {ctx.refund_cutoff.total_seconds() / 3600:g} hours before "
                f"the concert starts at {concert.start_time.isoformat()}"
            )
        payment = uow.transactions.succeeded_payment(order.id)
        if payment is None:  # đơn paid luôn có giao dịch thu tiền; thiếu là dữ liệu hỏng
            raise InvalidState("order has no settled payment to refund")

        if not uow.orders.mark_refunded(order.id, ctx.user_id):
            raise InvalidState("order is no longer paid")
        release_sold(uow, order)
        reason = "cancelled by customer"
        uow.transactions.record(
            order_id=order.id, payment_id=payment.payment_id, provider=ctx.provider,
            type="refund", status="pending", amount=order.total_amount,
            raw_log=json.dumps({"event": "refund_requested", "reason": reason}),
        )
        return Cancellation(OrderData.from_order(order),
                            RefundRequest(payment.payment_id, order.total_amount, reason))


HELD = HeldState()
PAID = PaidState()
_STATES = {state.name: state for state in (
    HELD, PAID,
    OrderState("expired"), OrderState("cancelled"), OrderState("failed"), OrderState("refunded"),
)}


def state_of(order) -> OrderState:
    try:
        return _STATES[order.status]
    except KeyError:
        raise InvalidState(f"unknown order status {order.status}") from None
