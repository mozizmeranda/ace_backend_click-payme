# pyrefly: ignore[missing-import]
from aiogram.dispatcher import router
from fastapi import APIRouter, BackgroundTasks, HTTPException, Depends
from pydantic import BaseModel
from database.database import db
from config.models import GetPricesBody
from admin.hot_slots import router as hot_slots_router




router = APIRouter(prefix="/admin", tags=["Admin"])
router.include_router(hot_slots_router)


@router.post("/get-prices")
async def get_prices(body: GetPricesBody):
    location_id = body.location
    prices = await db.get_prices_by_location(location_id)
    
    resp = {}
    for time_slot_data in prices:
        resp[time_slot_data[2]] = time_slot_data[0]

    return resp


class MemberPaymentNotifyBody(BaseModel):
    location: str
    telegram_id: int
    notify_on_payment: bool


@router.get("/court-members/payment-notify")
async def get_court_members_payment_notify(location: str):
    """Список участников корта и статус уведомлений об оплате."""
    return {"location": location, "members": await db.get_calendar_members(location)}


@router.put("/court-members/payment-notify")
async def set_court_member_payment_notify(body: MemberPaymentNotifyBody):
    """Включает или отключает уведомления об оплате для участника корта."""
    updated = await db.set_member_payment_notify(body.location, body.telegram_id, body.notify_on_payment)
    if not updated:
        raise HTTPException(status_code=404, detail="Участник на данном корте не найден")
    return {
        "status": "ok",
        "location": body.location,
        "telegram_id": body.telegram_id,
        "notify_on_payment": body.notify_on_payment,
    }



