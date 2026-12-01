"""Transactional Outbox của thanh toán qua API và repository SQL thật (SQLite trong bộ nhớ).

Logic thử lại / bỏ cuộc / mã rào có unit test với repo giả ở tests/test_payment_service.py;
ở đây kiểm tra phần SQL: ghi outbox cùng transaction, nhận việc, hạn thuê, ghi kết quả.
"""
from datetime import timedelta

from sqlalchemy import select

from app.api import deps
from app.repositories import database
from app.repositories.models import PaymentOutbox
from app.repositories.payment_outbox_repo import PaymentOutboxRepository
from app.services.errors import PaymentGatewayError
from app.services.payment_service import PaymentService
from tests.test_api import auth_header, client  # noqa: F401  (fixture dùng chung)
from tests.test_booking_flow import drain_outbox, expire_now, hold, now, paid_order, pay, start_payment


def outbox(order_id):
    with database.SessionLocal() as db:
        return [(m.kind, m.status, m.attempts) for m in PaymentOutboxRepository(db).list_by_order(order_id)]


def test_paid_order_records_tickets_issued_event(client):
    h = auth_header(client)
    order = paid_order(client, h, quantity=2)
    assert outbox(order["id"]) == [("tickets_issued", "pending", 0)]
    assert drain_outbox() == 1
    assert outbox(order["id"]) == [("tickets_issued", "sent", 1)]
    with database.SessionLocal() as db:
        message = db.scalar(select(PaymentOutbox).where(PaymentOutbox.order_id == order["id"]))
        assert message.sent_at >= message.created_at  # đủ dữ liệu đo độ trễ chốt đơn → gửi


def test_late_payment_queues_refund_instead_of_calling_gateway(client, monkeypatch):
    calls = []
    original = deps.payment_gateway.refund
    monkeypatch.setattr(deps.payment_gateway, "refund",
                        lambda *a, **kw: (calls.append(kw["request_id"]), original(*a, **kw))[1])
    h = auth_header(client)
    order = hold(client, h, quantity=1)
    payment = start_payment(client, h, order["id"])
    expire_now(order["id"])

    assert pay(client, payment).json()["result"] == "accepted"  # pay() cho worker inbox chốt luôn
    assert calls == [] and outbox(order["id"]) == [("refund", "pending", 0)]
    assert drain_outbox() == 1
    assert calls == [f"refund:mock:{payment['payment_id']}"]
    assert outbox(order["id"]) == [("refund", "sent", 1)]


def test_relay_dying_mid_send_is_recovered_after_lease(client, monkeypatch):
    """Relay nhận việc rồi chết (lỗi không bắt được giữa lúc gọi cổng): dòng vẫn `pending`,
    hết hạn thuê thì relay khác gửi lại với cùng mã yêu cầu."""
    h = auth_header(client)
    order = paid_order(client, h, quantity=1)
    drain_outbox()
    assert client.delete(f"/orders/{order['id']}", headers=h).json()["status"] == "refunded"

    clock = [now()]
    svc = PaymentService(deps._uow, deps.get_payment_gateways(), deps.ticket_codes.issue,
                         clock=lambda: clock[0], outbox_lease_seconds=60)

    class ProcessDied(BaseException):  # không phải Exception: relay không bắt được
        pass

    def die(*args, **kwargs):
        raise ProcessDied

    original = deps.payment_gateway.refund
    monkeypatch.setattr(deps.payment_gateway, "refund", die)
    try:
        svc.relay_next()
    except ProcessDied:
        pass
    monkeypatch.setattr(deps.payment_gateway, "refund", original)  # tiến trình mới, cổng bình thường
    assert outbox(order["id"])[-1] == ("refund", "pending", 1)

    assert svc.drain_outbox() == 0  # còn trong hạn thuê
    clock[0] += timedelta(seconds=61)
    assert svc.drain_outbox() == 1
    assert outbox(order["id"])[-1] == ("refund", "sent", 2)


def test_gateway_down_schedules_retry_and_records_error(client, monkeypatch):
    h = auth_header(client)
    order = paid_order(client, h, quantity=1)
    drain_outbox()

    def down(*args, **kwargs):
        raise PaymentGatewayError("timeout")

    monkeypatch.setattr(deps.payment_gateway, "refund", down)
    client.delete(f"/orders/{order['id']}", headers=h)
    before = now()
    drain_outbox()
    with database.SessionLocal() as db:
        message = db.scalar(select(PaymentOutbox).where(PaymentOutbox.order_id == order["id"],
                                                        PaymentOutbox.kind == "refund"))
        assert (message.status, message.attempts, message.last_error) == ("pending", 1, "timeout")
        assert message.next_attempt_at > before  # backoff, không gửi lại ngay
