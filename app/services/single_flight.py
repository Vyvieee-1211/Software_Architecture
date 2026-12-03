"""Gộp request trùng (Request Coalescing / "single-flight") trong cùng một tiến trình.

Khi nhiều luồng gọi cùng một thao tác với cùng một khoá trong lúc thao tác đầu tiên chưa
xong (khách bấm hai lần, client retry khi request cũ còn chạy, tải thử bắn trùng), chỉ
luồng ĐẦU TIÊN thực sự chạy; các luồng sau chờ và nhận chung kết quả (hoặc chung lỗi).

Vì sao cần dù đã có Idempotency-Key và UPDATE có điều kiện: các cơ chế đó bảo đảm ĐÚNG
(không tạo hai đơn, không hoàn kho hai lần) nhưng mỗi request trùng vẫn lấy một kết nối,
mở transaction và xếp hàng chờ cùng một khoá dòng (`users FOR UPDATE`, dòng đơn) chỉ để
rồi nhận "đã có" hoặc InvalidState. Lúc cao điểm số request trùng này chiếm pool và kéo
dài hàng chờ khoá của request thật. Gộp ở tầng service cắt chúng TRƯỚC khi chạm DB.

Chỉ có tác dụng trong một tiến trình; giữa các tiến trình thì các bảo đảm ở DB vẫn là
lớp chặn cuối cùng, nên đây là tối ưu tải, không phải cơ chế đúng đắn.
"""
import threading
from collections.abc import Callable, Hashable
from typing import TypeVar

T = TypeVar("T")


class _Call:
    __slots__ = ("done", "value", "error")

    def __init__(self):
        self.done = threading.Event()
        self.value = None
        self.error: BaseException | None = None


class SingleFlight:
    def __init__(self):
        self._lock = threading.Lock()
        self._calls: dict[Hashable, _Call] = {}

    def do(self, key: Hashable, fn: Callable[[], T]) -> tuple[T, bool]:
        """Chạy `fn` hoặc chờ lần chạy đang diễn ra với cùng `key`.

        Trả về (kết quả, shared). shared=True: kết quả lấy từ lần chạy của luồng khác.
        """
        with self._lock:
            call = self._calls.get(key)
            leader = call is None
            if leader:
                call = self._calls[key] = _Call()
        if not leader:
            call.done.wait()
            if call.error is not None:
                raise call.error
            return call.value, True
        try:
            call.value = fn()
            return call.value, False
        except BaseException as exc:
            call.error = exc
            raise
        finally:
            # Gỡ khoá TRƯỚC khi báo xong: request đến sau thời điểm này chạy lần mới,
            # không nhận nhầm kết quả cũ.
            with self._lock:
                del self._calls[key]
            call.done.set()

    def in_flight(self) -> int:
        with self._lock:
            return len(self._calls)
