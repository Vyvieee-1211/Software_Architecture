"""Hoàn vé về kho. Đây là NƠI DUY NHẤT trả lại tồn kho và dòng vé.

Chỉ gọi ngay sau khi câu UPDATE chuyển trạng thái có điều kiện đã đổi đúng một dòng;
đó là điều bảo đảm mỗi đơn chỉ được hoàn kho một lần.
"""
from app.services.unit_of_work import UnitOfWork


def release_hold(uow: UnitOfWork, order) -> None:
    """Hoàn kho cho một đơn VỪA rời trạng thái `held` trong chính transaction này."""
    _return_stock(uow, order, "held")


def release_sold(uow: UnitOfWork, order) -> None:
    """Hoàn kho cho một đơn VỪA rời trạng thái `paid` (hoàn tiền): vé đã bán quay về
    kho và mã QR bị thu hồi. Cùng điều kiện gọi như `release_hold`."""
    _return_stock(uow, order, "sold")


def _return_stock(uow: UnitOfWork, order, ticket_status: str) -> None:
    uow.tickets.release(order.id, ticket_status)
    uow.ticket_types.release(order.ticket_type_id, order.quantity)
