"""Các luồng relay gửi việc trong `payment_outbox` ra cổng thanh toán (Transactional Outbox).

Dùng lại vòng lặp của OrderRequestWorker: chạy PAYMENT_OUTBOX_WORKERS luồng mỗi tiến trình,
được đánh thức ngay khi service commit việc mới, và hỏi định kỳ để thấy việc của tiến trình
khác hoặc việc đến hạn gửi lại. Nhiều relay ở nhiều tiến trình chạy cùng lúc vẫn an toàn:
mỗi dòng chỉ được một relay thuê tại một thời điểm (SKIP LOCKED + hạn thuê).
"""
import threading
from collections.abc import Callable

from app.order_worker import OrderRequestWorker

wakeup = threading.Event()


def build_outbox_relay(relay_next: Callable[[], bool], threads: int,
                       poll_seconds: float) -> OrderRequestWorker:
    return OrderRequestWorker(relay_next, threads, poll_seconds, signal=wakeup, name="outbox-relay")
