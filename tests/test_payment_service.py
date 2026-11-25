"""Unit test cho PaymentService.refund_order và outbox relay: repo giả in-memory, cổng giả, không cần DB."""
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.errors import Forbidden, InvalidState, NotFound, PaymentGatewayError, RefundWindowClosed
from app.services.payment_gateway import RefundResult
from app.services.payment_service import PaymentService
from tests.test_order_service import (
    FakeConcertRepo, FakeOrderRepo, FakeTicketTypeRepo, FakeUnitOfWork, NOW,
)

START = NOW + timedelta(days=2)


class FakeTicketRepo:
    def __init__(self):
        self.released = []  # (order_id, status)

    def release(self, order_id, status="held"):
        self.released.append((order_id, status))
        return 1


class FakeTransactionRepo:
    def __init__(self):
        self.rows = []

    def record(self, **values):
        key = (values["provider"], values["payment_id"], values["type"], values["status"])
        if any(r["key"] == key for r in self.rows):
            return False
        self.rows.append({"key": key, **values})
        return True

    def succeeded_payment(self, order_id):
        return next((SimpleNamespace(**r) for r in self.rows
                     if r["order_id"] == order_id and r["type"] == "payment" and r["status"] == "succeeded"),
                    None)

    def events(self, order_id):
        return [(r["type"], r["status"]) for r in self.rows if r["order_id"] == order_id]


class FakeOutboxRepo:
    """Outbox in-memory, cùng ngữ nghĩa thuê việc / mã rào `attempts` như bản SQL."""

    def __init__(self):
        self.rows = []

    def add(self, *, kind, order_id, provider, payment_id, amount, payload, now):
        row = SimpleNamespace(id=len(self.rows) + 1, kind=kind, order_id=order_id, provider=provider,
                              payment_id=payment_id, amount=amount, payload=payload, status="pending",
                              attempts=0, last_error=None, created_at=now, next_attempt_at=now, sent_at=None)
        self.rows.append(row)
        return row

    def claim_next(self, now, lease_until):
        due = [r for r in self.rows if r.status == "pending" and r.next_attempt_at <= now]
        if not due:
            return None
        row = min(due, key=lambda r: (r.next_attempt_at, r.id))
        row.attempts += 1
        row.next_attempt_at = lease_until
        return row

    def _row(self, message_id, attempt):
        row = self.rows[message_id - 1]
        return row if row.status == "pending" and row.attempts == attempt else None

    def mark_sent(self, message_id, attempt, now):
        if row := self._row(message_id, attempt):
            row.status, row.sent_at = "sent", now
        return row is not None

    def mark_retry(self, message_id, attempt, error, next_attempt_at):
        if row := self._row(message_id, attempt):
            row.last_error, row.next_attempt_at = error, next_attempt_at
        return row is not None

    def mark_dead(self, message_id, attempt, error):
        if row := self._row(message_id, attempt):
            row.status, row.last_error = "dead", error
        return row is not None

    def of_kind(self, kind):
        return [r for r in self.rows if r.kind == kind]


class FakeOrderRepoWithRefund(FakeOrderRepo):
    def mark_refunded(self, order_id, user_id):
        o = self.orders.get(order_id)
        if o is None or o.status != "paid" or o.user_id != user_id:
            return False
        o.status = "refunded"
        return True


class FakeGateway:
    name = "fake"

    def __init__(self):
        self.refunds = []
        self.request_ids = []
        self.fail = 0  # số lần tới sẽ lỗi; True = lỗi mãi

    def refund(self, payment_id, amount, reason, payment_raw="", request_id=None):
        self.refunds.append((payment_id, amount, reason))
        self.request_ids.append(request_id)
        if self.fail:
            if self.fail is not True:
                self.fail -= 1
            raise PaymentGatewayError("gateway down")
        return RefundResult(True, {"refund_id": "rf_1"})


@pytest.fixture
def uow():
    concerts = [SimpleNamespace(id=1, sale_open_time=NOW - timedelta(hours=1), start_time=START)]
    ticket_types = [SimpleNamespace(id=10, concert_id=1, remaining=3, price=Decimal("100"))]
    uow = FakeUnitOfWork(FakeOrderRepoWithRefund(), FakeTicketTypeRepo(ticket_types), FakeConcertRepo(concerts))
    uow.tickets = FakeTicketRepo()
    uow.transactions = FakeTransactionRepo()
    uow.payment_outbox = FakeOutboxRepo()
    return uow


@pytest.fixture
def gateway():
    return FakeGateway()


@pytest.fixture
def clock():
    return SimpleNamespace(now=NOW)


@pytest.fixture
def svc(uow, gateway, clock):
    return PaymentService(lambda: uow, gateway, lambda ticket_id: f"T{ticket_id}",
                          clock=lambda: clock.now, refund_cutoff_hours=24, outbox_max_attempts=3,
                          outbox_lease_seconds=60, outbox_retry_base_seconds=10)


def paid_order(uow, user_id=1, quantity=2):
    order = uow.orders.create(user_id=user_id, ticket_type_id=10, quantity=quantity,
                              unit_price=Decimal("100"), total_amount=Decimal("100") * quantity,
                              expires_at=NOW + timedelta(minutes=12))
    order.status, order.paid_at = "paid", NOW
    uow.ticket_types.items[10].remaining -= quantity
    uow.transactions.record(order_id=order.id, payment_id="pay_1", provider="fake", type="payment",
                            status="pending", amount=order.total_amount, raw_log="{}")
    uow.transactions.record(order_id=order.id, payment_id="pay_1", provider="fake", type="payment",
                            status="succeeded", amount=order.total_amount, raw_log="{}")
    return order


def test_refund_returns_stock_and_queues_refund_in_one_transaction(svc, uow, gateway):
    order = paid_order(uow)
    result = svc.refund_order(1, order.id)

    assert result.status == "refunded" and uow.orders.get_by_id(order.id).status == "refunded"
    assert uow.ticket_types.items[10].remaining == 3
    assert uow.tickets.released == [(order.id, "sold")]
    # Request không gọi cổng: lệnh hoàn nằm trong outbox, commit cùng thay đổi trạng thái đơn.
    assert gateway.refunds == [] and uow.commits == 1
    (message,) = uow.payment_outbox.of_kind("refund")
    assert (message.payment_id, message.amount, message.status) == ("pay_1", Decimal("200"), "pending")
    assert uow.transactions.events(order.id)[-1] == ("refund", "pending")

    assert svc.drain_outbox() == 1
    assert gateway.refunds == [("pay_1", Decimal("200"), "cancelled by customer")]
    assert gateway.request_ids == ["refund:fake:pay_1"]
    assert message.status == "sent" and message.attempts == 1
    assert uow.transactions.events(order.id) == [("payment", "pending"), ("payment", "succeeded"),
                                                 ("refund", "pending"), ("refund", "succeeded")]


def test_refund_window_boundary(svc, uow, gateway, clock):
    order = paid_order(uow)
    clock.now = START - timedelta(hours=23, minutes=59)
    with pytest.raises(RefundWindowClosed):
        svc.refund_order(1, order.id)
    assert uow.orders.get_by_id(order.id).status == "paid"
    assert uow.ticket_types.items[10].remaining == 1 and gateway.refunds == []

    clock.now = START - timedelta(hours=24)  # đúng mốc vẫn được
    assert svc.refund_order(1, order.id).status == "refunded"


def test_refund_rejects_non_paid_orders(svc, uow, gateway):
    order = paid_order(uow)
    order.status = "held"
    with pytest.raises(InvalidState, match="already held"):
        svc.refund_order(1, order.id)
    order.status = "refunded"
    with pytest.raises(InvalidState, match="already refunded"):
        svc.refund_order(1, order.id)
    assert gateway.refunds == [] and uow.tickets.released == []


def test_refund_checks_owner_and_existence(svc, uow):
    order = paid_order(uow, user_id=1)
    with pytest.raises(Forbidden):
        svc.refund_order(2, order.id)
    with pytest.raises(NotFound):
        svc.refund_order(1, 999)


def test_refund_lost_race_does_not_release(svc, uow, gateway):
    """Trạng thái đọc là paid nhưng UPDATE có điều kiện thất bại (request khác vừa thắng)."""
    order = paid_order(uow)
    uow.orders.mark_refunded = lambda order_id, user_id: False
    with pytest.raises(InvalidState, match="no longer paid"):
        svc.refund_order(1, order.id)
    assert uow.tickets.released == [] and uow.ticket_types.items[10].remaining == 1
    assert gateway.refunds == [] and uow.commits == 0 and uow.payment_outbox.rows == []


def test_refund_gateway_failure_retries_with_backoff_and_same_request_id(svc, uow, gateway, clock):
    order = paid_order(uow)
    gateway.fail = 2
    assert svc.refund_order(1, order.id).status == "refunded"
    assert uow.ticket_types.items[10].remaining == 3
    (message,) = uow.payment_outbox.of_kind("refund")

    assert svc.drain_outbox() == 1  # lần 1 lỗi, lần sau chưa tới hạn
    assert (message.status, message.attempts, message.last_error) == ("pending", 1, "gateway down")
    assert message.next_attempt_at == NOW + timedelta(seconds=10)
    assert uow.transactions.events(order.id)[-1] == ("refund", "pending")  # sổ chưa có kết quả

    clock.now = NOW + timedelta(seconds=10)
    assert svc.drain_outbox() == 1  # lần 2 lỗi, backoff gấp đôi
    assert message.next_attempt_at == clock.now + timedelta(seconds=20)

    clock.now += timedelta(seconds=20)
    assert svc.drain_outbox() == 1  # lần 3 thành công
    assert message.status == "sent" and message.attempts == 3
    assert gateway.request_ids == ["refund:fake:pay_1"] * 3  # cùng một lệnh hoàn ở phía cổng
    assert uow.transactions.events(order.id)[-1] == ("refund", "succeeded")


def test_refund_gives_up_after_max_attempts(svc, uow, gateway, clock):
    order = paid_order(uow)
    gateway.fail = True
    svc.refund_order(1, order.id)
    (message,) = uow.payment_outbox.of_kind("refund")
    for _ in range(3):
        svc.drain_outbox()
        clock.now += timedelta(hours=1)
    assert (message.status, message.attempts) == ("dead", 3)
    assert svc.drain_outbox() == 0 and len(gateway.refunds) == 3
    assert uow.transactions.events(order.id)[-2:] == [("refund", "pending"), ("refund", "failed")]


def test_crash_after_claim_before_send_is_recovered_after_lease(svc, uow, gateway, clock):
    """Relay nhận việc rồi chết trước khi gọi cổng: hết hạn thuê, relay khác gửi lại."""
    order = paid_order(uow)
    svc.refund_order(1, order.id)
    (message,) = uow.payment_outbox.of_kind("refund")
    svc._claim_outbox()  # nhận việc rồi "chết"

    assert svc.drain_outbox() == 0  # còn trong hạn thuê
    clock.now = NOW + timedelta(seconds=60)
    assert svc.drain_outbox() == 1
    assert message.status == "sent" and message.attempts == 2 and len(gateway.refunds) == 1


def test_stale_relay_cannot_overwrite_newer_attempt(svc, uow, gateway, clock):
    """Relay chậm quá hạn thuê ghi kết quả sau khi relay khác đã nhận lại: bị bỏ qua."""
    order = paid_order(uow)
    svc.refund_order(1, order.id)
    (message,) = uow.payment_outbox.of_kind("refund")
    stale = svc._claim_outbox()
    clock.now = NOW + timedelta(seconds=60)
    fresh = svc._claim_outbox()

    svc._finish_outbox(stale, False, {}, "late failure")
    assert message.last_error is None and message.attempts == 2
    svc._finish_outbox(fresh, True, {"refund_id": "rf_1"}, None)
    assert message.status == "sent"
    assert uow.transactions.events(order.id).count(("refund", "succeeded")) == 1
