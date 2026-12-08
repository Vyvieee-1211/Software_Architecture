"""Đặt vé bất đồng bộ qua hàng đợi.

Áp dụng các pattern trong Azure Architecture Center:

- Asynchronous Request-Reply: `submit` chỉ kiểm tra nhanh rồi xếp yêu cầu vào hàng đợi;
  API trả ngay 202 kèm địa chỉ trạng thái. Client hỏi `get` cho đến khi có kết quả, nên
  request HTTP không còn phải chờ phần việc tranh chấp nhất (khóa user, trừ kho, gán vé)
  và không còn tình huống "timeout rồi không biết đơn đã tạo hay chưa".
- Queue-Based Load Leveling: lúc mở bán, hàng nghìn request chỉ chèn một dòng vào
  `order_requests`; số worker cố định mới là thứ chạm vào dòng tồn kho nóng, nên tải
  lên DB được san phẳng thay vì dồn hết vào một lúc.
- Competing Consumers: nhiều worker (luồng hoặc tiến trình) cùng gọi `process_next`;
  SKIP LOCKED chia việc, mỗi yêu cầu được đánh dấu xong trong CÙNG transaction tạo đơn.
- Retry (kèm idempotency): client gửi lại cùng Idempotency-Key nhận lại đúng yêu cầu cũ;
  lỗi DB tạm thời được `execute` chạy lại từ đầu; yêu cầu làm worker lỗi lặp lại bị
  loại sau `max_attempts` lần (poison message) để không chặn hàng đợi.
"""
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from app.services.errors import BusinessError, Forbidden, IdempotencyKeyReused, NotFound, SoldOut
from app.services.infrastructure_errors import DatabaseUnavailable
from app.services.order_data import OrderData
from app.services.order_service import OrderService, check_sale_window
from app.services.single_flight import SingleFlight
from app.services.unit_of_work import OrderRequestRecord, UnitOfWork

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class OrderRequestData:
    id: int
    user_id: int
    ticket_type_id: int
    quantity: int
    status: str  # pending | succeeded | failed
    order_id: int | None
    error: str | None
    detail: str | None
    created_at: datetime
    completed_at: datetime | None

    @classmethod
    def from_record(cls, request: OrderRequestRecord) -> "OrderRequestData":
        return cls(
            id=request.id, user_id=request.user_id, ticket_type_id=request.ticket_type_id,
            quantity=request.quantity, status=request.status, order_id=request.order_id,
            error=request.error, detail=request.detail, created_at=request.created_at,
            completed_at=request.completed_at,
        )


def order_key(request_id: int) -> str:
    """Khóa idempotency của đơn sinh từ một yêu cầu: dù yêu cầu bị xử lý lại (worker
    chết sau commit, hai worker trên SQLite lấy trùng) cũng chỉ có một đơn."""
    return f"request:{request_id}"


class _AlreadyHandled(Exception):
    """Yêu cầu đã được worker khác xử lý xong: huỷ phần việc của mình về savepoint."""


class OrderRequestService:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], orders: OrderService,
                 clock=_utcnow, execute=None, *, max_attempts: int = 3, batch_size: int = 1,
                 on_submitted: Callable[[], None] | None = None, waiting_room=None,
                 flights: SingleFlight | None = None):
        self.uow_factory = uow_factory
        self.orders = orders
        self.clock = clock
        self.execute = execute or (lambda operation: operation())
        self.max_attempts = max_attempts
        # Số yêu cầu CÙNG hạng vé một worker lấy và xử lý trong một transaction.
        self.batch_size = max(1, batch_size)
        # Báo worker trong cùng tiến trình có việc mới (không bắt buộc: worker ở tiến trình
        # khác được đánh thức qua PostgreSQL NOTIFY, và mọi worker vẫn tự hỏi định kỳ).
        self.on_submitted = on_submitted
        # WaitingRoomService (nếu có): trong đợt mở bán, yêu cầu phải kèm pass hợp lệ.
        self.waiting_room = waiting_room
        # Dùng chung một SingleFlight cho cả tiến trình thì mới gộp được request trùng.
        self.flights = flights or SingleFlight()

    # --- Phía client: gửi yêu cầu, hỏi trạng thái ----------------------------

    def submit(self, user_id: int, ticket_type_id: int, quantity: int,
               idempotency_key: str | None = None,
               waiting_room_pass: str | None = None) -> tuple[OrderRequestData, bool]:
        """Xếp yêu cầu đặt vé vào hàng đợi. Trả về (yêu cầu, created).

        created=False: đây là lần gửi lại cùng Idempotency-Key, trả về yêu cầu cũ (dù nó
        đang chờ, đã thành công hay đã thất bại) — không xếp thêm.
        Lỗi chắc chắn thấy được ngay (không có hạng vé, ngoài giờ bán, đã hết vé) được
        ném ra luôn, không lưu gì, để client sửa và gửi lại mà không phải hỏi trạng thái.
        """
        if quantity <= 0:
            raise ValueError("quantity must be greater than 0")
        if quantity > self.orders.max_per_order:
            raise ValueError(f"quantity must not exceed {self.orders.max_per_order} per order")

        def run():
            return self.execute(lambda: self._submit(user_id, ticket_type_id, quantity, idempotency_key,
                                                     waiting_room_pass))

        if idempotency_key is None:
            result = run()
        else:
            # Gửi trùng cùng khoá trong lúc lần đầu còn chạy: chờ chung một kết quả thay vì
            # cùng tranh unique index. Payload (và pass waiting room) nằm trong khoá gộp, nên
            # payload khác vẫn xuống DB và nhận IdempotencyKeyReused như cũ.
            (request, created), shared = self.flights.do(
                ("submit", user_id, idempotency_key, ticket_type_id, quantity, waiting_room_pass), run)
            result = (request, created and not shared)  # luồng chờ chung = một lần "gửi lại"
        if result[1] and self.on_submitted is not None:
            self.on_submitted()
        return result

    def _submit(self, user_id, ticket_type_id, quantity, idempotency_key, waiting_room_pass=None):
        with self.uow_factory() as uow:
            if idempotency_key is not None:
                existing = uow.order_requests.get_by_key(user_id, idempotency_key)
                if existing is not None:
                    return self._replay(existing, ticket_type_id, quantity), False

            ticket_type = uow.ticket_types.get_by_id(ticket_type_id)
            if ticket_type is None:
                raise NotFound(f"ticket_type {ticket_type_id}")
            concert = uow.concerts.get_by_id(ticket_type.concert_id)
            now = self.clock()
            check_sale_window(concert, now)
            if self.waiting_room is not None:
                # Gửi lại cùng Idempotency-Key đã trả kết quả ở trên, không cần pass còn hạn.
                self.waiting_room.verify_pass(waiting_room_pass, user_id, concert, now)
            # Đọc không khóa, chỉ để từ chối sớm khi đã hết: worker mới là nơi trừ kho thật.
            if ticket_type.remaining < quantity:
                raise SoldOut(f"ticket_type {ticket_type_id}")

            request = uow.order_requests.create(user_id=user_id, ticket_type_id=ticket_type_id,
                                                quantity=quantity, idempotency_key=idempotency_key)
            if request is None:  # lần gửi trùng khóa khác vừa thắng
                existing = uow.order_requests.get_by_key(user_id, idempotency_key)
                return self._replay(existing, ticket_type_id, quantity), False
            result = OrderRequestData.from_record(request)
            uow.commit()
        return result, True

    @staticmethod
    def _replay(request, ticket_type_id: int, quantity: int) -> OrderRequestData:
        if request.ticket_type_id != ticket_type_id or request.quantity != quantity:
            raise IdempotencyKeyReused("Idempotency-Key was already used for a different order request")
        return OrderRequestData.from_record(request)

    def get(self, user_id: int, request_id: int) -> tuple[OrderRequestData, OrderData | None]:
        """Trạng thái yêu cầu; kèm đơn đã tạo khi yêu cầu thành công."""
        return self.execute(lambda: self._get(user_id, request_id))

    def _get(self, user_id, request_id):
        with self.uow_factory() as uow:
            request = uow.order_requests.get_by_id(request_id)
            if request is None:
                raise NotFound(f"order request {request_id}")
            if request.user_id != user_id:
                raise Forbidden("not your order request")
            order = None
            if request.order_id is not None:
                order = OrderData.from_order(uow.orders.get_by_id(request.order_id))
            return OrderRequestData.from_record(request), order

    # --- Phía worker: xử lý hàng đợi ------------------------------------------

    def process_next(self) -> int:
        """Xử lý MỘT LÔ yêu cầu (tối đa `batch_size`, cùng hạng vé). Trả về số yêu cầu đã
        xử lý xong; 0 khi hàng đợi rỗng.

        Cả lô nằm trong một transaction: dòng tồn kho nóng chỉ bị khoá/nhả và commit một
        lần cho cả lô thay vì một lần mỗi yêu cầu. Mỗi yêu cầu chạy trong SAVEPOINT riêng:
        lỗi nghiệp vụ (hết vé, vượt giới hạn giữ…) chỉ huỷ phần việc của yêu cầu đó, rồi
        ghi `failed` ngay trong transaction của lô; các yêu cầu khác vẫn được giữ chỗ.

        Lỗi bất ngờ (bug) → cả lô rollback, chỉ yêu cầu gây lỗi bị tính một lần hỏng
        (poison message); các yêu cầu khác vẫn `pending` và được lấy lại ở lượt sau.
        Ném DatabaseUnavailable khi DB không dùng được (worker tự nghỉ rồi thử lại).
        """
        current: list[int] = []  # id yêu cầu đang xử lý, để ghi lỗi sau khi rollback
        held: list[OrderData] = []  # đơn vừa tạo trong lô, phát OrderHeld sau khi commit
        swept: set[int] = set()  # yêu cầu bị đánh dấu SoldOut hàng loạt trong lượt này

        def attempt() -> int:
            current.clear()
            held.clear()  # `execute` có thể chạy lại cả lô từ đầu
            swept.clear()
            with self.uow_factory() as uow:
                batch = uow.order_requests.claim_batch(self.batch_size)
                if not batch:
                    return 0
                ticket_type_id = batch[0].ticket_type_id  # cả lô cùng hạng vé; đọc trước commit
                # Khoá TRƯỚC mọi user của lô theo id tăng dần. place_in khoá user của từng
                # yêu cầu; nếu để khoá theo thứ tự đến, lô A (user1 → user2) và lô B
                # (user2 → user1) chạy song song sẽ deadlock. Cùng một thứ tự khoá cho mọi
                # lô (user tăng dần → dòng tồn kho) thì không còn vòng chờ. place_in khoá
                # lại sau đó là thao tác không tốn gì vì transaction đã giữ khoá.
                for user_id in sorted({request.user_id for request in batch}):
                    uow.users.lock(user_id)
                for request in batch:
                    if request.id in swept:
                        continue  # đã bị đánh dấu SoldOut cùng lượt, không cần thử giữ chỗ
                    current[:] = [request.id]
                    order = self._process_one(uow, request, swept)
                    if order is not None:
                        held.append(order)
                current.clear()
                uow.commit()
            if swept:
                logger.info("order_requests_sold_out ticket_type=%s failed=%s", ticket_type_id, len(swept))
            return len(batch)

        try:
            handled = self.execute(attempt)
        except DatabaseUnavailable:
            raise
        except Exception as exc:
            if not current:
                raise
            logger.exception("order_request_failed id=%s", current[0])
            self.execute(lambda: self._record_crash(current[0], f"{type(exc).__name__}: {exc}"))
            return 1
        # Phát SAU commit: người nghe không bao giờ thấy đơn của một lô đã rollback.
        for order in held:
            self.orders.publish_held(order)
        return handled

    def _process_one(self, uow: UnitOfWork, request, swept: set[int]) -> OrderData | None:
        """Xử lý một yêu cầu của lô trong SAVEPOINT riêng. Trả về đơn VỪA tạo, hoặc None
        (yêu cầu thất bại, đơn đã có từ trước, hoặc worker khác đã xử lý xong). Hết vé thì
        thêm vào `swept` id các yêu cầu chờ bị đánh dấu SoldOut cùng lúc."""
        try:
            with uow.savepoint():
                order, created = self.orders.place_in(uow, request.user_id, request.ticket_type_id,
                                                       request.quantity, order_key(request.id))
                # Đánh dấu xong cùng transaction với tạo đơn: commit cả hai hoặc không gì cả.
                # False chỉ xảy ra khi worker khác đã xong yêu cầu này trước (SQLite): huỷ
                # phần việc của mình về savepoint, không để lại đơn mồ côi.
                if not uow.order_requests.complete(request.id, order.id, self.clock()):
                    raise _AlreadyHandled()
        except _AlreadyHandled:
            return None
        except BusinessError as exc:
            # Kết quả nghiệp vụ chắc chắn: savepoint đã huỷ phần việc dở của yêu cầu này.
            # Có điều kiện `status = 'pending'`: worker khác đã xong thì giữ kết quả đó.
            now = self.clock()
            uow.order_requests.fail(request.id, type(exc).__name__, str(exc), now)
            if isinstance(exc, SoldOut):
                # Hết vé: yêu cầu đang chờ cùng hạng vé mà đòi nhiều hơn số còn lại cũng chỉ có
                # thể nhận SoldOut. Đánh dấu hết trong một câu UPDATE, cùng transaction của lô,
                # thay vì để worker lấy từng lô: đợt S2 08/12 có 1.088 yêu cầu SoldOut xử lý
                # tuần tự ~15 cái/giây, 670 user chờ quá 60 giây.
                swept.update(uow.order_requests.fail_unfillable(
                    request.ticket_type_id, type(exc).__name__, str(exc), now))
            return None
        return order if created else None

    def _record_crash(self, request_id, detail):
        with self.uow_factory() as uow:
            if uow.order_requests.record_crash(request_id, detail, self.max_attempts, self.clock()):
                uow.commit()

    def drain(self, limit: int = 10_000) -> int:
        """Xử lý đến khi hàng đợi rỗng (hoặc đủ `limit` yêu cầu). Trả về số yêu cầu đã xử lý."""
        processed = 0
        while processed < limit:
            handled = self.process_next()
            if not handled:
                break
            processed += handled
        return processed
