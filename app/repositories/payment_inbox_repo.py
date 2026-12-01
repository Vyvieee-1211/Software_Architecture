"""Hộp thư sự kiện của cổng thanh toán (Inbox), lưu trong `payment_inbox`.

Router chỉ kiểm chữ ký rồi `add` (một INSERT); worker `claim_next` và xử lý trong CÙNG
transaction với việc chốt đơn, nên "đã xử lý" và "đơn đã đổi" cùng commit hoặc cùng rollback.
"""
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, insert, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.repositories.models import PaymentInbox

_UPSERT_INSERTS = {"sqlite": sqlite.insert, "postgresql": postgresql.insert}
_EVENT_KEY = ["provider", "payment_id", "event_key"]
_ERROR_MAX = 1000


class PaymentInboxRepository:
    def __init__(self, db: Session):
        self.db = db

    def add(self, *, provider: str, payment_id: str, event_key: str, order_id: int,
            amount: Decimal, raw: str, now: datetime) -> int | None:
        """Ghi một sự kiện. Trả id dòng mới, hoặc None nếu sự kiện này đã có (gửi lặp).

        Dùng RETURNING thay vì rowcount: psycopg báo rowcount -1 cho INSERT có RETURNING.
        """
        values = dict(provider=provider, payment_id=payment_id, event_key=event_key,
                      order_id=order_id, amount=amount, raw=raw, status="pending", attempts=0,
                      received_at=now, next_attempt_at=now)
        make_insert = _UPSERT_INSERTS.get(self.db.get_bind().dialect.name)
        if make_insert is not None:
            return self.db.scalar(
                make_insert(PaymentInbox)
                .values(**values)
                .on_conflict_do_nothing(index_elements=_EVENT_KEY)
                .returning(PaymentInbox.id)
            )
        try:
            with self.db.begin_nested():
                return self.db.scalar(insert(PaymentInbox).values(**values).returning(PaymentInbox.id))
        except IntegrityError:
            return None

    def claim_next(self, now: datetime) -> PaymentInbox | None:
        """Lấy sự kiện đến hạn cũ nhất và khóa nó tới hết transaction (Competing Consumers).

        SKIP LOCKED: các worker song song lấy các sự kiện khác nhau. Worker chết giữa chừng
        → rollback → khóa nhả, dòng vẫn `pending`, worker khác lấy lại. (SQLite bỏ qua
        FOR UPDATE; `mark_done` có điều kiện và khóa duy nhất trên `transactions` vẫn giữ
        mỗi sự kiện chỉ tác động một lần.)
        """
        return self.db.scalar(
            select(PaymentInbox)
            .where(PaymentInbox.status == "pending", PaymentInbox.next_attempt_at <= now)
            .order_by(PaymentInbox.next_attempt_at, PaymentInbox.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )

    def _finish(self, event_id: int, attempts: int, values: dict) -> bool:
        """Chỉ ghi nếu dòng vẫn `pending` và chưa ai ghi lần thử này (mã rào `attempts`)."""
        result = self.db.execute(
            update(PaymentInbox)
            .where(PaymentInbox.id == event_id, PaymentInbox.status == "pending",
                   PaymentInbox.attempts == attempts)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    def mark_done(self, event_id: int, attempts: int, result: str, now: datetime) -> bool:
        return self._finish(event_id, attempts, {"status": "done", "result": result,
                                                 "processed_at": now})

    def mark_retry(self, event_id: int, attempts: int, error: str, next_attempt_at: datetime) -> bool:
        return self._finish(event_id, attempts, {"attempts": attempts + 1, "last_error": error[:_ERROR_MAX],
                                                 "next_attempt_at": next_attempt_at})

    def mark_failed(self, event_id: int, attempts: int, error: str, now: datetime) -> bool:
        return self._finish(event_id, attempts, {"attempts": attempts + 1, "status": "failed",
                                                 "last_error": error[:_ERROR_MAX], "processed_at": now})

    def count_pending(self) -> int:
        """Số sự kiện chưa xử lý xong (độ dài hàng đợi, cho metric vận hành)."""
        return self.db.scalar(
            select(func.count()).select_from(PaymentInbox).where(PaymentInbox.status == "pending"))

    def get(self, event_id: int) -> PaymentInbox | None:
        return self.db.get(PaymentInbox, event_id)

    def list_by_order(self, order_id: int) -> list[PaymentInbox]:
        return list(self.db.scalars(
            select(PaymentInbox).where(PaymentInbox.order_id == order_id).order_by(PaymentInbox.id)))
