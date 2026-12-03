"""Nghe kênh PostgreSQL LISTEN/NOTIFY để đánh thức worker hàng đợi (Publish–Subscribe).

Trước: `submit` chỉ bật được `threading.Event` trong CÙNG tiến trình API. Worker ở tiến
trình khác (hoặc API khác sau load balancer) chỉ thấy việc khi hết chu kỳ hỏi định kỳ,
nên độ trễ giữ chỗ dao động tới `ORDER_WORKER_POLL_SECONDS`, và muốn trễ thấp thì phải
hỏi DB dày, tốn tải vô ích lúc hàng đợi rỗng.
Giờ: `OrderRequestRepository.create` gửi NOTIFY (chỉ tới nơi khi transaction commit);
mỗi tiến trình có worker giữ MỘT kết nối riêng LISTEN và bật tín hiệu khi có tin. Hỏi
định kỳ vẫn giữ làm lưới an toàn (mất kết nối LISTEN, tin gửi lúc đang kết nối lại).

Dùng kết nối psycopg riêng, không lấy từ pool của SQLAlchemy: kết nối LISTEN sống suốt
đời tiến trình và không được trả về pool.
"""
import logging
import threading
from collections.abc import Callable

import psycopg
from sqlalchemy.engine import make_url

from app.repositories.order_request_repo import QUEUE_CHANNEL

logger = logging.getLogger(__name__)


class QueueListener:
    def __init__(self, conninfo: str, on_notify: Callable[[], None], *,
                 channel: str = QUEUE_CHANNEL, timeout: float = 1.0, reconnect_seconds: float = 2.0):
        self._conninfo = conninfo
        self._on_notify = on_notify
        self._channel = channel
        self._timeout = timeout
        self._reconnect = reconnect_seconds
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="order-queue-listener", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=self._timeout + 5)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                with psycopg.connect(self._conninfo, autocommit=True) as conn:
                    conn.execute(f'LISTEN "{self._channel}"')
                    # Vừa (kết nối lại): có thể đã lỡ tin trong lúc mất kết nối → đánh thức một lần.
                    self._on_notify()
                    while not self._stop.is_set():
                        # Trả về sau mỗi `timeout` giây kể cả khi không có tin, để kiểm tra cờ dừng.
                        for _ in conn.notifies(timeout=self._timeout):
                            self._on_notify()
            except Exception:  # mất kết nối DB: ghi log, nghỉ rồi kết nối lại
                logger.warning("order_queue_listener disconnected", exc_info=True)
                self._stop.wait(self._reconnect)


def build_queue_listener(database_url: str, on_notify: Callable[[], None]) -> QueueListener | None:
    """Tạo listener khi DB là PostgreSQL; SQLite không có LISTEN/NOTIFY → None."""
    url = make_url(database_url)
    if url.get_backend_name() != "postgresql":
        return None
    conninfo = url.set(drivername="postgresql").render_as_string(hide_password=False)
    return QueueListener(conninfo, on_notify)
