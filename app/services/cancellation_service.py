"""Huỷ đơn (DELETE /orders/{id}) theo State pattern, trong MỘT Unit of Work.

Trước: router gọi OrderService.get_order (UoW 1) để xem trạng thái, rồi gọi
cancel_order hoặc refund_order (UoW 2, đọc đơn thêm lần nữa). Cộng kết nối của
get_current_user là 3 lần lấy kết nối cho một lần huỷ đơn giữ chỗ.
Giờ: đọc đơn, chọn đối tượng trạng thái, chuyển trạng thái, hoàn kho trong cùng UoW
→ 2 lần (xác thực + huỷ). Đơn đã thanh toán thêm một UoW ghi kết quả hoàn tiền sau
khi gọi cổng (không gọi cổng trong transaction).
"""
from collections.abc import Callable
from datetime import datetime, timezone

from app.services.errors import Forbidden, NotFound
from app.services.order_data import OrderData
from app.services.order_states import Cancellation, state_of
from app.services.payment_service import PaymentService
from app.services.single_flight import SingleFlight
from app.services.unit_of_work import UnitOfWork


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class CancellationService:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], payments: PaymentService,
                 execute=None, *, flights: SingleFlight | None = None):
        self.uow_factory = uow_factory
        self.payments = payments
        self.execute = execute or (lambda operation: operation())
        # Dùng chung một SingleFlight cho cả tiến trình thì mới gộp được request trùng.
        self.flights = flights or SingleFlight()

    def cancel(self, user_id: int, order_id: int) -> OrderData:
        """Huỷ đơn: đang giữ chỗ → trả vé về kho; đã thanh toán → thu hồi vé và hoàn tiền.

        Hai lần bấm huỷ cùng lúc trong một tiến trình được gộp: lần sau nhận đúng kết quả
        của lần đầu thay vì cùng tranh khoá dòng đơn rồi nhận InvalidState.
        """
        result, _shared = self.flights.do(("cancel", user_id, order_id),
                                          lambda: self._cancel(user_id, order_id))
        return result

    def _cancel(self, user_id, order_id) -> OrderData:
        cancellation = self.execute(lambda: self._cancel_in_uow(user_id, order_id))
        if cancellation.refund is not None:
            refund = cancellation.refund
            self.payments.settle_refund(cancellation.order.id, refund.payment_id,
                                        refund.amount, refund.reason)
        return cancellation.order

    def _cancel_in_uow(self, user_id, order_id) -> Cancellation:
        with self.uow_factory() as uow:
            order = uow.orders.get_by_id(order_id)
            if order is None:
                raise NotFound(f"order {order_id}")
            if order.user_id != user_id:
                raise Forbidden("not your order")
            cancellation = state_of(order).cancel(self.payments.cancel_context(user_id), uow, order)
            uow.commit()
        return cancellation
