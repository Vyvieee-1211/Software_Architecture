"""Hàng đợi việc gửi ra ngoài của thanh toán (Transactional Outbox), lưu trong `payment_outbox`.

Ghi vào outbox nằm trong transaction nghiệp vụ của service, nên "đơn đã đổi trạng thái"
và "có việc phải gửi" luôn cùng được commit hoặc cùng bị rollback.
"""
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.repositories.models import PaymentOutbox

_ERROR_MAX = 1000


class PaymentOutboxRepository:
    def __init__(self, db: Session):
        self.db = db

    def add(self, *, kind: str, order_id: int, provider: str, payment_id: str,
            amount: Decimal, payload: str, now: datetime) -> PaymentOutbox:
        message = PaymentOutbox(kind=kind, order_id=order_id, provider=provider,
                                payment_id=payment_id, amount=amount, payload=payload,
                                status="pending", attempts=0, created_at=now, next_attempt_at=now)
        self.db.add(message)
        self.db.flush()
        return message

    def claim_next(self, now: datetime, lease_until: datetime) -> PaymentOutbox | None:
        """Nhận việc đến hạn cũ nhất: tăng `attempts` và cho thuê tới `lease_until`.

        SKIP LOCKED: các relay song song lấy các dòng khác nhau. Sau khi commit, dòng có
        `next_attempt_at` ở tương lai nên relay khác bỏ qua cho đến khi hết hạn thuê.
        (SQLite bỏ qua FOR UPDATE; UPDATE có điều kiện trên `attempts` vẫn chỉ cho một bên thắng.)
        """
        message = self.db.scalar(
            select(PaymentOutbox)
            .where(PaymentOutbox.status == "pending", PaymentOutbox.next_attempt_at <= now)
            .order_by(PaymentOutbox.next_attempt_at, PaymentOutbox.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if message is None:
            return None
        claimed = self.db.execute(
            update(PaymentOutbox)
            .where(PaymentOutbox.id == message.id, PaymentOutbox.status == "pending",
                   PaymentOutbox.attempts == message.attempts)
            .values(attempts=PaymentOutbox.attempts + 1, next_attempt_at=lease_until)
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount != 1:
            return None
        self.db.refresh(message)
        return message

    def _finish(self, message_id: int, attempt: int, values: dict) -> bool:
        """Ghi kết quả của lần thử `attempt`; bỏ qua nếu dòng đã bị relay khác nhận lại."""
        result = self.db.execute(
            update(PaymentOutbox)
            .where(PaymentOutbox.id == message_id, PaymentOutbox.status == "pending",
                   PaymentOutbox.attempts == attempt)
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    def mark_sent(self, message_id: int, attempt: int, now: datetime) -> bool:
        return self._finish(message_id, attempt, {"status": "sent", "sent_at": now})

    def mark_retry(self, message_id: int, attempt: int, error: str, next_attempt_at: datetime) -> bool:
        return self._finish(message_id, attempt, {"last_error": error[:_ERROR_MAX],
                                                  "next_attempt_at": next_attempt_at})

    def mark_dead(self, message_id: int, attempt: int, error: str) -> bool:
        return self._finish(message_id, attempt, {"status": "dead", "last_error": error[:_ERROR_MAX]})

    def count_pending(self) -> int:
        """Số việc chưa gửi xong (độ dài hàng đợi, cho metric vận hành)."""
        return self.db.scalar(
            select(func.count()).select_from(PaymentOutbox).where(PaymentOutbox.status == "pending"))

    def list_by_order(self, order_id: int) -> list[PaymentOutbox]:
        return list(self.db.scalars(
            select(PaymentOutbox).where(PaymentOutbox.order_id == order_id).order_by(PaymentOutbox.id)))
