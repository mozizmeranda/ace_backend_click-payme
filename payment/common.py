"""Общие модели и проверка заказа для эндпоинтов получения ссылки на оплату."""
from fastapi import HTTPException, status
from pydantic import BaseModel

from database.database import db


class PaymentLinkRequest(BaseModel):
    user_id: int
    pending_id: str  # temporary_order_id, полученный из /get-full-price


class PaymentLinkResponse(BaseModel):
    url: str


_HTTP_ERRORS = {
    "not_found": (status.HTTP_404_NOT_FOUND, "Order not found"),
    "paid": (status.HTTP_409_CONFLICT, "Order already paid"),
    "expired": (status.HTTP_410_GONE, "Order expired"),
}


async def reserve_order(body: PaymentLinkRequest) -> dict:
    """Проверяет заказ пользователя (атомарно в БД); ошибки -> HTTPException."""
    result = await db.reserve_order_for_payment(body.user_id, body.pending_id)
    if result["status"] != "payable":
        code, detail = _HTTP_ERRORS[result["status"]]
        raise HTTPException(status_code=code, detail=detail)
    return result["order"]
