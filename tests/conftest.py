"""Cấu hình chung cho test. Phải đặt biến môi trường TRƯỚC khi import `app`."""
import os

# Test chức năng chạy trên SQLite trong bộ nhớ; test đồng thời trên PostgreSQL thật
# nằm ở tests/test_postgres_concurrency.py và tự bỏ qua khi không có TEST_DATABASE_URL.
os.environ["DATABASE_URL"] = "sqlite://"
# Không chạy luồng quét nền trong test: test tự gọi expire_holds() khi cần.
os.environ["HOLD_SWEEP_INTERVAL_SECONDS"] = "0"
# Không chạy worker hàng đợi đặt vé: test tự gọi drain() để xử lý một cách tất định.
os.environ["ORDER_WORKERS"] = "0"
# Không chạy relay outbox thanh toán: test tự gọi drain_outbox() (xem tests/test_payment_outbox.py).
os.environ["PAYMENT_OUTBOX_WORKERS"] = "0"
# Không chạy worker inbox thanh toán: test tự gọi drain_inbox() (xem tests/test_payment_inbox.py).
os.environ["PAYMENT_INBOX_WORKERS"] = "0"
# Không chạy luồng bật/tắt waiting room theo tải: test tự gọi check_surges() khi cần.
os.environ["WAITING_ROOM_SURGE_CHECK_SECONDS"] = "0"
# Tắt rate limit: test đăng ký nhiều user từ cùng một "IP"; rate limit có test riêng
# (tests/test_waiting_room.py) tự gắn bộ giới hạn nhỏ.
for _name in ("AUTH", "ORDERS", "ORDER_STATUS", "WAITING_ROOM"):
    os.environ[f"RATE_LIMIT_{_name}_PER_MINUTE"] = "0"
# Tắt cache danh sách concert để test đọc thấy ngay dữ liệu vừa ghi; cache có test riêng
# (tests/test_catalog_cache.py) tự bật lại.
os.environ["CATALOG_CACHE_TTL_SECONDS"] = "0"
# Test dùng cổng giả lập, không phụ thuộc cổng thật bật trong .env của máy chạy test.
os.environ["PAYMENT_PROVIDER"] = "mock"

from app.repositories.models import TicketType  # noqa: E402
from app.repositories.ticket_repo import TicketRepository  # noqa: E402


def add_ticket_type(db, **fields) -> TicketType:
    """Tạo hạng vé kèm các dòng vé sinh sẵn, như hệ thống thật làm khi tạo hạng vé."""
    ticket_type = TicketType(remaining=fields["total_quantity"], **fields)
    db.add(ticket_type)
    db.flush()
    TicketRepository(db).generate(ticket_type.id, ticket_type.total_quantity)
    return ticket_type
