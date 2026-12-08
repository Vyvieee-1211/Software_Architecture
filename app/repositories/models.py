from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    orders: Mapped[list["Order"]] = relationship(back_populates="user")


class Concert(Base):
    __tablename__ = "concerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    artist: Mapped[str | None] = mapped_column(String(255))
    venue: Mapped[str | None] = mapped_column(String(255))
    start_time: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    sale_open_time: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    ticket_types: Mapped[list["TicketType"]] = relationship(back_populates="concert")


class TicketType(Base):
    """Hạng vé và bộ đếm tồn kho. `remaining` = số vé chưa bị giữ và chưa bán."""

    __tablename__ = "ticket_types"
    __table_args__ = (
        CheckConstraint("remaining >= 0", name="ck_remaining_non_negative"),
        # Chốt chặn cuối: hoàn kho thừa (hoàn hai lần) bị DB từ chối.
        CheckConstraint("remaining <= total_quantity", name="ck_remaining_within_total"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    concert_id: Mapped[int] = mapped_column(ForeignKey("concerts.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(50), nullable=False)
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    total_quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    remaining: Mapped[int] = mapped_column(Integer, nullable=False)

    concert: Mapped["Concert"] = relationship(back_populates="ticket_types")


class Order(Base):
    """Đơn giữ chỗ: gom các vé khách đang chọn, tổng tiền và hạn giữ chỗ.

    Trạng thái: held → paid | expired | cancelled | failed; paid → refunded.
    """

    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_quantity_positive"),
        # Chốt chặn cuối cùng chống tạo đơn trùng khi client retry: mỗi user chỉ có
        # tối đa một đơn cho mỗi Idempotency-Key. NULL (không gửi key) không bị ràng buộc.
        Index("uq_orders_user_idempotency_key", "user_id", "idempotency_key", unique=True),
        Index("ix_orders_status_expires_at", "status", "expires_at"),  # quét đơn quá hạn
        Index("ix_orders_user_status", "user_id", "status"),           # đếm vé đang giữ
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    ticket_type_id: Mapped[int] = mapped_column(ForeignKey("ticket_types.id"), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    # Giá chốt tại thời điểm giữ chỗ; đổi giá hạng vé về sau không ảnh hưởng đơn đã tạo.
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime)
    idempotency_key: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    user: Mapped["User"] = relationship(back_populates="orders")
    ticket_type: Mapped["TicketType"] = relationship()


class OrderRequest(Base):
    """Yêu cầu đặt vé đang xếp hàng — vừa là hàng đợi, vừa là tài nguyên trạng thái mà
    client hỏi lại (`GET /orders/requests/{id}`).

    Trạng thái: pending → succeeded (có order_id) | failed (có error).
    Worker lấy việc bằng `SELECT ... FOR UPDATE SKIP LOCKED` và đánh dấu xong trong CÙNG
    transaction tạo đơn, nên mỗi yêu cầu sinh tối đa một đơn.
    """

    __tablename__ = "order_requests"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_order_requests_quantity_positive"),
        # Gửi lại cùng Idempotency-Key trả về đúng yêu cầu cũ; NULL không bị ràng buộc.
        Index("uq_order_requests_user_key", "user_id", "idempotency_key", unique=True),
        Index("ix_order_requests_status_id", "status", "id"),  # worker lấy việc theo FIFO
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    # Không đặt khóa ngoại: admin xóa hạng vé khi còn yêu cầu chờ thì worker báo NotFound.
    ticket_type_id: Mapped[int] = mapped_column(Integer, nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"))
    error: Mapped[str | None] = mapped_column(String(50))
    detail: Mapped[str | None] = mapped_column(String(255))
    # Số lần worker lỗi bất ngờ khi xử lý (không tính lỗi nghiệp vụ hay lỗi DB tạm thời).
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)


class Ticket(Base):
    """Từng vé cụ thể, sinh sẵn khi tạo hạng vé.

    Trạng thái: available (order_id rỗng) → held → sold; quay về available khi hoàn kho.
    `version` là khóa lạc quan: mọi UPDATE qua ORM kèm `WHERE version = :cũ`.
    """

    __tablename__ = "tickets"
    __table_args__ = (
        UniqueConstraint("ticket_type_id", "seat_no", name="uq_tickets_type_seat"),
        Index("ix_tickets_type_status", "ticket_type_id", "status", "id"),
        Index("ix_tickets_order", "order_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ticket_type_id: Mapped[int] = mapped_column(ForeignKey("ticket_types.id"), nullable=False)
    seat_no: Mapped[str] = mapped_column(String(20), nullable=False)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"))
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="available")
    # Mã QR có chữ ký, chỉ sinh khi vé được xuất (đơn đã thanh toán).
    qr_code: Mapped[str | None] = mapped_column(String(128), unique=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    __mapper_args__ = {"version_id_col": version}


class Transaction(Base):
    """Log dòng tiền, chỉ ghi thêm. Mỗi sự kiện của cổng thanh toán là một dòng.

    type: payment | refund; status: pending | succeeded | failed.
    Ràng buộc duy nhất giúp webhook gửi lặp không được ghi (và xử lý) hai lần.
    """

    __tablename__ = "transactions"
    __table_args__ = (
        UniqueConstraint("provider", "payment_id", "type", "status", name="uq_transactions_event"),
        Index("ix_transactions_order", "order_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), nullable=False)
    payment_id: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(30), nullable=False)
    type: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    raw_log: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class PaymentInbox(Base):
    """Inbox: sự kiện cổng thanh toán đã kiểm chữ ký, ghi nguyên văn rồi trả lời cổng ngay;
    worker xử lý (chốt đơn, xuất vé, hoặc ghi lệnh hoàn) sau đó
    (xem docs/adr-001-payment-inbox-outbox.md).

    event_key: payment:succeeded | payment:failed. Cùng một sự kiện gửi lặp (IPN gửi lại,
    IPN + trang quay về) chỉ ghi được một dòng nhờ khóa duy nhất.
    status: pending → done (result = paid | failed | refund_pending | duplicate)
            | failed (lỗi quá số lần, cần xử lý tay).
    `received_at` → `processed_at` là độ trễ webhook → vé.
    """

    __tablename__ = "payment_inbox"
    __table_args__ = (
        UniqueConstraint("provider", "payment_id", "event_key", name="uq_payment_inbox_event"),
        Index("ix_payment_inbox_due", "status", "next_attempt_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(30), nullable=False)
    payment_id: Mapped[str] = mapped_column(String(64), nullable=False)
    event_key: Mapped[str] = mapped_column(String(40), nullable=False)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    raw: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    result: Mapped[str | None] = mapped_column(String(20))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime)


class PaymentOutbox(Base):
    """Transactional Outbox: việc phải làm với hệ thống ngoài, ghi CÙNG transaction với thay
    đổi trạng thái đơn rồi được relay gửi đi sau (xem docs/adr-001-payment-inbox-outbox.md).

    kind: refund (gọi cổng hoàn tiền) | tickets_issued (vé đã xuất; hiện chỉ ghi log).
    status: pending → sent | dead (thử quá số lần, cần xử lý tay).
    Relay "thuê" một dòng bằng cách đẩy `next_attempt_at` lên `now + lease` và tăng
    `attempts`; tiến trình chết giữa chừng thì hết hạn thuê, relay khác lấy lại.
    `attempts` còn là mã rào (fencing token): relay chỉ ghi được kết quả nếu dòng vẫn đúng
    lần thử nó đã nhận.
    """

    __tablename__ = "payment_outbox"
    __table_args__ = (
        # Mỗi giao dịch thu tiền có tối đa một lệnh hoàn và một sự kiện xuất vé. Mã yêu cầu
        # hoàn gửi cổng suy ra từ khóa này, nên gửi lại không thành hoàn hai lần.
        UniqueConstraint("kind", "provider", "payment_id", name="uq_payment_outbox_message"),
        Index("ix_payment_outbox_due", "status", "next_attempt_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), nullable=False)
    provider: Mapped[str] = mapped_column(String(30), nullable=False)
    payment_id: Mapped[str] = mapped_column(String(64), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    payload: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)


class WaitingRoomEntry(Base):
    """Một người đang xếp hàng chờ vào luồng mua vé của một concert (Virtual Waiting Room).

    Thứ tự hàng chờ là thứ tự `id` (ai vào trước có id nhỏ hơn: FIFO). Người thứ k (đếm từ 0)
    được vào khi số suất đã mở ≥ k + 1; suất mở dần theo thời gian kể từ giờ mở bán, nên
    không cần tiến trình nền nào "gọi tên". `admitted_at` ghi lúc người đó lần đầu thấy mình
    được vào; thẻ vào cửa hết hạn sau WAITING_ROOM_PASS_MINUTES tính từ mốc này.
    """

    __tablename__ = "waiting_room_entries"
    __table_args__ = (
        UniqueConstraint("concert_id", "user_id", name="uq_waiting_room_concert_user"),
        Index("ix_waiting_room_concert_id", "concert_id", "id"),  # đếm số người đứng trước
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # Không đặt khóa ngoại: admin xóa concert thì hàng chờ cũ chỉ còn là dữ liệu mồ côi vô hại.
    concert_id: Mapped[int] = mapped_column(Integer, nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), nullable=False)
    joined_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    admitted_at: Mapped[datetime | None] = mapped_column(DateTime)


class WaitingRoomSurge(Base):
    """Waiting room đang TỰ BẬT cho một concert vì hàng đợi đặt vé quá dài.

    Mỗi concert tối đa một dòng: có dòng là đang bật, xóa dòng là tắt. `started_at` là mốc tính
    suất vào (thay cho giờ mở bán), chung cho mọi tiến trình API. Xem
    WaitingRoomService.check_surges.
    """

    __tablename__ = "waiting_room_surges"

    concert_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
