"""Các luồng worker xử lý hàng đợi yêu cầu đặt vé (Competing Consumers).

Hai cách chạy:
- Trong tiến trình API: ORDER_WORKERS luồng (mặc định 2), tiện khi chạy thử/dev.
- Tiến trình RIÊNG: `python -m app.order_worker [--threads N] [--with-sweeper]`, còn API
  đặt ORDER_WORKERS=0. Worker khi đó không tranh GIL, pool kết nối và CPU với request
  HTTP, và scale độc lập: thêm tiến trình worker khi hàng đợi dài, thêm API khi nhiều
  người truy cập (docker-compose có sẵn service `worker`).

Nhiều tiến trình cùng chạy vẫn an toàn vì worker chia việc bằng SKIP LOCKED và mỗi yêu
cầu chỉ sinh tối đa một đơn. Tổng số luồng worker là "van" san tải: lúc mở bán, số
transaction cùng tranh dòng tồn kho không vượt quá con số đó, bất kể có bao nhiêu request.
"""
import argparse
import logging
import signal
import threading
from collections.abc import Callable

logger = logging.getLogger(__name__)

# Tín hiệu "có việc mới". Được bật bởi `submit` (cùng tiến trình) và bởi QueueListener khi
# PostgreSQL NOTIFY tới (mọi tiến trình), để worker dậy ngay thay vì chờ hết chu kỳ hỏi.
wakeup = threading.Event()


class OrderRequestWorker:
    def __init__(self, process_next: Callable[[], bool], threads: int, poll_seconds: float,
                 signal: threading.Event = wakeup, name: str = "order-worker"):
        self._process_next = process_next
        self._poll = poll_seconds
        self._signal = signal
        self._name = name
        self._stop = threading.Event()
        self._threads = [threading.Thread(target=self._run, name=f"{name}-{i}", daemon=True)
                         for i in range(threads)]

    def start(self) -> None:
        for thread in self._threads:
            thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._signal.set()  # đánh thức các luồng đang chờ để chúng thấy cờ dừng
        for thread in self._threads:
            thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.is_set():
            # Xóa tín hiệu TRƯỚC khi lấy việc: yêu cầu đến trong lúc đang xử lý sẽ bật lại
            # tín hiệu, nên lần chờ sau trả về ngay, không bỏ sót.
            self._signal.clear()
            try:
                while not self._stop.is_set() and self._process_next():
                    pass
            except Exception:  # DB tạm lỗi: ghi log, nghỉ một chu kỳ rồi thử lại
                logger.warning("%s failed", self._name, exc_info=True)
                self._stop.wait(self._poll)
                continue
            self._signal.wait(self._poll)


def main(argv: list[str] | None = None) -> None:
    """Chạy worker hàng đợi thành tiến trình riêng, dừng gọn khi nhận Ctrl+C / SIGTERM."""
    # Import muộn: deps import `wakeup` từ module này.
    from app import config
    from app.api.deps import get_order_request_service, get_order_service
    from app.repositories.database import init_db
    from app.repositories.queue_listener import build_queue_listener
    from app.sweeper import HoldSweeper

    parser = argparse.ArgumentParser(prog="python -m app.order_worker",
                                     description="Worker xử lý hàng đợi yêu cầu đặt vé.")
    parser.add_argument("--threads", type=int, default=config.ORDER_WORKERS or 2,
                        help="số luồng worker trong tiến trình này")
    parser.add_argument("--with-sweeper", action="store_true",
                        help="chạy luôn luồng quét đơn giữ chỗ quá hạn (khi API tắt nó)")
    args = parser.parse_args(argv)
    if args.threads < 1:
        parser.error("--threads phải >= 1")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    init_db()
    background = [OrderRequestWorker(lambda: get_order_request_service().process_next(),
                                     args.threads, config.ORDER_WORKER_POLL_SECONDS)]
    listener = build_queue_listener(config.DATABASE_URL, wakeup.set)
    if listener is not None:
        background.append(listener)
    if args.with_sweeper and config.HOLD_SWEEP_INTERVAL_SECONDS > 0:
        background.append(HoldSweeper(lambda: get_order_service().expire_holds(),
                                      config.HOLD_SWEEP_INTERVAL_SECONDS))

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    for task in background:
        task.start()
    logger.info("order_worker started threads=%s batch=%s listen_notify=%s",
                args.threads, config.ORDER_WORKER_BATCH_SIZE, listener is not None)
    while not stop.wait(1):
        pass
    for task in background:
        task.stop()
    logger.info("order_worker stopped")


if __name__ == "__main__":
    # `python -m` nạp file này dưới tên `__main__`; gọi qua `app.order_worker` để worker,
    # listener và deps dùng chung MỘT đối tượng `wakeup`, không phải hai bản khác nhau.
    from app.order_worker import main as _main
    _main()
