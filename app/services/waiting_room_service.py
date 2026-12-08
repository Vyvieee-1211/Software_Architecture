"""Virtual Waiting Room cho đợt mở bán: điều tiết SỐ NGƯỜI được vào luồng mua vé.

Trong WAITING_ROOM_MINUTES phút đầu sau giờ mở bán của mỗi concert, muốn đặt mua thì phải
có thẻ vào cửa (pass). Người dùng vào hàng chờ (được phép từ WAITING_ROOM_LEAD_MINUTES phút
trước giờ mở bán), hỏi vị trí định kỳ, và nhận pass khi tới lượt.

Thứ tự: hoàn toàn theo thứ tự vào hàng (FIFO, theo `id` tăng dần).
Tốc độ cho vào: lúc mở bán cho ngay `initial_batch` người, sau đó thêm `admit_per_minute`
người mỗi phút. Người ở vị trí k (đếm từ 0) được vào khi số suất đã mở > k. Vì số suất chỉ
phụ thuộc thời gian, không cần tiến trình nền nào "gọi tên", và mọi tiến trình API tính
ra cùng một kết quả.

Pass là chuỗi ký (JWT HS256) chứa user, concert và hạn dùng, nên `POST /orders` kiểm tra
được mà không cần truy vấn DB. Pass hết hạn sau `pass_minutes` kể từ lúc người dùng lần đầu
thấy mình được vào; hết hạn thì vào hàng lại từ cuối.

Tự bật khi quá tải (ngoài khung giờ mở bán ở trên): `check_surges` chạy định kỳ ở mọi tiến
trình, bật waiting room cho concert có số yêu cầu đặt vé đang chờ >= `surge_pending` và tắt khi
<= `surge_release_pending`. Khi tự bật, suất vào tính từ lúc bật với tốc độ `admit_per_minute`,
không có lượt vào ngay (hệ thống đang quá tải); chỗ xếp hàng của các đợt trước không giữ thứ tự.
Khi tắt, người còn trong hàng thấy `inactive` ở lần hỏi kế tiếp và đặt mua bình thường.
"""
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import jwt

from app.services.errors import NotFound, WaitingRoomRequired
from app.services.unit_of_work import UnitOfWork

_PASS_TYPE = "waiting_room_pass"
logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class WaitingRoomStatus:
    """inactive: không cần xếp hàng, đặt mua bình thường.
    not_open: chưa tới lúc được vào hàng (`opens_at` là lúc bắt đầu cho xếp hàng).
    not_joined: chưa vào hàng (chỉ trả từ GET).
    waiting: đang chờ; `position` là số thứ tự (1 = người kế tiếp được vào).
    admitted: được vào; gửi `pass_token` trong header X-Waiting-Room-Pass khi đặt mua.
    expired: pass đã hết hạn; gọi vào hàng lại (POST) để xếp cuối hàng.
    """
    status: str
    position: int | None = None
    estimated_wait_seconds: int | None = None
    pass_token: str | None = None
    pass_expires_at: datetime | None = None
    opens_at: datetime | None = None
    retry_after_seconds: int | None = None


class SurgeState:
    """Ảnh chụp các concert đang tự bật waiting room: concert_id → lúc bắt đầu.

    `check_surges` làm mới định kỳ ở mỗi tiến trình; request chỉ đọc ảnh chụp này nên không tốn
    thêm truy vấn, đổi lại chậm hơn DB tối đa một chu kỳ kiểm tra.
    """

    def __init__(self):
        self.started: dict[int, datetime] = {}


class WaitingRoomService:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], secret: str, clock=_utcnow,
                 execute=None, *, window_minutes: float = 30, lead_minutes: float = 15,
                 initial_batch: int = 100, admit_per_minute: float = 100,
                 pass_minutes: float = 10, surges: SurgeState | None = None,
                 surge_pending: int = 0, surge_release_pending: int = 0):
        if surge_pending > 0 and surge_release_pending >= surge_pending:
            raise ValueError("surge_release_pending must be lower than surge_pending")
        self.uow_factory = uow_factory
        self.secret = secret
        self.clock = clock
        self.execute = execute or (lambda operation: operation())
        self.window = timedelta(minutes=window_minutes)
        self.lead = timedelta(minutes=lead_minutes)
        self.initial_batch = initial_batch
        self.admit_per_minute = admit_per_minute
        self.pass_duration = timedelta(minutes=pass_minutes)
        self.surges = surges if surges is not None else SurgeState()
        self.surge_pending = surge_pending
        self.surge_release_pending = surge_release_pending

    # --- Quy tắc thời gian ---------------------------------------------------

    def requires_pass(self, concert, now: datetime) -> bool:
        """Đang trong đợt mở bán có waiting room, hoặc waiting room đang tự bật: đặt mua phải có pass."""
        scheduled = self.window > timedelta(0) and concert.sale_open_time <= now < concert.sale_open_time + self.window
        return scheduled or self._surge_start(concert, now) is not None

    def _scheduled(self, concert, now: datetime) -> bool:
        """Trong khung giờ waiting room theo lịch mở bán (kể cả lúc được xếp hàng trước giờ mở)."""
        return self.window > timedelta(0) and \
            concert.sale_open_time - self.lead <= now < concert.sale_open_time + self.window

    def _surge_start(self, concert, now: datetime) -> datetime | None:
        """Lúc waiting room tự bật cho concert, hoặc None. Khung giờ theo lịch được ưu tiên."""
        if self._scheduled(concert, now):
            return None
        return self.surges.started.get(concert.id)

    def admitted_count(self, concert, now: datetime) -> int:
        """Số suất đã mở tính tới `now` trong đợt mở bán (người ở vị trí < số này được vào)."""
        return self._admitted(concert.sale_open_time, now, self.initial_batch)

    def _admitted(self, since: datetime, now: datetime, initial: int) -> int:
        if now < since:
            return 0
        minutes = (now - since).total_seconds() / 60
        return initial + math.floor(self.admit_per_minute * minutes)

    def _pass_valid(self, entry, now: datetime) -> bool:
        return entry.admitted_at is not None and entry.admitted_at + self.pass_duration > now

    # --- Pass (thẻ vào cửa) ---------------------------------------------------

    def _issue_pass(self, user_id: int, concert_id: int, expires_at: datetime) -> str:
        claims = {"typ": _PASS_TYPE, "sub": str(user_id), "concert": concert_id,
                  "exp": expires_at.replace(tzinfo=timezone.utc)}
        return jwt.encode(claims, self.secret, algorithm="HS256")

    def verify_pass(self, token: str | None, user_id: int, concert, now: datetime) -> None:
        """Ném WaitingRoomRequired nếu đang có waiting room mà pass thiếu/sai/hết hạn."""
        if not self.requires_pass(concert, now):
            return
        if not token:
            raise WaitingRoomRequired("waiting room pass required")
        try:
            # Tự so hạn theo đồng hồ của service (test được) thay vì đồng hồ thật của PyJWT.
            claims = jwt.decode(token, self.secret, algorithms=["HS256"], options={"verify_exp": False})
        except jwt.PyJWTError:
            raise WaitingRoomRequired("invalid waiting room pass")
        if (claims.get("typ") != _PASS_TYPE or claims.get("sub") != str(user_id)
                or claims.get("concert") != concert.id
                or datetime.fromtimestamp(claims.get("exp", 0), timezone.utc).replace(tzinfo=None) <= now):
            raise WaitingRoomRequired("invalid or expired waiting room pass")

    # --- Vào hàng / hỏi vị trí ------------------------------------------------

    def join(self, user_id: int, concert_id: int) -> WaitingRoomStatus:
        """Vào hàng chờ (gọi lại nhiều lần vẫn giữ chỗ cũ). Pass đã hết hạn thì xếp lại cuối hàng."""
        return self.execute(lambda: self._status(user_id, concert_id, join=True))

    def status(self, user_id: int, concert_id: int) -> WaitingRoomStatus:
        """Hỏi vị trí hiện tại mà không vào hàng."""
        return self.execute(lambda: self._status(user_id, concert_id, join=False))

    def _status(self, user_id: int, concert_id: int, join: bool) -> WaitingRoomStatus:
        now = self.clock()
        with self.uow_factory() as uow:
            concert = uow.concerts.get_by_id(concert_id)
            if concert is None:
                raise NotFound(f"concert {concert_id}")
            sale_open = concert.sale_open_time  # đọc trước commit: commit làm hết hạn đối tượng ORM
            surge_start = self._surge_start(concert, now)
            if surge_start is not None:
                # Tự bật: suất tính từ lúc bật, không có lượt vào ngay; pass không bị cắt theo
                # cuối khung giờ mở bán.
                since, initial, closes_at = surge_start, 0, None
            elif self._scheduled(concert, now):
                since, initial, closes_at = sale_open, self.initial_batch, sale_open + self.window
            else:
                if now < sale_open - self.lead and self.window > timedelta(0):
                    opens_at = sale_open - self.lead
                    return WaitingRoomStatus("not_open", opens_at=opens_at,
                                             retry_after_seconds=self._retry_after((opens_at - now).total_seconds()))
                return WaitingRoomStatus("inactive")

            entry = uow.waiting_room.get(concert_id, user_id)
            if entry is None:
                if not join:
                    return WaitingRoomStatus("not_joined")
                entry = uow.waiting_room.join(concert_id, user_id, now)
            elif surge_start is not None and entry.joined_at < surge_start and not self._pass_valid(entry, now):
                # Chỗ của đợt trước (chưa tới lượt, hoặc pass đã hết hạn) không giữ thứ tự ở đợt này.
                if not join:
                    return WaitingRoomStatus("not_joined")
                entry = uow.waiting_room.requeue(entry, now)
            elif join and entry.admitted_at is not None and entry.admitted_at + self.pass_duration <= now:
                entry = uow.waiting_room.requeue(entry, now)

            ahead = uow.waiting_room.count_ahead(concert_id, entry.id, joined_since=surge_start)
            admitted = self._admitted(since, now, initial)
            # Đã được vào thì giữ (pass còn hạn) kể cả khi waiting room vừa tự bật sau đó.
            if entry.admitted_at is not None or ahead < admitted:
                if entry.admitted_at is None:
                    uow.waiting_room.mark_admitted(entry.id, now)
                    admitted_at = now
                else:
                    admitted_at = entry.admitted_at
                expires_at = admitted_at + self.pass_duration
                if closes_at is not None:
                    expires_at = min(expires_at, closes_at)
                uow.commit()
                if expires_at <= now:
                    return WaitingRoomStatus("expired")
                return WaitingRoomStatus("admitted", pass_token=self._issue_pass(user_id, concert_id, expires_at),
                                         pass_expires_at=expires_at)
            uow.commit()

        position = ahead - admitted + 1
        wait = self._estimated_wait(since, now, ahead, initial, closes_at)
        return WaitingRoomStatus("waiting", position=position, estimated_wait_seconds=wait,
                                 retry_after_seconds=self._retry_after(wait))

    def _estimated_wait(self, since: datetime, now: datetime, ahead: int, initial: int,
                        closes_at: datetime | None) -> int:
        """Thời gian tới khi số suất vượt vị trí `ahead` (tính từ 0). Khi tự bật, waiting room có
        thể tắt sớm hơn (hàng đợi đặt vé đã vơi): đây là cận trên."""
        if self.admit_per_minute <= 0:
            seconds = (closes_at - now).total_seconds() if closes_at is not None else 60
        else:
            minutes_needed = max(0, ahead + 1 - initial) / self.admit_per_minute
            seconds = (since - now).total_seconds() + minutes_needed * 60
        return max(1, math.ceil(seconds))

    # --- Tự bật khi quá tải -----------------------------------------------------

    def check_surges(self) -> dict[int, datetime]:
        """Bật/tắt waiting room theo số yêu cầu đặt vé đang chờ của từng concert, rồi làm mới
        ảnh chụp `surges` mà các request đọc. Trả về ảnh chụp mới.

        Gọi định kỳ từ luồng nền ở MỌI tiến trình API. Trạng thái nằm trong DB; bật bằng INSERT
        ... ON CONFLICT DO NOTHING, tắt bằng DELETE, đều idempotent: các tiến trình cùng kiểm tra
        vẫn ra một trạng thái và cùng một mốc bắt đầu.
        """
        if self.surge_pending <= 0:
            return {}
        now = self.clock()

        def check():
            with self.uow_factory() as uow:
                pending = uow.order_requests.pending_by_concert()
                active = uow.waiting_room.active_surges()
                started = [c for c, n in pending.items() if n >= self.surge_pending and c not in active]
                ended = [c for c in active if pending.get(c, 0) <= self.surge_release_pending]
                for concert_id in started:
                    if uow.waiting_room.start_surge(concert_id, now):
                        logger.info("waiting_room_surge state=on concert=%s pending=%s", concert_id, pending[concert_id])
                for concert_id in ended:
                    if uow.waiting_room.end_surge(concert_id):
                        logger.info("waiting_room_surge state=off concert=%s pending=%s",
                                    concert_id, pending.get(concert_id, 0))
                if started or ended:
                    uow.commit()
                    active = uow.waiting_room.active_surges()  # tiến trình khác có thể đã bật trước
                return active

        self.surges.started = self.execute(check)
        return self.surges.started

    @staticmethod
    def _retry_after(wait_seconds: float) -> int:
        """Người còn xa thì hỏi thưa hơn: giảm tải cho chính waiting room."""
        return int(min(15, max(2, wait_seconds / 4)))
