"""Định nghĩa cấu trúc dữ liệu"""
from datetime import datetime, timezone
from decimal import Decimal

from typing import Literal

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=6, max_length=128)
    full_name: str | None = None


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class UserResponse(BaseModel):
    id: int
    email: str
    full_name: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


class ProfileResponse(UserResponse):
    is_admin: bool


class TicketTypeInput(BaseModel):
    name: str = Field(min_length=1, max_length=50)
    price: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    # Mỗi vé là một dòng trong bảng tickets (sinh sẵn), nên giới hạn số vé mỗi hạng.
    total_quantity: int = Field(ge=1, le=100000)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value):
        if not value.strip():
            raise ValueError("Ticket name must not be blank")
        return value.strip()


class ConcertInput(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    artist: str | None = Field(default=None, max_length=255)
    venue: str | None = Field(default=None, max_length=255)
    start_time: datetime
    sale_open_time: datetime

    @field_validator("name")
    @classmethod
    def clean_name(cls, value):
        if not value.strip():
            raise ValueError("Concert name must not be blank")
        return value.strip()

    @field_validator("start_time", "sale_open_time")
    @classmethod
    def utc_time(cls, value):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value

    @model_validator(mode="after")
    def validate_dates(self):
        if self.sale_open_time > self.start_time:
            raise ValueError("Sale opening must not be after concert start")
        return self


class CreateConcertInput(ConcertInput):
    ticket_types: list[TicketTypeInput] = Field(min_length=1, max_length=30)


class ConcertResponse(BaseModel):
    id: int
    name: str
    artist: str | None
    venue: str | None
    start_time: datetime
    sale_open_time: datetime

    model_config = {"from_attributes": True}


class TicketTypeResponse(BaseModel):
    id: int
    concert_id: int
    name: str
    price: Decimal
    total_quantity: int
    remaining: int

    model_config = {"from_attributes": True}


class CreateOrderRequest(BaseModel):
    ticket_type_id: int
    quantity: int = Field(gt=0, le=10)


class OrderResponse(BaseModel):
    id: int
    user_id: int
    ticket_type_id: int
    quantity: int
    status: str = Field(description="held | paid | expired | cancelled | failed | refunded")
    unit_price: Decimal
    total_amount: Decimal
    expires_at: datetime = Field(description="Hạn giữ chỗ (UTC). Quá hạn mà chưa thanh toán thì vé được trả về kho.")
    paid_at: datetime | None
    created_at: datetime

    model_config = {"from_attributes": True}


class OrderRequestResponse(BaseModel):
    """Trạng thái một yêu cầu đặt vé đang xếp hàng (Asynchronous Request-Reply)."""
    id: int
    status: str = Field(description="pending | succeeded | failed")
    ticket_type_id: int
    quantity: int
    order_id: int | None = Field(description="Đơn đã tạo khi status = succeeded.")
    error: str | None = Field(description="Tên lỗi nghiệp vụ khi status = failed, vd. SoldOut.")
    detail: str | None
    created_at: datetime
    completed_at: datetime | None
    order: OrderResponse | None = Field(default=None, description="Đơn đã tạo (chỉ có ở GET trạng thái).")

    model_config = {"from_attributes": True}


class TicketResponse(BaseModel):
    id: int
    ticket_type_id: int
    seat_no: str
    status: str = Field(description="held | sold")
    qr_code: str | None = Field(description="Nội dung mã QR; chỉ có khi đơn đã thanh toán.")

    model_config = {"from_attributes": True}


class PayRequest(BaseModel):
    provider: str | None = Field(
        default=None,
        description="Cổng khách chọn (một trong GET /payments/providers); bỏ trống = cổng mặc định.",
    )


class PaymentProvidersResponse(BaseModel):
    providers: list[str] = Field(description="Các cổng đang bật, cổng mặc định đứng đầu.")


class PaymentResponse(BaseModel):
    order_id: int
    payment_id: str
    payment_url: str = Field(description="Chuyển khách tới địa chỉ này để thanh toán.")
    amount: Decimal
    provider: str

    model_config = {"from_attributes": True}


class WebhookResponse(BaseModel):
    result: str = Field(description="accepted: đã ghi vào inbox, đơn được chốt ngay sau đó · "
                                    "duplicate: sự kiện này đã nhận trước đó")
    order_id: int


class MockPayRequest(BaseModel):
    token: str
    result: Literal["success", "failed"] = "success"


class WaitingRoomResponse(BaseModel):
    status: Literal["inactive", "not_open", "not_joined", "waiting", "admitted", "expired"] = Field(
        description="inactive: không cần xếp hàng · not_open: chưa tới giờ vào hàng · waiting: đang chờ · "
                    "admitted: được vào, gửi pass_token trong header X-Waiting-Room-Pass khi đặt mua · "
                    "expired: pass hết hạn, gọi POST để xếp lại cuối hàng")
    position: int | None = Field(None, description="Số thứ tự trong hàng chờ (1 = người kế tiếp)")
    estimated_wait_seconds: int | None = None
    pass_token: str | None = None
    pass_expires_at: datetime | None = None
    opens_at: datetime | None = Field(None, description="Lúc bắt đầu cho vào hàng chờ (khi status = not_open)")
