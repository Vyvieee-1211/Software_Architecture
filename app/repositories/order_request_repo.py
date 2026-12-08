"""Hàng đợi yêu cầu đặt vé, lưu trong bảng `order_requests` (Queue-Based Load Leveling).

Dùng chính PostgreSQL làm hàng đợi bền vững: không thêm hạ tầng, và việc "lấy việc" với
"tạo đơn" nằm chung một transaction nên không có trạng thái lửng (đã tạo đơn nhưng hàng
đợi chưa biết, hoặc ngược lại).
"""
from datetime import datetime

from sqlalchemy import case, func, insert, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.repositories.models import OrderRequest, TicketType

# Kênh LISTEN/NOTIFY báo có yêu cầu mới (xem queue_listener.py).
QUEUE_CHANNEL = "order_requests"
_UPSERT_INSERTS = {"sqlite": sqlite.insert, "postgresql": postgresql.insert}
_DETAIL_MAX = 255


class OrderRequestRepository:
    def __init__(self, db: Session):
        self.db = db

    def count_pending(self) -> int:
        return self.db.scalar(
            select(func.count()).select_from(OrderRequest).where(OrderRequest.status == "pending")
        )

    def create(self, *, user_id: int, ticket_type_id: int, quantity: int,
               idempotency_key: str | None) -> OrderRequest | None:
        """Xếp một yêu cầu vào hàng đợi. Trả None nếu (user, key) đã có yêu cầu.

        Unique index quyết định trùng khóa, nên vẫn đúng khi các lần gửi lại cùng khóa
        đến đồng thời. Dùng RETURNING thay vì rowcount (psycopg báo -1 cho RETURNING).
        """
        values = dict(user_id=user_id, ticket_type_id=ticket_type_id, quantity=quantity,
                      idempotency_key=idempotency_key, status="pending", attempts=0)
        make_insert = _UPSERT_INSERTS.get(self.db.get_bind().dialect.name)
        if make_insert is not None:
            request_id = self.db.scalar(
                make_insert(OrderRequest)
                .values(**values)
                .on_conflict_do_nothing(index_elements=["user_id", "idempotency_key"])
                .returning(OrderRequest.id)
            )
        else:  # DB khác: dựa vào unique index + savepoint.
            try:
                with self.db.begin_nested():
                    request_id = self.db.scalar(insert(OrderRequest).values(**values)
                                                .returning(OrderRequest.id))
            except IntegrityError:
                request_id = None
        if request_id is None:
            return None
        self._notify()
        return self.db.get(OrderRequest, request_id)

    def _notify(self) -> None:
        """Publish–Subscribe qua PostgreSQL: báo worker ở MỌI tiến trình có việc mới.

        NOTIFY trong transaction chỉ được gửi khi transaction COMMIT (rollback thì không
        gửi), nên worker không bao giờ bị đánh thức vì một yêu cầu chưa tồn tại.
        SQLite không có cơ chế này: worker dựa vào tín hiệu trong tiến trình và hỏi định kỳ.
        """
        if self.db.get_bind().dialect.name == "postgresql":
            self.db.execute(select(func.pg_notify(QUEUE_CHANNEL, "")))

    def get_by_id(self, request_id: int) -> OrderRequest | None:
        return self.db.get(OrderRequest, request_id)

    def get_by_key(self, user_id: int, idempotency_key: str) -> OrderRequest | None:
        return self.db.scalar(select(OrderRequest).where(
            OrderRequest.user_id == user_id, OrderRequest.idempotency_key == idempotency_key))

    def claim_batch(self, limit: int) -> list[OrderRequest]:
        """Lấy yêu cầu chờ lâu nhất cùng tối đa `limit - 1` yêu cầu chờ khác CÙNG hạng vé,
        khoá tất cả đến hết transaction (SKIP LOCKED).

        Gom theo hạng vé vì các yêu cầu cùng hạng vé tranh cùng một dòng `ticket_types`:
        xử lý chúng tuần tự trong một transaction thì dòng đó chỉ đổi chủ một lần cho cả
        lô; các worker khác (SKIP LOCKED) lấy lô của hạng vé khác và chạy song song thay
        vì xếp hàng chờ cùng một khoá. Trong mỗi hạng vé vẫn giữ thứ tự đến trước.
        """
        first = self.claim_next()
        if first is None:
            return []
        if limit <= 1:
            return [first]
        rest = self.db.scalars(
            select(OrderRequest)
            .where(OrderRequest.status == "pending",
                   OrderRequest.ticket_type_id == first.ticket_type_id,
                   OrderRequest.id != first.id)
            .order_by(OrderRequest.id)
            .limit(limit - 1)
            .with_for_update(skip_locked=True)
        ).all()
        return [first, *rest]

    def claim_next(self) -> OrderRequest | None:
        """Lấy yêu cầu chờ lâu nhất và khóa nó đến hết transaction (Competing Consumers).

        SKIP LOCKED: các worker song song lấy các yêu cầu khác nhau thay vì chờ nhau.
        Worker chết giữa chừng → transaction rollback → khóa nhả, yêu cầu vẫn `pending`
        và worker khác sẽ lấy lại. (SQLite bỏ qua FOR UPDATE; khóa idempotency của đơn
        và `complete()` có điều kiện vẫn bảo đảm mỗi yêu cầu chỉ sinh một đơn.)
        """
        return self.db.scalar(
            select(OrderRequest)
            .where(OrderRequest.status == "pending")
            .order_by(OrderRequest.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )

    def pending_by_concert(self) -> dict[int, int]:
        """concert_id → số yêu cầu đang chờ (độ dài hàng đợi theo concert; quét index status, id)."""
        return dict(self.db.execute(
            select(TicketType.concert_id, func.count())
            .select_from(OrderRequest)
            .join(TicketType, TicketType.id == OrderRequest.ticket_type_id)
            .where(OrderRequest.status == "pending")
            .group_by(TicketType.concert_id)
        ).tuples().all())

    def _finish(self, request_id: int, values: dict) -> bool:
        result = self.db.execute(
            update(OrderRequest)
            .where(OrderRequest.id == request_id, OrderRequest.status == "pending")
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    def complete(self, request_id: int, order_id: int, now: datetime) -> bool:
        return self._finish(request_id, {"status": "succeeded", "order_id": order_id,
                                         "completed_at": now})

    def fail(self, request_id: int, error: str, detail: str, now: datetime) -> bool:
        return self._finish(request_id, {"status": "failed", "error": error,
                                         "detail": detail[:_DETAIL_MAX], "completed_at": now})

    def fail_unfillable(self, ticket_type_id: int, error: str, detail: str, now: datetime) -> list[int]:
        """Đánh dấu thất bại, trong MỘT câu UPDATE, mọi yêu cầu đang chờ của hạng vé đòi nhiều
        hơn số vé còn lại. Trả về id các yêu cầu đã đánh dấu.

        `remaining` được đọc ngay trong câu lệnh; yêu cầu nhỏ hơn số còn lại vẫn có thể được
        phục vụ nên giữ nguyên cho worker. SKIP LOCKED: bỏ qua yêu cầu worker khác đang xử lý
        thay vì chờ khóa của nó (SQLite bỏ qua FOR UPDATE).
        """
        remaining = select(TicketType.remaining).where(TicketType.id == ticket_type_id).scalar_subquery()
        unfillable = (
            select(OrderRequest.id)
            .where(OrderRequest.status == "pending", OrderRequest.ticket_type_id == ticket_type_id,
                   OrderRequest.quantity > remaining)
            .with_for_update(skip_locked=True)
        )
        # RETURNING thay vì rowcount: lô đang xử lý cần biết yêu cầu nào của mình vừa bị đánh dấu.
        return list(self.db.scalars(
            update(OrderRequest)
            .where(OrderRequest.id.in_(unfillable))
            .values(status="failed", error=error, detail=detail[:_DETAIL_MAX], completed_at=now)
            .returning(OrderRequest.id)
            .execution_options(synchronize_session=False)
        ))

    def record_crash(self, request_id: int, detail: str, max_attempts: int, now: datetime) -> bool:
        """Ghi một lần worker lỗi bất ngờ; đủ `max_attempts` lần thì loại yêu cầu (failed)
        để nó không chặn mãi đầu hàng đợi."""
        exhausted = OrderRequest.attempts + 1 >= max_attempts
        return self._finish(request_id, {
            "attempts": OrderRequest.attempts + 1,
            "status": case((exhausted, "failed"), else_=OrderRequest.status),
            "error": case((exhausted, "ProcessingFailed"), else_=OrderRequest.error),
            "detail": detail[:_DETAIL_MAX],
            "completed_at": case((exhausted, now), else_=OrderRequest.completed_at),
        })
