from dataclasses import asdict

from fastapi import APIRouter, Depends, Response
from starlette.concurrency import run_in_threadpool

from app.api.deps import current_user_id, limit_per_user, load_user, provide_waiting_room_service
from app.api.schemas import WaitingRoomResponse
from app.services.waiting_room_service import WaitingRoomService, WaitingRoomStatus

router = APIRouter(prefix="/concerts", tags=["waiting room"],
                   dependencies=[Depends(limit_per_user("waiting_room"))])


def _respond(response: Response, result: WaitingRoomStatus) -> WaitingRoomResponse:
    if result.retry_after_seconds is not None:
        # Gợi ý client chờ bao lâu rồi mới hỏi lại vị trí.
        response.headers["Retry-After"] = str(result.retry_after_seconds)
    data = asdict(result)
    data.pop("retry_after_seconds")
    return WaitingRoomResponse(**data)


@router.post("/{concert_id}/waiting-room", response_model=WaitingRoomResponse,
             summary="Vào hàng chờ mua vé của concert (gọi lại vẫn giữ chỗ cũ)")
async def join_waiting_room(concert_id: int, response: Response, user_id: int = Depends(current_user_id),
                            svc: WaitingRoomService = Depends(provide_waiting_room_service)):
    # Cả đám đông gọi cùng lúc khi mở bán: phần chạm DB gom vào MỘT lượt threadpool (xem deps.py).
    def join():
        return svc.join(load_user(user_id).id, concert_id)

    return _respond(response, await run_in_threadpool(join))


@router.get("/{concert_id}/waiting-room", response_model=WaitingRoomResponse,
            summary="Vị trí hiện tại trong hàng chờ; tới lượt thì kèm pass để đặt mua")
async def get_waiting_room(concert_id: int, response: Response, user_id: int = Depends(current_user_id),
                           svc: WaitingRoomService = Depends(provide_waiting_room_service)):
    def status():
        return svc.status(load_user(user_id).id, concert_id)

    return _respond(response, await run_in_threadpool(status))
