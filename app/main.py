"""Điểm vào của ứng dụng: tạo FastAPI app, gắn router, dịch lỗi nghiệp vụ → HTTP."""
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app import config
from app.api.deps import (
    check_readiness, get_database_metrics, get_order_request_service, get_order_service,
    get_payment_gateways, get_payment_service, get_waiting_room_service,
)
from app.api.load_shedding import LoadShedder
from app.api.rate_limit import RateLimitExceeded
from app.api.routers import auth, concerts, orders, concert_management, mock_gateway, payments, waiting_room
from app.integrations import payment_providers
from app.inbox_worker import build_inbox_worker
from app.observability import observe_runtime
from app.order_worker import OrderRequestWorker, wakeup as order_queue_wakeup
from app.outbox_relay import build_outbox_relay
from app.repositories.database import init_db
from app.repositories.queue_listener import build_queue_listener
from app.services import errors
from app.services.infrastructure_errors import DatabaseUnavailable
from app.sweeper import HoldSweeper
from app.waiting_room_monitor import WaitingRoomMonitor


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with observe_runtime(get_database_metrics):
        init_db()
        background = []
        if config.HOLD_SWEEP_INTERVAL_SECONDS > 0:
            background.append(HoldSweeper(lambda: get_order_service().expire_holds(),
                                          config.HOLD_SWEEP_INTERVAL_SECONDS))
        if config.ORDER_WORKERS > 0:
            background.append(OrderRequestWorker(lambda: get_order_request_service().process_next(),
                                                 config.ORDER_WORKERS, config.ORDER_WORKER_POLL_SECONDS))
            # PostgreSQL: nghe NOTIFY để cả yêu cầu gửi vào tiến trình API KHÁC cũng đánh thức
            # worker ở đây ngay. SQLite: None, worker dựa vào tín hiệu nội bộ + hỏi định kỳ.
            listener = build_queue_listener(config.DATABASE_URL, order_queue_wakeup.set)
            if listener is not None:
                background.append(listener)
        if config.WAITING_ROOM_SURGE_PENDING > 0 and config.WAITING_ROOM_SURGE_CHECK_SECONDS > 0:
            background.append(WaitingRoomMonitor(lambda: get_waiting_room_service().check_surges(),
                                                 config.WAITING_ROOM_SURGE_CHECK_SECONDS))
        if config.PAYMENT_INBOX_WORKERS > 0:
            background.append(build_inbox_worker(
                lambda: get_payment_service(get_payment_gateways()).process_next_inbox(),
                config.PAYMENT_INBOX_WORKERS, config.PAYMENT_INBOX_POLL_SECONDS))
        if config.PAYMENT_OUTBOX_WORKERS > 0:
            # Không phụ thuộc request: dùng bộ cổng của tiến trình (get_payment_gateways), không qua Depends.
            background.append(build_outbox_relay(
                lambda: get_payment_service(get_payment_gateways()).relay_next(),
                config.PAYMENT_OUTBOX_WORKERS, config.PAYMENT_OUTBOX_POLL_SECONDS))
        for task in background:
            task.start()
        try:
            yield
        finally:
            for task in background:
                task.stop()


app = FastAPI(
    title="Concert Ticketing API",
    version="0.2.0",
    description="Backend đặt vé concert: giữ chỗ có hạn, thanh toán qua cổng bên thứ ba, xuất vé QR.",
    lifespan=lifespan,
)

app.include_router(auth.router)
app.include_router(concerts.router)
app.include_router(waiting_room.router)
app.include_router(orders.router)
app.include_router(concert_management.router)
app.include_router(payments.router)
if "mock" in payment_providers():
    app.include_router(mock_gateway.router)


ERROR_STATUS = {
    errors.NotFound: 404,
    errors.EmailAlreadyExists: 409,
    errors.InvalidCredentials: 401,
    errors.InvalidToken: 401,
    errors.SaleNotOpen: 400,
    errors.SoldOut: 409,
    errors.Forbidden: 403,
    errors.InvalidState: 409,
    errors.IdempotencyKeyReused: 409,
    errors.SaleClosed: 400,
    errors.HoldLimitExceeded: 409,
    errors.HoldExpired: 409,
    errors.InvalidWebhookSignature: 401,
    errors.PaymentGatewayError: 502,
    errors.UnsupportedPaymentProvider: 400,
    errors.RefundWindowClosed: 409,
    errors.WaitingRoomRequired: 403,
}


@app.exception_handler(errors.BusinessError)
def business_error_handler(request: Request, exc: errors.BusinessError):
    status_code = ERROR_STATUS.get(type(exc), 400)
    return JSONResponse(
        status_code=status_code,
        content={"error": type(exc).__name__, "detail": str(exc)},
    )


@app.get("/health", tags=["ops"])
def health():
    return {"status": "ok"}


@app.exception_handler(RateLimitExceeded)
def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    return JSONResponse(
        status_code=429,
        content={"error": "RateLimited", "detail": "Too many requests, please retry later"},
        headers={"Retry-After": str(exc.retry_after)},
    )


@app.get("/ready", tags=["ops"])
def ready():
    check_readiness()
    return {"status": "ready"}


@app.exception_handler(DatabaseUnavailable)
def database_error_handler(request: Request, exc: DatabaseUnavailable):
    return JSONResponse(
        status_code=503,
        content={"error": "DatabaseUnavailable", "detail": str(exc)},
        headers={"Retry-After": str(exc.retry_after)},
    )


# Load shedding bọc ngoài cùng: từ chối request thừa trước khi nó tốn tài nguyên nào khác.
app.add_middleware(LoadShedder, max_in_flight=config.MAX_IN_FLIGHT_REQUESTS,
                   retry_after=config.OVERLOAD_RETRY_AFTER_SECONDS,
                   exempt_prefixes=("/health", "/ready", "/payments", "/mock-gateway"))

# Mount frontend sau cùng để không che các route API.
app.mount(
    "/",
    StaticFiles(directory=Path(__file__).resolve().parent.parent / "frontend", html=True),
    name="frontend",
)
