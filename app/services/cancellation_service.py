"""Huỷ đơn (DELETE /orders/{id}) theo State pattern, trong MỘT Unit of Work.

Trước: router gọi OrderService.get_order (UoW 1) để xem trạng thái, rồi gọi
cancel_order hoặc refund_order (UoW 2, đọc đơn thêm lần nữa). Cộng kết nối của
get_current_user là 3 lần lấy kết nối cho một lần huỷ đơn giữ chỗ.
Giờ: đọc đơn, chọn đối tượng trạng thái, chuyển trạng thái, hoàn kho trong cùng UoW
→ 2 lần (xác thực + huỷ). Đơn đã thanh toán: lệnh hoàn tiền được ghi vào outbox trong
chính UoW đó; relay gọi cổng sau (không gọi cổng trong request).
"""
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from app.services.domain_events import DomainEvent, DomainEvents
from app.services.errors import Forbidden, InvalidState, NotFound
from app.services.inventory import release_hold
from app.services.order_data import OrderData
from app.services.order_states import Cancellation, state_of
from app.services.payment_service import PaymentService
from app.services.single_flight import SingleFlight
from app.services.unit_of_work import UnitOfWork


@dataclass(frozen=True)
class _Expired:
    """Đơn giữ chỗ đã quá hạn lúc khách bấm huỷ: đã chuyển `expired` và hoàn kho."""
    order_id: int
    quantity: int


class CancellationService:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], payments: PaymentService,
                 execute=None, *, flights: SingleFlight | None = None,
                 events: DomainEvents | None = None):
        self.uow_factory = uow_factory
        self.payments = payments
        self.execute = execute or (lambda operation: operation())
        # Dùng chung một SingleFlight cho cả tiến trình thì mới gộp được request trùng.
        self.flights = flights or SingleFlight()
        self.events = events if events is not None else DomainEvents()

    def cancel(self, user_id: int, order_id: int) -> OrderData:
        """Huỷ đơn: đang giữ chỗ → trả vé về kho; đã thanh toán → thu hồi vé và hoàn tiền.

        Hai lần bấm huỷ cùng lúc trong một tiến trình được gộp: lần sau nhận đúng kết quả
        của lần đầu thay vì cùng tranh khoá dòng đơn rồi nhận InvalidState.
        """
        result, _shared = self.flights.do(("cancel", user_id, order_id),
                                          lambda: self._cancel(user_id, order_id))
        return result

    def _cancel(self, user_id, order_id) -> OrderData:
        outcome = self.execute(lambda: self._cancel_in_uow(user_id, order_id))
        if isinstance(outcome, _Expired):
            # Phát SAU commit, như OrderService._expire.
            self.events.publish(DomainEvent("HoldExpired", outcome.order_id,
                                            self.payments.clock(), outcome.quantity))
            raise InvalidState("order already expired")
        if outcome.refund_queued:
            self.payments.on_outbox()  # đánh thức relay gửi lệnh hoàn tiền
        return outcome.order

    def _cancel_in_uow(self, user_id, order_id) -> Cancellation | _Expired:
        with self.uow_factory() as uow:
            order = uow.orders.get_by_id(order_id)
            if order is None:
                raise NotFound(f"order {order_id}")
            if order.user_id != user_id:
                raise Forbidden("not your order")
            ctx = self.payments.cancel_context(user_id)
            if order.status == "held" and order.expires_at <= ctx.now:
                # Hết hạn lười giống GET /orders/{id}: giữ chỗ đã quá hạn thì hết hạn (hoàn kho)
                # chứ không thành "đã huỷ"; khách nhận InvalidState như trước khi gộp UoW.
                return self._expire_in(uow, order, ctx.now)
            cancellation = state_of(order).cancel(ctx, uow, order)
            uow.commit()
        return cancellation

    @staticmethod
    def _expire_in(uow: UnitOfWork, order, now: datetime) -> _Expired:
        # UPDATE có điều kiện: thua cuộc đua (vừa thanh toán/huỷ/sweeper) thì không hoàn kho.
        if not uow.orders.mark_expired(order.id, now):
            raise InvalidState("order is no longer held")
        release_hold(uow, order)
        expired = _Expired(order.id, order.quantity)
        uow.commit()
        return expired
