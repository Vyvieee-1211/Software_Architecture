"""Inbox của thanh toán qua API và repository SQL thật (SQLite trong bộ nhớ).

Webhook / IPN / trang quay về chỉ kiểm chữ ký và ghi `payment_inbox`; worker chốt đơn sau.
Cạnh tranh nhiều worker trên PostgreSQL thật: tests/test_postgres_concurrency.py.
"""
from datetime import timedelta

from sqlalchemy import func, select

from app.api import deps
from app.repositories import database
from app.repositories.models import PaymentInbox, Transaction
from app.repositories.payment_inbox_repo import PaymentInboxRepository
from app.repositories.payment_outbox_repo import PaymentOutboxRepository
from app.services.payment_service import PaymentService
from tests.test_api import auth_header, client  # noqa: F401  (fixture dùng chung)
from tests.test_booking_flow import (
    drain_inbox, events, hold, now, order_status, pay, remaining, start_payment,
)


def inbox(order_id):
    with database.SessionLocal() as db:
        return PaymentInboxRepository(db).list_by_order(order_id)


def held_payment(client, headers, quantity=1):
    order = hold(client, headers, quantity=quantity)
    return order, start_payment(client, headers, order["id"])


def worker(clock, **kw):
    """PaymentService với đồng hồ điều khiển được, để kiểm tra backoff của worker inbox."""
    return PaymentService(deps._uow, deps.get_payment_gateways(), deps.ticket_codes.issue,
                          clock=lambda: clock[0], **kw)


def test_webhook_only_records_event_and_worker_settles_it(client):
    h = auth_header(client)
    order, payment = held_payment(client, h, quantity=2)

    r = pay(client, payment, settle=False)
    assert r.status_code == 200 and r.json() == {"result": "accepted", "order_id": order["id"]}
    # Request webhook không chốt đơn: chưa có vé, sổ chưa ghi tiền về.
    assert order_status(client, h, order["id"]) == "held"
    assert events(order["id"]) == [("payment", "pending")]
    (event,) = inbox(order["id"])
    assert (event.event_key, event.status, event.attempts, event.processed_at) == \
        ("payment:succeeded", "pending", 0, None)
    assert event.provider == "mock" and event.payment_id == payment["payment_id"]
    assert float(event.amount) == 200 and event.raw

    assert drain_inbox() == 1
    assert order_status(client, h, order["id"]) == "paid"
    (event,) = inbox(order["id"])
    assert (event.status, event.result) == ("done", "paid")
    assert event.processed_at >= event.received_at  # độ trễ webhook → vé đo được từ hai mốc này
    with database.SessionLocal() as db:
        kinds = [m.kind for m in PaymentOutboxRepository(db).list_by_order(order["id"])]
    assert kinds == ["tickets_issued"]


def test_duplicate_webhook_is_one_skipped_insert(client):
    h = auth_header(client)
    order, payment = held_payment(client, h)
    assert pay(client, payment, settle=False).json()["result"] == "accepted"
    assert pay(client, payment, settle=False).json()["result"] == "duplicate"
    assert len(inbox(order["id"])) == 1
    assert drain_inbox() == 1 and drain_inbox() == 0
    # Gửi lại sau khi đã chốt vẫn chỉ là duplicate, không mở lại sự kiện.
    assert pay(client, payment).json()["result"] == "duplicate"
    assert events(order["id"]) == [("payment", "pending"), ("payment", "succeeded")]


def test_failed_payment_event_releases_hold(client):
    h = auth_header(client)
    order, payment = held_payment(client, h, quantity=2)
    pay(client, payment, result="failed", settle=False)
    assert remaining(client) == 1  # chưa xử lý: vé vẫn đang giữ
    drain_inbox()
    (event,) = inbox(order["id"])
    assert (event.event_key, event.result) == ("payment:failed", "failed")
    assert order_status(client, h, order["id"]) == "failed" and remaining(client) == 3


def test_unknown_payment_and_bad_signature_write_nothing(client):
    headers, body = deps.payment_gateway.build_webhook("pay_unknown", 100, True)
    r = client.post("/payments/webhook", content=body, headers=headers)
    assert r.status_code == 404 and r.json()["error"] == "NotFound"

    r = client.post("/payments/webhook", content=body, headers={"X-Mock-Signature": "forged"})
    assert r.status_code == 401
    with database.SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(PaymentInbox)) == 0


def test_processing_error_is_retried_with_backoff(client, monkeypatch):
    h = auth_header(client)
    order, payment = held_payment(client, h)
    pay(client, payment, settle=False)

    original = PaymentService._apply_in
    calls = []

    def flaky(self, uow, event, provider):
        calls.append(event.payment_id)
        if len(calls) == 1:
            raise RuntimeError("worker crashed")
        return original(self, uow, event, provider)

    monkeypatch.setattr(PaymentService, "_apply_in", flaky)
    clock = [now()]
    svc = worker(clock, inbox_retry_base_seconds=10, inbox_max_attempts=3)

    assert svc.drain_inbox() == 1  # lần 1 lỗi, lần sau chưa tới hạn
    (event,) = inbox(order["id"])
    assert (event.status, event.attempts) == ("pending", 1)
    assert event.last_error == "RuntimeError: worker crashed"
    assert event.next_attempt_at == clock[0] + timedelta(seconds=10)
    # Transaction chốt đơn đã rollback: không có nửa vời.
    assert order_status(client, h, order["id"]) == "held"
    assert events(order["id"]) == [("payment", "pending")]

    assert svc.drain_inbox() == 0
    clock[0] += timedelta(seconds=10)
    assert svc.drain_inbox() == 1
    (event,) = inbox(order["id"])
    assert (event.status, event.result, event.attempts) == ("done", "paid", 1)
    assert order_status(client, h, order["id"]) == "paid"


def test_event_fails_after_max_attempts(client, monkeypatch):
    h = auth_header(client)
    order, payment = held_payment(client, h)
    pay(client, payment, settle=False)

    def broken(self, uow, event, provider):
        raise RuntimeError("bug")

    monkeypatch.setattr(PaymentService, "_apply_in", broken)
    clock = [now()]
    svc = worker(clock, inbox_retry_base_seconds=1, inbox_max_attempts=2)
    svc.drain_inbox()
    clock[0] += timedelta(hours=1)
    svc.drain_inbox()

    (event,) = inbox(order["id"])
    assert (event.status, event.attempts) == ("failed", 2) and event.processed_at is not None
    clock[0] += timedelta(hours=1)
    assert svc.drain_inbox() == 0  # sự kiện `failed` chờ xử lý tay, không lấy lại


def test_wrong_amount_event_queues_refund(client):
    h = auth_header(client)
    order, payment = held_payment(client, h)
    amount = 1  # đơn 100, cổng báo 1: không chốt đơn, hoàn lại đúng số đã thu
    headers, body = deps.payment_gateway.build_webhook(payment["payment_id"], amount, True)
    assert client.post("/payments/webhook", content=body, headers=headers).json()["result"] == "accepted"
    drain_inbox()
    (event,) = inbox(order["id"])
    assert event.result == "refund_pending"
    with database.SessionLocal() as db:
        refund = db.scalar(select(Transaction).where(Transaction.order_id == order["id"],
                                                     Transaction.type == "refund"))
    assert refund.status == "pending" and float(refund.amount) == amount
