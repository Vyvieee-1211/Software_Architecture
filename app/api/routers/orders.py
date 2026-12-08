import io
from dataclasses import asdict
from typing import Annotated

import segno
from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from starlette.concurrency import run_in_threadpool

from app import config
from app.api.deps import (
    current_user_id, get_cancellation_service, get_current_user, get_order_service, get_payment_service,
    limit_per_user, load_user, provide_order_request_service,
)
from app.api.schemas import (
    CreateOrderRequest, OrderRequestResponse, OrderResponse, PayRequest, PaymentResponse, TicketResponse,
)
from app.repositories.models import User
from app.services.cancellation_service import CancellationService
from app.services.order_request_service import OrderRequestData, OrderRequestService
from app.services.order_service import OrderService
from app.services.payment_service import PaymentService

# Mọi endpoint đều cần JWT hợp lệ (401 nếu thiếu/sai), kiểm tra trên event loop, không chạm DB.
# Endpoint nào cần bản ghi User thì tự khai báo Depends(get_current_user), hoặc gọi load_user
# trong lượt threadpool của chính nó (hai endpoint hàng đợi bên dưới).
router = APIRouter(
    prefix="/orders",
    tags=["orders"],
    dependencies=[Depends(current_user_id)],
)

IdempotencyKey = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        min_length=8,
        max_length=64,
        pattern=r"^[A-Za-z0-9_\-:.]+$",
        description=(
            "Khoá duy nhất cho MỘT lần đặt vé (khuyến nghị UUID). Gửi lại cùng khoá khi "
            "retry sau timeout/lỗi mạng: server trả lại ĐÚNG yêu cầu đã xếp hàng (header "
            "Idempotent-Replayed: true) thay vì xếp thêm yêu cầu mới."
        ),
    ),
]


WaitingRoomPass = Annotated[
    str | None,
    Header(
        alias="X-Waiting-Room-Pass",
        description="Thẻ vào cửa lấy từ `GET /concerts/{id}/waiting-room` (status admitted). Bắt buộc "
                    "trong đợt mở bán có waiting room; ngoài đợt đó thì bỏ qua.",
    ),
]


def request_status_url(request_id: int) -> str:
    return f"/orders/requests/{request_id}"


def _request_response(response: Response, request: OrderRequestData, order=None) -> OrderRequestResponse:
    response.headers["Location"] = request_status_url(request.id)
    if request.status == "pending":
        # Gợi ý client chờ bao lâu trước khi hỏi lại trạng thái.
        response.headers["Retry-After"] = str(config.ORDER_STATUS_RETRY_AFTER_SECONDS)
    return OrderRequestResponse(**asdict(request),
                                order=None if order is None else OrderResponse.model_validate(order))


@router.post(
    "",
    response_model=OrderRequestResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Gửi yêu cầu giữ chỗ (bất đồng bộ): xếp hàng rồi hỏi trạng thái ở header `Location`",
    responses={
        202: {"description": "Đã nhận yêu cầu. Hỏi `GET /orders/requests/{id}` (header Location) "
                             "sau `Retry-After` giây cho đến khi status là succeeded/failed."},
        400: {"description": "Chưa mở bán (SaleNotOpen) hoặc concert đã diễn ra (SaleClosed)."},
        403: {"description": "Đang trong đợt mở bán có waiting room mà thiếu/sai pass (WaitingRoomRequired)."},
        409: {"description": "Đã hết vé, hoặc Idempotency-Key đã dùng cho yêu cầu khác."},
        429: {"description": "Gửi quá nhiều yêu cầu đặt mua (RateLimited), xem Retry-After."},
    },
    dependencies=[Depends(limit_per_user("orders"))],
)
async def create_order(
    body: CreateOrderRequest,
    response: Response,
    idempotency_key: IdempotencyKey = None,
    waiting_room_pass: WaitingRoomPass = None,
    user_id: int = Depends(current_user_id),
    svc: OrderRequestService = Depends(provide_order_request_service),
):
    # Endpoint nóng nhất lúc mở bán: phần chạm DB (đọc user + xếp hàng) gom vào MỘT lượt
    # threadpool; dependency và kiểm tra response chạy trên event loop (xem deps.py).
    def submit():
        user = load_user(user_id)
        return svc.submit(user.id, body.ticket_type_id, body.quantity, idempotency_key, waiting_room_pass)

    request, created = await run_in_threadpool(submit)
    if not created:
        response.headers["Idempotent-Replayed"] = "true"
    return _request_response(response, request)


@router.get(
    "/requests/{request_id}",
    response_model=OrderRequestResponse,
    summary="Trạng thái yêu cầu giữ chỗ: pending → succeeded (kèm đơn) | failed (kèm lỗi)",
    dependencies=[Depends(limit_per_user("order_status"))],
)
async def get_order_request(
    request_id: int,
    response: Response,
    user_id: int = Depends(current_user_id),
    svc: OrderRequestService = Depends(provide_order_request_service),
):
    # Client hỏi lại mỗi Retry-After giây trong lúc chờ: cũng chỉ MỘT lượt threadpool.
    def fetch():
        user = load_user(user_id)
        return svc.get(user.id, request_id)

    request, order = await run_in_threadpool(fetch)
    return _request_response(response, request, order)


@router.get("/me", response_model=list[OrderResponse])
def get_my_orders(user: User = Depends(get_current_user), svc: OrderService = Depends(get_order_service)):
    return svc.list_my_orders(user.id)


@router.get("/{order_id}", response_model=OrderResponse)
def get_order(
    order_id: int,
    user: User = Depends(get_current_user),
    svc: OrderService = Depends(get_order_service),
):
    return svc.get_order(user.id, order_id)


@router.delete(
    "/{order_id}",
    response_model=OrderResponse,
    summary="Hủy đơn: đơn đang giữ chỗ trả vé về kho; đơn đã thanh toán hoàn tiền",
    responses={409: {"description": "Đơn đã hủy/hết hạn (InvalidState), hoặc đơn đã thanh toán "
                                    "nhưng quá sát giờ diễn để hoàn tiền (RefundWindowClosed)."}},
)
def cancel_order(
    order_id: int,
    user: User = Depends(get_current_user),
    svc: CancellationService = Depends(get_cancellation_service),
):
    # Đơn tự quyết định cách huỷ theo trạng thái của nó (State pattern, xem order_states.py),
    # trong một UoW duy nhất; router không còn rẽ nhánh theo status.
    return svc.cancel(user.id, order_id)


@router.post(
    "/{order_id}/pay",
    response_model=PaymentResponse,
    summary="Tạo giao dịch ở cổng thanh toán cho đơn đang giữ chỗ",
    responses={409: {"description": "Đơn không còn ở trạng thái giữ chỗ, hoặc đã quá hạn (HoldExpired)."}},
)
def pay_order(
    order_id: int,
    body: PayRequest | None = None,
    user: User = Depends(get_current_user),
    svc: PaymentService = Depends(get_payment_service),
):
    return svc.start_payment(user.id, order_id, body.provider if body else None)


@router.get("/{order_id}/tickets", response_model=list[TicketResponse])
def get_order_tickets(
    order_id: int,
    user: User = Depends(get_current_user),
    svc: OrderService = Depends(get_order_service),
):
    return svc.list_tickets(user.id, order_id)


@router.get(
    "/{order_id}/tickets/{ticket_id}/qr",
    response_class=Response,
    summary="Ảnh mã QR (SVG) của một vé đã xuất",
    responses={200: {"content": {"image/svg+xml": {}}}, 404: {"description": "Vé chưa được xuất."}},
)
def get_ticket_qr(
    order_id: int,
    ticket_id: int,
    user: User = Depends(get_current_user),
    svc: OrderService = Depends(get_order_service),
):
    ticket = next((t for t in svc.list_tickets(user.id, order_id) if t.id == ticket_id), None)
    if ticket is None or ticket.qr_code is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Ticket has not been issued")
    # Phải là file SVG độc lập (có xmlns): svg_inline() bỏ xmlns nên <img> không vẽ được.
    buffer = io.BytesIO()
    segno.make(ticket.qr_code, error="m").save(buffer, kind="svg", scale=6, border=2, xmldecl=False)
    return Response(content=buffer.getvalue(), media_type="image/svg+xml",
                    headers={"Cache-Control": "private, no-store"})
