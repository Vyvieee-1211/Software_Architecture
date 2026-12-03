"""Các pattern giảm tải: xử lý hàng đợi theo lô (SAVEPOINT, gom theo hạng vé), State pattern
cho huỷ đơn trong một UoW, gộp request trùng (single-flight), LISTEN/NOTIFY trên SQLite."""
import threading
import time

import pytest

from app.api import deps
from app.repositories import database
from app.repositories.models import Ticket, TicketType
from app.repositories.queue_listener import build_queue_listener
from app.services.errors import InvalidState
from app.services.single_flight import SingleFlight
from tests.conftest import add_ticket_type
from tests.test_api import auth_header, client, drain_order_queue, place_order  # noqa: F401
from tests.test_booking_flow import expire_now


@pytest.fixture
def events(monkeypatch):
    """Thay bộ lắng nghe Domain Events của tiến trình bằng một bộ ghi lại sự kiện."""
    seen = []
    monkeypatch.setattr(deps.domain_events, "_listeners", (seen.append,))
    return seen


def status_of(client, location, headers):
    return client.get(location, headers=headers).json()


def stock(ticket_type_id):
    with database.SessionLocal() as db:
        available = db.query(Ticket).filter_by(ticket_type_id=ticket_type_id, status="available").count()
        return db.get(TicketType, ticket_type_id).remaining, available


# --- Hàng đợi theo lô ---------------------------------------------------------

def test_batch_isolates_business_failures_with_savepoints(client):
    """Một lô 3 yêu cầu cùng hạng vé (còn 3 vé): yêu cầu giữa hết vé chỉ huỷ phần của nó,
    hai yêu cầu còn lại vẫn được giữ chỗ trong CÙNG transaction của lô."""
    users = [auth_header(client, f"u{i}@example.com") for i in range(3)]
    quantities = [2, 2, 1]
    locations = [client.post("/orders", json={"ticket_type_id": 1, "quantity": q}, headers=h).headers["Location"]
                 for q, h in zip(quantities, users)]

    assert deps.get_order_request_service().process_next() == 3  # cả lô trong một lượt

    results = [status_of(client, loc, h) for loc, h in zip(locations, users)]
    assert [r["status"] for r in results] == ["succeeded", "failed", "succeeded"]
    assert results[1]["error"] == "SoldOut" and results[1]["order_id"] is None
    # Đơn được chèn TRƯỚC khi trừ kho (create_idempotent) rồi mới gặp SoldOut: savepoint
    # phải huỷ cả dòng đơn đó, không để lại đơn mồ côi.
    assert client.get("/orders/me", headers=users[1]).json() == []
    # Bất biến tồn kho: phần dở của yêu cầu lỗi đã bị rollback về savepoint.
    assert stock(1) == (0, 0)


def test_batch_publishes_order_held_after_commit_for_created_orders_only(client, events):
    users = [auth_header(client, f"e{i}@example.com") for i in range(3)]
    for q, h in zip([2, 2, 1], users):
        client.post("/orders", json={"ticket_type_id": 1, "quantity": q}, headers=h)

    assert deps.get_order_request_service().process_next() == 3

    held = [(e.name, e.quantity) for e in events]
    assert held == [("OrderHeld", 2), ("OrderHeld", 1)]  # yêu cầu SoldOut không phát gì


def test_batch_groups_requests_of_the_same_ticket_type(client):
    with database.SessionLocal() as db:
        add_ticket_type(db, id=2, concert_id=1, name="VIP", price=200, total_quantity=5)
        db.commit()
    h1, h2, h3 = (auth_header(client, f"g{i}@example.com") for i in range(3))
    a = client.post("/orders", json={"ticket_type_id": 1, "quantity": 1}, headers=h1).headers["Location"]
    b = client.post("/orders", json={"ticket_type_id": 2, "quantity": 1}, headers=h2).headers["Location"]
    c = client.post("/orders", json={"ticket_type_id": 1, "quantity": 1}, headers=h3).headers["Location"]
    svc = deps.get_order_request_service()

    assert svc.process_next() == 2  # lô đầu: yêu cầu cũ nhất (hạng 1) + yêu cầu hạng 1 khác
    assert status_of(client, a, h1)["status"] == status_of(client, c, h3)["status"] == "succeeded"
    assert status_of(client, b, h2)["status"] == "pending"
    assert svc.process_next() == 1 and status_of(client, b, h2)["status"] == "succeeded"
    assert svc.process_next() == 0


def test_batch_size_one_processes_requests_one_by_one(client, monkeypatch):
    monkeypatch.setattr(deps.config, "ORDER_WORKER_BATCH_SIZE", 1)
    h = auth_header(client)
    for _ in range(2):
        client.post("/orders", json={"ticket_type_id": 1, "quantity": 1}, headers=h)
    svc = deps.get_order_request_service()
    assert svc.process_next() == 1 and svc.process_next() == 1 and svc.process_next() == 0


# --- State pattern: huỷ đơn trong một UoW --------------------------------------

def count_sessions(monkeypatch):
    opened = []
    real = deps.SessionLocal

    def counting():
        opened.append(1)
        return real()

    monkeypatch.setattr(deps, "SessionLocal", counting)
    return opened


def test_cancel_held_order_uses_one_unit_of_work(client, monkeypatch):
    h = auth_header(client)
    order = place_order(client, {"ticket_type_id": 1, "quantity": 2}, h).json()
    opened = count_sessions(monkeypatch)

    r = client.delete(f"/orders/{order['id']}", headers=h)

    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert len(opened) == 2  # xác thực + huỷ (trước đây 3: thêm một lần đọc trạng thái)
    assert stock(1) == (3, 3)


def test_cancel_overdue_hold_expires_it_in_the_same_unit_of_work(client, monkeypatch, events):
    """Như route cũ (GET rồi rẽ nhánh): giữ chỗ đã quá hạn thì hết hạn chứ không thành
    "đã huỷ", khách nhận InvalidState; vẫn chỉ 2 lần lấy kết nối."""
    h = auth_header(client)
    order = place_order(client, {"ticket_type_id": 1, "quantity": 2}, h).json()
    expire_now(order["id"])
    opened = count_sessions(monkeypatch)

    r = client.delete(f"/orders/{order['id']}", headers=h)

    assert r.status_code == 409 and r.json() == {"error": "InvalidState", "detail": "order already expired"}
    assert len(opened) == 2
    assert client.get(f"/orders/{order['id']}", headers=h).json()["status"] == "expired"
    assert stock(1) == (3, 3)
    assert [(e.name, e.order_id) for e in events][-1] == ("HoldExpired", order["id"])


def test_terminal_states_refuse_cancel(client):
    h = auth_header(client)
    order = place_order(client, {"ticket_type_id": 1, "quantity": 1}, h).json()
    assert client.delete(f"/orders/{order['id']}", headers=h).status_code == 200
    again = client.delete(f"/orders/{order['id']}", headers=h)
    assert again.status_code == 409 and again.json()["error"] == "InvalidState"
    assert stock(1) == (3, 3)  # không hoàn kho lần hai


# --- Single-flight ----------------------------------------------------------------

def test_single_flight_runs_concurrent_duplicates_once():
    flights, calls, release = SingleFlight(), [], threading.Event()

    def slow():
        calls.append(1)
        release.wait(5)
        return "kết quả"

    results = []
    threads = [threading.Thread(target=lambda: results.append(flights.do("k", slow))) for _ in range(5)]
    for t in threads:
        t.start()
    while flights.in_flight() == 0:
        time.sleep(0.001)
    time.sleep(0.05)  # để các luồng sau kịp vào chờ
    release.set()
    for t in threads:
        t.join()

    assert len(calls) == 1
    assert sorted(shared for _, shared in results) == [False, True, True, True, True]
    assert {value for value, _ in results} == {"kết quả"}
    assert flights.in_flight() == 0
    assert flights.do("k", lambda: "lần mới") == ("lần mới", False)  # xong rồi thì chạy lần mới


def test_single_flight_shares_errors_with_waiters():
    flights, started, release = SingleFlight(), threading.Event(), threading.Event()

    def failing():
        started.set()
        release.wait(5)
        raise InvalidState("order already cancelled")

    errors = []

    def call():
        try:
            flights.do("k", failing)
        except InvalidState as exc:
            errors.append(exc)

    leader = threading.Thread(target=call)
    leader.start()
    started.wait(5)
    follower = threading.Thread(target=call)
    follower.start()
    time.sleep(0.05)
    release.set()
    leader.join()
    follower.join()
    assert len(errors) == 2


def test_double_click_pay_creates_one_gateway_payment(client, monkeypatch):
    h = auth_header(client)
    order = place_order(client, {"ticket_type_id": 1, "quantity": 1}, h).json()
    gateway = deps.payment_gateway
    real_create, created = gateway.create_payment, []

    def slow_create(*args):
        created.append(args)
        time.sleep(0.2)  # cổng chậm: lần bấm thứ hai đến khi lần đầu chưa xong
        return real_create(*args)

    monkeypatch.setattr(gateway, "create_payment", slow_create)
    user_id = client.get("/auth/me", headers=h).json()["id"]
    results = []
    threads = [threading.Thread(target=lambda: results.append(
        deps.get_payment_service(deps.get_payment_gateways()).start_payment(user_id, order["id"])))
        for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(created) == 1
    assert len({p.payment_id for p in results}) == 1


# --- LISTEN/NOTIFY ----------------------------------------------------------------

@pytest.mark.parametrize("url", ["sqlite://", "sqlite:///./x.db"])
def test_listener_is_postgres_only(url):
    assert build_queue_listener(url, lambda: None) is None
