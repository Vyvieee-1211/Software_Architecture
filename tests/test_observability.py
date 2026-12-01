"""Domain Events (Observer), circuit breaker half-open tăng dần và endpoint /ready."""
import pytest
from sqlalchemy.exc import OperationalError

from app.api import deps
from app.repositories.resilience import CircuitBreaker
from app.services.domain_events import DomainEvent, DomainEvents
from app.services.infrastructure_errors import CircuitOpen
from tests.test_api import auth_header, client  # noqa: F401  (fixture dùng chung)
from tests.test_booking_flow import expire_now, hold, now, pay, start_payment


# --- Domain Events -----------------------------------------------------------

def test_listener_error_does_not_break_other_listeners():
    seen = []

    def broken(event):
        raise RuntimeError("listener down")

    DomainEvents(broken, seen.append).publish(DomainEvent("OrderHeld", 1, now(), 2))
    assert [e.name for e in seen] == ["OrderHeld"]


@pytest.fixture
def events(monkeypatch):
    """Thay bộ lắng nghe của tiến trình bằng một bộ ghi lại sự kiện."""
    seen = []
    monkeypatch.setattr(deps.domain_events, "_listeners", (seen.append,))
    return seen


def test_booking_flow_publishes_events_after_commit(client, events):
    h = auth_header(client)
    order = hold(client, h, quantity=2)
    assert [(e.name, e.order_id, e.quantity) for e in events] == [("OrderHeld", order["id"], 2)]

    payment = start_payment(client, h, order["id"])
    pay(client, payment, settle=False)
    assert len(events) == 1  # webhook mới ghi inbox: chưa chốt, chưa phát gì

    pay(client, payment)  # trùng (inbox bỏ qua) rồi worker chốt sự kiện đầu
    paid = [e for e in events if e.name in ("OrderPaid", "TicketsIssued")]
    assert [(e.name, e.order_id) for e in paid] == [("OrderPaid", order["id"]), ("TicketsIssued", order["id"])]
    # Độ trễ webhook → QR tính từ lúc sự kiện vào inbox.
    assert paid[1].webhook_to_qr_ms is not None and paid[1].webhook_to_qr_ms >= 0

    pay(client, payment)  # gửi lại sau khi đã chốt: không phát lần hai
    assert sum(e.name == "TicketsIssued" for e in events) == 1


def test_expired_hold_publishes_hold_expired(client, events):
    h = auth_header(client)
    order = hold(client, h, quantity=1)
    expire_now(order["id"])
    assert deps.get_order_service().expire_holds() == 1
    assert [(e.name, e.order_id) for e in events][-1] == ("HoldExpired", order["id"])


def test_payment_after_expiry_publishes_no_paid_event(client, events):
    h = auth_header(client)
    order = hold(client, h, quantity=1)
    payment = start_payment(client, h, order["id"])
    expire_now(order["id"])
    pay(client, payment)  # tiền về muộn: hoàn tiền, không xuất vé
    assert not any(e.name in ("OrderPaid", "TicketsIssued") for e in events)


# --- Circuit breaker: half-open cho qua 1 → 2 → 4 phép thử -----------------------

class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def open_breaker(clock):
    breaker = CircuitBreaker(threshold=1, window=60, recovery=10, clock=clock, ramp_seconds=1)
    assert breaker.failure(breaker.acquire()) == 10  # Retry-After gợi ý = thời gian hồi phục
    return breaker


def test_open_breaker_rejects_until_recovery():
    clock = Clock()
    breaker = open_breaker(clock)
    with pytest.raises(CircuitOpen):
        breaker.acquire()
    clock.now = 10
    token = breaker.acquire()
    assert token[1] is True  # phép thử half-open


def test_half_open_ramps_probes_then_closes():
    clock = Clock()
    breaker = open_breaker(clock)
    clock.now = 10
    for limit in (1, 2, 4):
        tokens = [breaker.acquire() for _ in range(limit)]
        with pytest.raises(CircuitOpen):  # đợt này đã đủ phép thử
            breaker.acquire()
        for token in tokens:
            breaker.success(token)
        if limit < 4:
            with pytest.raises(CircuitOpen):  # chờ ramp_seconds trước đợt sau
                breaker.acquire()
            clock.now += 1
    assert breaker.is_closed()
    assert breaker.acquire()[1] is False  # đóng: mọi request đi qua, không còn là phép thử


def test_probe_failure_reopens_from_first_stage():
    clock = Clock()
    breaker = open_breaker(clock)
    clock.now = 10
    breaker.success(breaker.acquire())  # qua đợt 1
    clock.now += 1
    first, second = breaker.acquire(), breaker.acquire()
    breaker.failure(first)  # DB lại lỗi giữa đợt 2
    assert not breaker.is_closed()
    breaker.success(second)  # kết quả muộn của thế hệ cũ bị bỏ qua
    with pytest.raises(CircuitOpen):
        breaker.acquire()
    clock.now += 10
    breaker.acquire()
    with pytest.raises(CircuitOpen):  # quay lại đợt 1: chỉ một phép thử
        breaker.acquire()


# --- /ready ----------------------------------------------------------------------

def test_ready_checks_database(client, monkeypatch):
    assert client.get("/ready").json() == {"status": "ready"}

    def down(session_factory):
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    monkeypatch.setattr(deps, "check_database", down)
    r = client.get("/ready")
    assert r.status_code == 503 and r.json()["error"] == "DatabaseUnavailable"
    assert "Retry-After" in r.headers
    assert client.get("/health").status_code == 200  # liveness không phụ thuộc DB
