"""Уведомления в Telegram. Вызываются ТОЛЬКО после commit; ошибки отправки не пробрасываются."""
import logging

from config import config
from database.database import db
from telegram_bot.admin import COORDINATES, code_lock, contacts, get_yandex_maps_loc, t
from telegram_bot.bot_app import bot
from telegram_bot.keyboards import keyboard

logger = logging.getLogger(__name__)

_TEXTS = {
    "paid": {
        "ru": "Оплата прошла, бронь подтверждена✅",
        "en": "Payment received, booking confirmed✅",
        "uz": "To‘lov qabul qilindi, bron tasdiqlandi✅",
        "uz-cyr": "Тўлов қабул қилинди, брон тасдиқланди✅",
    },
    "cancelled": {
        "ru": "Бронь отменена, деньги будут возвращены.",
        "en": "Booking cancelled, the money will be refunded.",
        "uz": "Bron bekor qilindi, pul qaytariladi.",
        "uz-cyr": "Брон бекор қилинди, пул қайтарилади.",
    },
}


def _text(key: str, lang: str) -> str:
    return _TEXTS[key].get(lang, _TEXTS[key]["ru"])


async def _booking_summary(booking: dict) -> str:
    calendar = await db.get_calendar(booking["location"])
    location_name = calendar["name"] if calendar else booking["location"]
    return (
        f"📍 {location_name}\n"
        f"📅 {booking['booking_date']}\n"
        f"⏰ {', '.join(booking['time_slots'])}\n"
        f"💰 {booking['amount']}"
    )


async def notify_booking_paid(booking: dict) -> None:
    """booking — словарь из database.py (order_id, telegram_id, location, booking_date, time_slots, amount)."""
    try:
        telegram_id, location = booking["telegram_id"], booking["location"]
        lang = await db.get_lang(telegram_id) or "ru"
        coordinates = COORDINATES.get(location)
        if coordinates:
            await bot.send_location(
                chat_id=telegram_id, latitude=coordinates["latitude"], longitude=coordinates["longitude"]
            )
        extra = ""
        if location in config.LOCATIONS_YANDEX_MAPS:
            extra += f"\n{get_yandex_maps_loc(lang, location)}"
        if location in contacts:
            extra += f"\n{code_lock(lang, location)}"
        await bot.send_message(
            chat_id=telegram_id,
            text=f"{_text('paid', lang)}\n\n{await _booking_summary(booking)}\n{t('wait_us', lang)}{extra}",
            reply_markup=keyboard,
            link_preview_options={"is_disabled": True},
        )
    except Exception:
        logger.exception("Failed to notify user about paid booking %s", booking["order_id"])


async def notify_booking_cancelled(booking: dict) -> None:
    try:
        lang = await db.get_lang(booking["telegram_id"]) or "ru"
        await bot.send_message(
            chat_id=booking["telegram_id"],
            text=f"{_text('cancelled', lang)}\n\n{await _booking_summary(booking)}",
        )
    except Exception:
        logger.exception("Failed to notify user about cancelled booking %s", booking["order_id"])


async def notify_admin_text(text: str) -> None:
    try:
        await bot.send_message(chat_id=config.ADMIN_ID, text=text)
    except Exception:
        logger.exception("Failed to notify admin: %s", text)
