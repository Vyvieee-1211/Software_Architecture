"""Luồng nền bật/tắt waiting room theo độ dài hàng đợi đặt vé (WaitingRoomService.check_surges).

Chạy ở mọi tiến trình API: trạng thái bật/tắt nằm trong DB nên các tiến trình ra cùng một kết
quả; mỗi tiến trình chỉ làm mới ảnh chụp của chính nó. DB tạm lỗi thì giữ ảnh chụp cũ, ghi log,
lượt sau thử lại.
"""
import logging
import threading
from collections.abc import Callable

logger = logging.getLogger(__name__)


class WaitingRoomMonitor:
    def __init__(self, check_surges: Callable[[], object], interval_seconds: float):
        self._check = check_surges
        self._interval = interval_seconds
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="waiting-room-monitor", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self._check()
            except Exception:
                logger.warning("waiting_room_monitor failed", exc_info=True)
