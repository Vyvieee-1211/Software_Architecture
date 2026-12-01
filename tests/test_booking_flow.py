"""Luồng giữ chỗ → thanh toán → xuất vé QR / hoàn kho, đi qua API và cổng thanh toán giả lập."""
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

from sqlalchemy import func, select, update

from app.api import deps
from app.repositories import database
from app.services.errors import PaymentGatewayError
from app.repositories.models import Concert, Order, PaymentOutbox, Ticket, TicketType, Transaction
from tests.conftest import add_ticket_type
from tests.test_api import auth_header, client, place_order  # noqa: F401  (fixture dùng chung)


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def remaining(client, index=0):
    return client.get("/concerts/1/ticket-types").json()[index]["remaining"]


def hold(client, headers, quantity=2, ticket_type_id=1):
    r = place_order(client, json={"ticket_type_id": ticket_type_id, "quantity": quantity}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def start_payment(client, headers, order_id):
    r = client.post(f"/orders/{order_id}/pay", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def pay(client, payment, result="success", settle=True):
    """Cổng giả lập báo kết quả. Webhook chỉ ghi inbox; `settle` cho worker inbox chốt luôn."""
    token = parse_qs(urlparse(payment["payment_url"]).query)["token"][0]
    r = client.post("/mock-gateway/pay", json={"token": token, "result": result})
    if settle:
        drain_inbox()
    return r


def drain_inbox():
    return deps.get_payment_service(deps.get_payment_gateways()).drain_inbox()


def drain_outbox():
    return deps.get_payment_service(deps.get_payment_gateways()).drain_outbox()


def order_status(client, headers, order_id):
    return client.get(f"/orders/{order_id}", headers=headers).json()["status"]


def expire_now(order_id):
    with database.SessionLocal() as db:
        db.execute(update(Order).where(Order.id == order_id).values(expires_at=now() - timedelta(seconds=1)))
        db.commit()


def ticket_rows(status):
    with database.SessionLocal() as db:
        return db.scalar(select(func.count()).select_from(Ticket).where(Ticket.status == status))


def test_hold_sets_price_expiry_and_holds_ticket_rows(client):
    h = auth_header(client)
    before = now()
    order = hold(client, h, quantity=2)

    assert order["status"] == "held"
    assert float(order["unit_price"]) == 100 and float(order["total_amount"]) == 200
    expires_at = datetime.fromisoformat(order["expires_at"])
    assert timedelta(minutes=11) < expires_at - before <= timedelta(minutes=12, seconds=5)
    assert remaining(client) == 1
    assert ticket_rows("held") == 2 and ticket_rows("available") == 1

    tickets = client.get(f"/orders/{order['id']}/tickets", headers=h).json()
    assert [t["status"] for t in tickets] == ["held", "held"]
    assert all(t["qr_code"] is None for t in tickets)


def test_successful_payment_issues_qr_tickets(client):
    h = auth_header(client)
    order = hold(client, h, quantity=2)
    payment = start_payment(client, h, order["id"])
    assert float(payment["amount"]) == 200 and payment["provider"] == "mock"

    r = pay(client, payment)
    assert r.status_code == 200
    assert r.json() == {"result": "accepted", "order_id": order["id"]}

    paid = client.get(f"/orders/{order['id']}", headers=h).json()
    assert paid["status"] == "paid" and paid["paid_at"] is not None
    tickets = client.get(f"/orders/{order['id']}/tickets", headers=h).json()
    assert len(tickets) == 2
    assert all(t["status"] == "sold" and t["qr_code"] for t in tickets)
    assert len({t["qr_code"] for t in tickets}) == 2
    assert deps.ticket_codes.verify(tickets[0]["qr_code"]) == tickets[0]["id"]
    assert deps.ticket_codes.verify(tickets[0]["qr_code"][:-2] + "xx") is None

    qr = client.get(f"/orders/{order['id']}/tickets/{tickets[0]['id']}/qr", headers=h)
    assert qr.status_code == 200 and qr.headers["content-type"].startswith("image/svg+xml")

    # Kho không đổi khi chốt: vé đã bị trừ từ lúc giữ chỗ.
    assert remaining(client) == 1


def test_failed_payment_returns_tickets(client):
    h = auth_header(client)
    order = hold(client, h, quantity=2)
    r = pay(client, start_payment(client, h, order["id"]), result="failed")
    assert r.json() == {"result": "accepted", "order_id": order["id"]}
    assert order_status(client, h, order["id"]) == "failed"
    assert remaining(client) == 3
    assert ticket_rows("available") == 3


def test_duplicate_webhook_is_applied_once(client):
    h = auth_header(client)
    order = hold(client, h, quantity=1)
    payment = start_payment(client, h, order["id"])
    assert pay(client, payment).json()["result"] == "accepted"
    assert pay(client, payment).json()["result"] == "duplicate"
    with database.SessionLocal() as db:
        events = db.execute(select(Transaction.type, Transaction.status)
                            .where(Transaction.order_id == order["id"]).order_by(Transaction.id)).all()
    assert events == [("payment", "pending"), ("payment", "succeeded")]
    assert ticket_rows("sold") == 1


def test_pay_twice_reuses_pending_payment(client):
    h = auth_header(client)
    order = hold(client, h, quantity=1)
    first = start_payment(client, h, order["id"])
    assert start_payment(client, h, order["id"]) == first


def test_webhook_with_bad_signature_is_rejected(client):
    h = auth_header(client)
    order = hold(client, h, quantity=1)
    payment = start_payment(client, h, order["id"])
    body = f'{{"payment_id": "{payment["payment_id"]}", "amount": "100", "status": "succeeded"}}'
    r = client.post("/payments/webhook", content=body, headers={"X-Mock-Signature": "forged"})
    assert r.status_code == 401 and r.json()["error"] == "InvalidWebhookSignature"
    assert client.get(f"/orders/{order['id']}", headers=h).json()["status"] == "held"


def test_webhook_through_real_endpoint(client):
    h = auth_header(client)
    order = hold(client, h, quantity=1)
    payment = start_payment(client, h, order["id"])
    headers, body = deps.payment_gateway.build_webhook(payment["payment_id"], 100, True)
    r = client.post("/payments/webhook", content=body, headers=headers)
    assert r.status_code == 200 and r.json()["result"] == "accepted"
    assert order_status(client, h, order["id"]) == "held"  # webhook chỉ ghi inbox
    assert drain_inbox() == 1
    assert order_status(client, h, order["id"]) == "paid"


def test_expired_hold_returns_tickets_and_cannot_be_paid(client):
    h = auth_header(client)
    order = hold(client, h, quantity=2)
    expire_now(order["id"])

    r = client.post(f"/orders/{order['id']}/pay", headers=h)
    assert r.status_code == 409 and r.json()["error"] == "HoldExpired"

    assert deps.get_order_service().expire_holds() == 1
    assert deps.get_order_service().expire_holds() == 0  # chạy lại không hoàn thêm
    assert client.get(f"/orders/{order['id']}", headers=h).json()["status"] == "expired"
    assert remaining(client) == 3 and ticket_rows("available") == 3


def test_reading_overdue_order_expires_it_without_sweeper(client):
    h = auth_header(client)
    order = hold(client, h, quantity=2)
    expire_now(order["id"])
    assert remaining(client) == 1  # sweeper chưa chạy

    assert client.get(f"/orders/{order['id']}", headers=h).json()["status"] == "expired"
    assert remaining(client) == 3 and ticket_rows("available") == 3
    assert deps.get_order_service().expire_holds() == 0
    assert client.delete(f"/orders/{order['id']}", headers=h).json()["error"] == "InvalidState"


def test_payment_arriving_after_expiry_is_refunded_not_issued(client):
    h = auth_header(client)
    order = hold(client, h, quantity=2)
    payment = start_payment(client, h, order["id"])
    expire_now(order["id"])  # khách trả tiền đúng lúc hết 12 phút

    r = pay(client, payment)
    assert r.json()["result"] == "accepted"
    assert ticket_rows("sold") == 0
    drain_outbox()  # relay gửi lệnh hoàn đã ghi trong outbox
    with database.SessionLocal() as db:
        events = db.execute(select(Transaction.type, Transaction.status)
                            .where(Transaction.order_id == order["id"]).order_by(Transaction.id)).all()
    assert events == [("payment", "pending"), ("payment", "succeeded"),
                      ("refund", "pending"), ("refund", "succeeded")]

    assert deps.get_order_service().expire_holds() == 1
    assert remaining(client) == 3


def test_wrong_amount_is_refunded_not_issued(client):
    h = auth_header(client)
    order = hold(client, h, quantity=2)
    payment = start_payment(client, h, order["id"])
    headers, body = deps.payment_gateway.build_webhook(payment["payment_id"], 1, True)
    assert client.post("/payments/webhook", content=body, headers=headers).json()["result"] == "accepted"
    drain_inbox()
    assert client.get(f"/orders/{order['id']}", headers=h).json()["status"] == "held"
    assert events(order["id"])[-1] == ("refund", "pending")


def test_cancel_hold_returns_tickets(client):
    h = auth_header(client)
    order = hold(client, h, quantity=3)
    assert client.delete(f"/orders/{order['id']}", headers=h).json()["status"] == "cancelled"
    assert remaining(client) == 3 and ticket_rows("available") == 3
    assert client.post(f"/orders/{order['id']}/pay", headers=h).status_code == 409


def test_hold_limit_per_user(client):
    with database.SessionLocal() as db:
        add_ticket_type(db, id=2, concert_id=1, name="Big", price=10, total_quantity=50)
        db.commit()
    h = auth_header(client)
    hold(client, h, quantity=8, ticket_type_id=2)
    r = place_order(client, json={"ticket_type_id": 2, "quantity": 3}, headers=h)
    assert r.status_code == 409 and r.json()["error"] == "HoldLimitExceeded"
    hold(client, h, quantity=2, ticket_type_id=2)  # vừa đủ 10

    # Người khác không bị ảnh hưởng.
    hold(client, auth_header(client, "other@example.com"), quantity=10, ticket_type_id=2)


def test_paid_and_expired_holds_do_not_count_toward_limit(client):
    with database.SessionLocal() as db:
        add_ticket_type(db, id=2, concert_id=1, name="Big", price=10, total_quantity=50)
        db.commit()
    h = auth_header(client)
    paid = hold(client, h, quantity=10, ticket_type_id=2)
    pay(client, start_payment(client, h, paid["id"]))
    stale = hold(client, h, quantity=10, ticket_type_id=2)
    expire_now(stale["id"])
    hold(client, h, quantity=10, ticket_type_id=2)


def test_cannot_book_after_concert_started(client):
    h = auth_header(client)
    with database.SessionLocal() as db:
        db.get(Concert, 1).start_time = now() - timedelta(minutes=1)
        db.commit()
    r = place_order(client, json={"ticket_type_id": 1, "quantity": 1}, headers=h)
    assert r.status_code == 400 and r.json()["error"] == "SaleClosed"
    assert remaining(client) == 3


def test_cannot_pay_or_view_other_users_order(client):
    owner = auth_header(client, "owner@example.com")
    other = auth_header(client, "other@example.com")
    order = hold(client, owner, quantity=1)
    assert client.post(f"/orders/{order['id']}/pay", headers=other).status_code == 403
    assert client.get(f"/orders/{order['id']}/tickets", headers=other).status_code == 403


def test_inventory_invariant_after_mixed_flow(client):
    """Mọi hạng vé: remaining + vé đang giữ/đã bán = total; vé trong bảng tickets khớp bộ đếm."""
    users = [auth_header(client, f"u{i}@example.com") for i in range(3)]
    paid = hold(client, users[0], quantity=1)
    pay(client, start_payment(client, users[0], paid["id"]))
    cancelled = hold(client, users[1], quantity=1)
    client.delete(f"/orders/{cancelled['id']}", headers=users[1])
    held = hold(client, users[2], quantity=1)
    expire_now(held["id"])
    deps.get_order_service().expire_holds()

    with database.SessionLocal() as db:
        ticket_type = db.get(TicketType, 1)
        active = db.scalar(select(func.coalesce(func.sum(Order.quantity), 0))
                           .where(Order.status.in_(["held", "paid"])))
        assert ticket_type.remaining + active == ticket_type.total_quantity
        assert ticket_rows("available") == ticket_type.remaining
        assert ticket_rows("sold") == 1 and ticket_rows("held") == 0


# --- Hủy đơn đã thanh toán (hoàn tiền) ---------------------------------------

def events(order_id):
    with database.SessionLocal() as db:
        return db.execute(select(Transaction.type, Transaction.status)
                          .where(Transaction.order_id == order_id).order_by(Transaction.id)).all()


def paid_order(client, headers, quantity=2):
    order = hold(client, headers, quantity=quantity)
    assert pay(client, start_payment(client, headers, order["id"])).json()["result"] == "accepted"
    assert order_status(client, headers, order["id"]) == "paid"
    return order


def test_refund_paid_order_returns_tickets_and_revokes_qr(client):
    h = auth_header(client)
    order = paid_order(client, h, quantity=2)
    old_codes = {t["qr_code"] for t in client.get(f"/orders/{order['id']}/tickets", headers=h).json()}

    r = client.delete(f"/orders/{order['id']}", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "refunded"
    assert client.get(f"/orders/{order['id']}", headers=h).json()["status"] == "refunded"
    drain_outbox()

    assert remaining(client) == 3 and ticket_rows("available") == 3 and ticket_rows("sold") == 0
    assert client.get(f"/orders/{order['id']}/tickets", headers=h).json() == []  # vé không còn thuộc đơn
    assert events(order["id"]) == [("payment", "pending"), ("payment", "succeeded"),
                                   ("refund", "pending"), ("refund", "succeeded")]
    with database.SessionLocal() as db:
        amounts = db.scalars(select(Transaction.amount).where(Transaction.order_id == order["id"],
                                                               Transaction.type == "refund")).all()
    assert all(float(a) == 200 for a in amounts)

    # Vé bán lại cho người khác nhận mã QR mới; mã cũ không dùng lại.
    other = auth_header(client, "other@example.com")
    resold = paid_order(client, other, quantity=2)
    new_codes = {t["qr_code"] for t in client.get(f"/orders/{resold['id']}/tickets", headers=other).json()}
    assert new_codes.isdisjoint(old_codes)


def test_refund_twice_is_rejected_and_refunds_once(client):
    h = auth_header(client)
    order = paid_order(client, h, quantity=1)
    assert client.delete(f"/orders/{order['id']}", headers=h).status_code == 200
    r = client.delete(f"/orders/{order['id']}", headers=h)
    assert r.status_code == 409 and r.json() == {"error": "InvalidState", "detail": "order already refunded"}
    assert remaining(client) == 3
    assert events(order["id"]).count(("refund", "pending")) == 1


def test_refund_window_closes_before_concert(client):
    h = auth_header(client)
    order = paid_order(client, h, quantity=1)
    with database.SessionLocal() as db:
        db.get(Concert, 1).start_time = now() + timedelta(hours=23)  # mặc định phải cách 24h
        db.commit()
    r = client.delete(f"/orders/{order['id']}", headers=h)
    assert r.status_code == 409 and r.json()["error"] == "RefundWindowClosed"
    assert client.get(f"/orders/{order['id']}", headers=h).json()["status"] == "paid"
    assert remaining(client) == 2 and ticket_rows("sold") == 1
    assert events(order["id"]) == [("payment", "pending"), ("payment", "succeeded")]


def test_refund_other_users_order_forbidden(client):
    owner = auth_header(client, "owner@example.com")
    order = paid_order(client, owner, quantity=1)
    r = client.delete(f"/orders/{order['id']}", headers=auth_header(client, "other@example.com"))
    assert r.status_code == 403
    assert client.get(f"/orders/{order['id']}", headers=owner).json()["status"] == "paid"


def test_refund_gateway_failure_keeps_refund_in_outbox(client, monkeypatch):
    """Vé đã về kho, cổng hoàn tiền lỗi: đơn vẫn `refunded`, lệnh hoàn nằm lại outbox để
    relay gửi lại; sổ chưa có kết quả cho tới khi gửi được (hoặc bỏ cuộc)."""
    h = auth_header(client)
    order = paid_order(client, h, quantity=1)

    def broken_refund(payment_id, amount, reason, payment_raw="", request_id=None):
        raise PaymentGatewayError("gateway down")

    monkeypatch.setattr(deps.payment_gateway, "refund", broken_refund)
    r = client.delete(f"/orders/{order['id']}", headers=h)
    assert r.status_code == 200 and r.json()["status"] == "refunded"
    assert remaining(client) == 3
    drain_outbox()
    assert events(order["id"])[-1] == ("refund", "pending")
    with database.SessionLocal() as db:
        refund = db.scalar(select(PaymentOutbox).where(PaymentOutbox.order_id == order["id"],
                                                       PaymentOutbox.kind == "refund"))
        assert (refund.status, refund.attempts, refund.last_error) == ("pending", 1, "gateway down")


def test_refund_does_not_count_toward_hold_limit(client):
    with database.SessionLocal() as db:
        add_ticket_type(db, id=2, concert_id=1, name="Big", price=10, total_quantity=50)
        db.commit()
    h = auth_header(client)
    order = paid_order_of_type(client, h, 2, 10)
    client.delete(f"/orders/{order['id']}", headers=h)
    hold(client, h, quantity=10, ticket_type_id=2)


def paid_order_of_type(client, headers, ticket_type_id, quantity):
    order = hold(client, headers, quantity=quantity, ticket_type_id=ticket_type_id)
    assert pay(client, start_payment(client, headers, order["id"])).json()["result"] == "accepted"
    assert order_status(client, headers, order["id"]) == "paid"
    return order


def test_inventory_invariant_includes_refunded_orders(client):
    users = [auth_header(client, f"u{i}@example.com") for i in range(3)]
    refunded = paid_order(client, users[0], quantity=1)
    client.delete(f"/orders/{refunded['id']}", headers=users[0])
    paid_order(client, users[1], quantity=1)
    hold(client, users[2], quantity=1)

    with database.SessionLocal() as db:
        ticket_type = db.get(TicketType, 1)
        active = db.scalar(select(func.coalesce(func.sum(Order.quantity), 0))
                           .where(Order.status.in_(["held", "paid"])))
        assert ticket_type.remaining + active == ticket_type.total_quantity
        assert ticket_rows("available") == ticket_type.remaining == 1
        assert ticket_rows("sold") == 1 and ticket_rows("held") == 1
