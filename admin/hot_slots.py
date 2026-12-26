import asyncio
import html
import json
import logging
import re
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from config import config
from database.database import db
from network.client import get_http_client
from telegram_bot.bot_app import bot

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/hot-slots", tags=["Hot Slots & Broadcast"])

_WEEKDAYS_RU = (
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"
)
_MONTHS_RU = (
    "", "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)
_BUTTON_TEXTS = {
    "book": {
        "ru": "🎾 Забронировать",
        "en": "🎾 Book now",
        "uz": "🎾 Band qilish",
        "uz-cyr": "🎾 Банд қилиш",
    },
    "mute": {
        "ru": "🔕 Отключить такие уведомления",
        "en": "🔕 Turn off these notifications",
        "uz": "🔕 Bunday xabarnomalarni o'chirish",
        "uz-cyr": "🔕 Бундай хабарномаларни ўчириш",
    },
}


# ---------- Pydantic-модели ----------

class SetDiscountBody(BaseModel):
    location: str
    booking_date: str  # YYYY-MM-DD
    time_slots: List[str] = Field(..., min_length=1)
    discount_price: int = Field(..., gt=0)
    telegram_id: Optional[int] = None


class DeleteDiscountBody(BaseModel):
    location: str
    booking_date: str  # YYYY-MM-DD
    time_slots: List[str] = Field(..., min_length=1)
    telegram_id: Optional[int] = None


class GenerateHotSlotsBody(BaseModel):
    location: str
    booking_date: str  # YYYY-MM-DD
    time_slots: List[str] = Field(..., min_length=1)
    discount_price: Optional[int] = Field(default=None, gt=0)
    trainer_note: Optional[str] = None
    telegram_id: Optional[int] = None


class BroadcastHotSlotsBody(BaseModel):
    location: str
    texts: Dict[str, str]
    booking_date: Optional[str] = None
    time_slots: Optional[List[str]] = None
    discount_price: Optional[int] = Field(default=None, gt=0)
    telegram_id: Optional[int] = None


# ---------- Хелперы ----------

async def _require_access(location: str, header_tg_id: Optional[int], body_tg_id: Optional[int]) -> int:
    tg_id = header_tg_id or body_tg_id
    if not tg_id:
        raise HTTPException(status_code=401, detail="Missing telegram_id")
    if not await db.has_hot_slot_admin_access(tg_id, location, config.ADMIN_ID):
        raise HTTPException(status_code=403, detail="Access denied: trainer or admin role required")
    return tg_id


def _parse_date(date_str: str) -> date:
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid booking_date format, expected YYYY-MM-DD")


def _season_ru(month: int) -> str:
    if month in (12, 1, 2):
        return "зима"
    if month in (3, 4, 5):
        return "весна"
    if month in (6, 7, 8):
        return "лето"
    return "осень"


def _day_context(target_date: date) -> dict:
    today = date.today()
    if target_date == today:
        relative = "сегодня"
    elif target_date == today + timedelta(days=1):
        relative = "завтра"
    else:
        relative = "обычный предстоящий день (не сегодня и не завтра)"

    weekday_idx = target_date.weekday()
    return {
        "relative": relative,
        "date_formatted": f"{target_date.day} {_MONTHS_RU[target_date.month]} {target_date.year}",
        "weekday": _WEEKDAYS_RU[weekday_idx],
        "is_weekend": weekday_idx >= 5,
        "season": _season_ru(target_date.month),
    }


def _build_gemini_prompt(
    court_name: str,
    target_date: date,
    slot_lines: List[str],
    trainer_note: Optional[str],
) -> str:
    ctx = _day_context(target_date)
    day_type = "выходной день" if ctx["is_weekend"] else "будний день"
    note_block = (
        f"- Повод / акция (органично вплети смысл в текст, НЕ пиши фразы вроде «Заметка от тренера:»): {trainer_note.strip()}"
        if trainer_note and trainer_note.strip()
        else "- Особый повод: нет"
    )

    return f"""Ты — креативный маркетолог элитного крытого теннисного клуба Ace Club в Ташкенте.
Твоя задача — написать живое, цепляющее, продающее сообщение для Telegram-рассылки о свободных («горящих») слотах на корт, чтобы клиенты захотели сразу нажать кнопку и забронировать время.

Избегай скучных шаблонов вроде «Свободен слот на такое-то время» и канцелярских фраз вроде «ваша выгода». Используй фантазию, эмоции, уместные эмодзи (🎾🔥⚡❄️☀️), обыгрывай контекст:
- если это выходной день — предложи отлично провести уикенд с ракеткой;
- учитывай время года ({ctx["season"]}): например, зимой на улице прохладно, а у нас в Ace Club тепло, сухо и комфортный крытый корт;
- если есть скидка — сделай акцент на размере скидки (например, «скидка 100 000 сум») и ограниченности предложения (горящее окно!).

Данные для сообщения:
- Клуб: Ace Club
- Корт / локация внутри клуба: {court_name}
- Дата: {ctx["date_formatted"]} ({target_date.isoformat()})
- День недели: {ctx["weekday"]} ({day_type})
- Когда это: {ctx["relative"]} (если "сегодня" или "завтра" — обязательно явно напиши «сегодня» или «завтра» вместе с датой и днём недели; если обычный день — просто укажи дату и день недели)
- Слоты и цены:
{chr(10).join(slot_lines)}
{note_block}

Требования к ответу:
1. Верни СТРОГО валидный JSON-объект ровно с 4 ключами: "ru", "en", "uz", "uz-cyr".
2. Все 4 текста должны передавать абсолютно один и тот же смысл, цифры, цены, дату, день недели и повод/акцию (если указаны), но звучать естественно на каждом языке:
   - "ru" — русский;
   - "en" — английский;
   - "uz" — узбекский (латиница);
   - "uz-cyr" — узбекский (кириллица).
3. В каждом тексте обязательно должны быть: дата, день недели, название корта, время слота(ов), цена (если есть скидка — старая и новая цена).
4. Длина каждого текста — примерно 3–6 коротких абзацев, удобно читается в Telegram.
5. Форматирование — ТОЛЬКО Telegram HTML: <b>жирный</b>, <s>зачёркнутая старая цена</s>, <i>курсив</i>. ЗАПРЕЩЕНО использовать Markdown (**, __, ~~, ###) и HTML-теги вроде <br> или <p>."""


async def _call_gemini(prompt: str) -> Dict[str, str]:
    if not config.GEMINI_API_KEY:
        raise HTTPException(status_code=503, detail="GEMINI_API_KEY is not configured")

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{config.GEMINI_MODEL}:generateContent?key={config.GEMINI_API_KEY}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.9,
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "OBJECT",
                "properties": {
                    "ru": {"type": "STRING"},
                    "en": {"type": "STRING"},
                    "uz": {"type": "STRING"},
                    "uz-cyr": {"type": "STRING"},
                },
                "required": ["ru", "en", "uz", "uz-cyr"],
            },
        },
    }
    client = get_http_client()
    response = await client.post(url, json=payload, timeout=45.0)
    if response.status_code != 200:
        logger.error("Gemini API error %s: %s", response.status_code, response.text)
        raise HTTPException(status_code=502, detail="Ошибка генерации текста через Gemini API")

    data = response.json()
    try:
        raw_text = data["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(raw_text)
    except (KeyError, IndexError, ValueError) as exc:
        logger.exception("Failed to parse Gemini response: %s", data)
        raise HTTPException(status_code=502, detail=f"Некорректный ответ Gemini API: {exc}")

    return {
        "ru": _to_telegram_html(str(parsed.get("ru", "")).strip()),
        "en": _to_telegram_html(str(parsed.get("en", "")).strip()),
        "uz": _to_telegram_html(str(parsed.get("uz", "")).strip()),
        "uz-cyr": _to_telegram_html(str(parsed.get("uz-cyr") or parsed.get("uz_cyr") or "").strip()),
    }


_TG_TAG_RE = re.compile(r"<(/?)(b|strong|i|em|u|ins|s|strike|del|code|pre|tg-spoiler)>", re.IGNORECASE)
_MD_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
_MD_STRIKE_RE = re.compile(r"~~(.+?)~~", re.DOTALL)
_MD_HEADING_RE = re.compile(r"^#{1,6}\s+", re.MULTILINE)


def _to_telegram_html(text: str) -> str:
    """Готовит текст к Telegram parse_mode='HTML': переводит **bold**/~~strike~~ и экранирует лишние <>&."""
    text = _MD_HEADING_RE.sub("", text)
    text = _MD_BOLD_RE.sub(r"<b>\1</b>", text)
    text = _MD_STRIKE_RE.sub(r"<s>\1</s>", text)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)

    tokens: List[str] = []

    def _keep_tag(match: re.Match) -> str:
        tokens.append(f"<{match.group(1)}{match.group(2).lower()}>")
        return f"\x00TG{len(tokens) - 1}\x00"

    protected = _TG_TAG_RE.sub(_keep_tag, text)
    escaped = html.escape(protected, quote=False)
    for idx, tag in enumerate(tokens):
        escaped = escaped.replace(f"\x00TG{idx}\x00", tag)
    return escaped


def _hot_slot_keyboard(lang: str) -> InlineKeyboardMarkup:
    norm_lang = lang if lang in _BUTTON_TEXTS["book"] else "ru"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=_BUTTON_TEXTS["book"][norm_lang], web_app=WebAppInfo(url=config.MINI_APP_URL))],
        [InlineKeyboardButton(text=_BUTTON_TEXTS["mute"][norm_lang], callback_data="hot_notify_off")],
    ])


def _pick_text(texts: Dict[str, str], lang: Optional[str]) -> str:
    norm = "uz-cyr" if lang == "uz_cyr" else (lang or "ru")
    return (
        texts.get(norm)
        or (texts.get("uz_cyr") if norm == "uz-cyr" else None)
        or texts.get("ru")
        or next((v for v in texts.values() if v), "")
    )


async def _send_with_html_fallback(user_id: int, text: str, kb: InlineKeyboardMarkup) -> None:
    formatted = _to_telegram_html(text)
    try:
        await bot.send_message(chat_id=user_id, text=formatted, reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest:
        plain = _TG_TAG_RE.sub("", formatted)
        await bot.send_message(chat_id=user_id, text=plain, reply_markup=kb)


async def _run_broadcast(texts: Dict[str, str], initiator_id: int) -> None:
    subscribers = await db.get_hot_slot_subscribers()
    sent = 0
    failed = 0
    for user_id, lang in subscribers:
        text = _pick_text(texts, lang)
        if not text:
            continue
        kb = _hot_slot_keyboard(lang or "ru")
        try:
            await _send_with_html_fallback(user_id, text, kb)
            sent += 1
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 0.5)
            try:
                await _send_with_html_fallback(user_id, text, kb)
                sent += 1
            except Exception:
                failed += 1
        except TelegramForbiddenError:
            failed += 1
        except Exception as exc:
            logger.warning("Broadcast send failed for user %s: %s", user_id, exc)
            failed += 1
        await asyncio.sleep(0.05)

    report = f"📢 Рассылка горячих слотов завершена.\n✅ Доставлено: {sent}\n❌ Не доставлено: {failed}"
    for target in {initiator_id, config.ADMIN_ID} - {0}:
        try:
            await bot.send_message(chat_id=target, text=report)
        except Exception:
            logger.warning("Failed to send broadcast report to %s", target)


# ---------- Эндпоинты ----------

@router.post("/discount")
async def set_hot_slot_discount(
    body: SetDiscountBody,
    x_telegram_id: Optional[int] = Header(default=None, alias="X-Telegram-Id"),
):
    """Ставит скидочную цену на конкретный слот (или несколько слотов) выбранного дня."""
    tg_id = await _require_access(body.location, x_telegram_id, body.telegram_id)
    _parse_date(body.booking_date)

    occupied = await db.get_occupied_slots_from_list(body.location, body.booking_date, body.time_slots)
    if occupied:
        raise HTTPException(
            status_code=409,
            detail=f"Слоты уже заняты: {', '.join(occupied)}",
        )

    res = await db.set_slot_discounts(body.location, body.booking_date, body.time_slots, body.discount_price, tg_id)
    if not res["ok"]:
        raise HTTPException(status_code=400, detail=res["error"])
    return {"status": "ok", "discounts": res["discounts"]}


@router.delete("/discount")
async def delete_hot_slot_discount(
    body: DeleteDiscountBody,
    x_telegram_id: Optional[int] = Header(default=None, alias="X-Telegram-Id"),
):
    """Удаляет скидку на указанные слоты выбранного дня."""
    await _require_access(body.location, x_telegram_id, body.telegram_id)
    _parse_date(body.booking_date)
    deleted = await db.delete_slot_discounts(body.location, body.booking_date, body.time_slots)
    return {"status": "ok", "deleted": deleted}


@router.get("/discounts")
async def list_hot_slot_discounts(
    location: str,
    booking_date: Optional[str] = None,
    x_telegram_id: Optional[int] = Header(default=None, alias="X-Telegram-Id"),
):
    """Возвращает активные скидки для локации (и опционально конкретной даты)."""
    await _require_access(location, x_telegram_id, None)
    if booking_date:
        _parse_date(booking_date)
    return {"discounts": await db.get_slot_discounts(location, booking_date)}


@router.post("/generate")
async def generate_hot_slot_texts(
    body: GenerateHotSlotsBody,
    x_telegram_id: Optional[int] = Header(default=None, alias="X-Telegram-Id"),
):
    """Генерирует через Gemini API 4 одинаковых по смыслу продающих текста (ru, en, uz, uz-cyr)."""
    await _require_access(body.location, x_telegram_id, body.telegram_id)
    target_date = _parse_date(body.booking_date)

    occupied = await db.get_occupied_slots_from_list(body.location, body.booking_date, body.time_slots)
    if occupied:
        raise HTTPException(status_code=409, detail=f"Слоты уже заняты: {', '.join(occupied)}")

    price_items = await db.get_effective_prices_bulk(body.location, body.booking_date, body.time_slots)
    if len(price_items) != len(body.time_slots):
        raise HTTPException(status_code=400, detail="Для некоторых выбранных слотов не задана базовая цена")

    slot_lines: List[str] = []
    for item in price_items:
        orig = item["original_price"]
        disc = body.discount_price if body.discount_price is not None else item["discount_price"]
        if disc is not None and disc < orig:
            saving = orig - disc
            slot_lines.append(
                f"  • {item['time_slot']}: обычная цена {orig:,} сум, новая цена {disc:,} сум (скидка {saving:,} сум)".replace(",", " ")
            )
        else:
            slot_lines.append(f"  • {item['time_slot']}: {orig:,} сум".replace(",", " "))

    calendar = await db.get_calendar(body.location)
    court_name = calendar["name"] if calendar else f"Корт {body.location}"
    prompt = _build_gemini_prompt(court_name, target_date, slot_lines, body.trainer_note)
    texts = await _call_gemini(prompt)

    return {
        "texts": texts,
        "meta": {
            "location": body.location,
            "court_name": court_name,
            "booking_date": body.booking_date,
            "time_slots": body.time_slots,
            "prices": price_items,
        },
    }


@router.post("/broadcast")
async def broadcast_hot_slots(
    body: BroadcastHotSlotsBody,
    x_telegram_id: Optional[int] = Header(default=None, alias="X-Telegram-Id"),
):
    """Запускает фоновую рассылку подтверждённых текстов всем подписанным пользователям."""
    tg_id = await _require_access(body.location, x_telegram_id, body.telegram_id)

    if not any(v.strip() for v in body.texts.values()):
        raise HTTPException(status_code=400, detail="Тексты рассылки не могут быть пустыми")

    if body.discount_price is not None and body.booking_date and body.time_slots:
        _parse_date(body.booking_date)
        res = await db.set_slot_discounts(
            body.location, body.booking_date, body.time_slots, body.discount_price, tg_id
        )
        if not res["ok"]:
            raise HTTPException(status_code=400, detail=res["error"])

    subscribers = await db.get_hot_slot_subscribers()
    asyncio.create_task(_run_broadcast(body.texts, tg_id))
    return {"status": "started", "subscribers_count": len(subscribers)}
