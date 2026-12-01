"""Các luồng worker xử lý `payment_inbox`: chốt đơn từ sự kiện cổng thanh toán đã nhận (Inbox).

Dùng lại vòng lặp của OrderRequestWorker: chạy PAYMENT_INBOX_WORKERS luồng mỗi tiến trình,
được đánh thức ngay khi router ghi sự kiện mới, và hỏi định kỳ để thấy sự kiện do tiến trình
khác nhận hoặc sự kiện đến hạn thử lại. Nhiều worker ở nhiều tiến trình chạy cùng lúc vẫn an
toàn: mỗi sự kiện bị khóa bởi đúng một worker (SKIP LOCKED) tới khi transaction chốt đơn xong.
"""
import threading
from collections.abc import Callable

from app.order_worker import OrderRequestWorker

wakeup = threading.Event()


def build_inbox_worker(process_next: Callable[[], bool], threads: int,
                       poll_seconds: float) -> OrderRequestWorker:
    return OrderRequestWorker(process_next, threads, poll_seconds, signal=wakeup, name="payment-inbox")
