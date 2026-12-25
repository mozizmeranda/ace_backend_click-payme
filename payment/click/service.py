"""
Бизнес-слой Click SHOP API: проверка запроса/подписи, вызов атомарного метода БД,
перевод его результата в ответ Click, уведомления и отмена платежа (reversal).
"""
import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import Enum

import httpx

from config import config
from database.database import db
from payment import notifications, orders
from payment.click import merchant_api
from payment.click.errors import ClickError
from payment.click.schemas import ClickRequest, build_response
from payment.click.signature import is_valid_sign

logger = logging.getLogger(__name__)

ACTION_PREPARE = 0
ACTION_COMPLETE = 1

_PREPARE_ERRORS = {
    "cancelled": ClickError.TRANSACTION_CANCELLED,
    "already_paid": ClickError.ALREADY_PAID,
    "order_not_found": ClickError.ORDER_NOT_FOUND,
    "bad_amount": ClickError.INCORRECT_AMOUNT,
}
_COMPLETE_ERRORS = {
    "not_found": ClickError.TRANSACTION_NOT_FOUND,
    "cancelled": ClickError.TRANSACTION_CANCELLED,
    "already_paid": ClickError.ALREADY_PAID,
    "bad_amount": ClickError.INCORRECT_AMOUNT,
}


def _validate(request: ClickRequest | None, action: int) -> ClickError | None:
    """Проверки без обращения к БД: поля, action, service_id, подпись."""
    if request is None:
        logger.warning("Click action=%s: missing or invalid required fields", action)
        return ClickError.BAD_REQUEST
    if request.action != action:
        logger.warning("Click action mismatch: expected=%s got=%s", action, request.action)
        return ClickError.ACTION_NOT_FOUND
    if str(request.service_id) != config.CLICK_SERVICE_ID:
        logger.warning("Click service_id mismatch: expected=%r got=%r", config.CLICK_SERVICE_ID, request.service_id)
        return ClickError.BAD_REQUEST
    if action == ACTION_COMPLETE and request.merchant_prepare_id is None:
        logger.warning("Click complete: missing merchant_prepare_id")
        return ClickError.BAD_REQUEST
    if not is_valid_sign(request):
        return ClickError.SIGN_CHECK_FAILED
    return None


def _parse_amount(raw: str) -> Decimal | None:
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None


async def prepare(request: ClickRequest | None) -> dict:
    error = _validate(request, ACTION_PREPARE)
    if error:
        return build_response(error, request)

    order_ref = orders.parse_order_ref(request.merchant_trans_id)
    if order_ref is None:
        logger.warning("Click prepare: invalid merchant_trans_id=%r", request.merchant_trans_id)
        return build_response(ClickError.ORDER_NOT_FOUND, request)
    amount = _parse_amount(request.amount)
    if amount is None:
        return build_response(ClickError.BAD_REQUEST, request)

    outcome = await db.click_prepare(
        request.click_trans_id, request.click_paydoc_id, order_ref.order_type, order_ref.order_id,
        amount, now_ms=orders.now_ms(),
    )
    if outcome["result"] != "ok":
        return build_response(_PREPARE_ERRORS[outcome["result"]], request)
    return build_response(ClickError.SUCCESS, request, merchant_prepare_id=outcome["payment_id"])


async def complete(request: ClickRequest | None) -> dict:
    error = _validate(request, ACTION_COMPLETE)
    if error:
        return build_response(error, request)

    order_ref = orders.parse_order_ref(request.merchant_trans_id)
    amount = _parse_amount(request.amount)
    if order_ref is None or amount is None:
        return build_response(ClickError.BAD_REQUEST, request)

    outcome = await db.click_complete(
        request.merchant_prepare_id, request.click_trans_id, order_ref.order_type, order_ref.order_id,
        amount, request.error, request.error_note, request.click_paydoc_id, now_ms=orders.now_ms(),
    )
    if outcome["result"] != "ok":
        return build_response(_COMPLETE_ERRORS[outcome["result"]], request)

    await notifications.notify_booking_paid(outcome["booking"])
    return build_response(ClickError.SUCCESS, request, merchant_confirm_id=request.merchant_prepare_id)


# ---------- Отмена оплаченной брони (Merchant API reversal) ----------

class ReversalStatus(str, Enum):
    REVERSED = "reversed"
    REFUSED = "refused"                    # Click отказал — деньги вернуть вручную
    UNKNOWN = "unknown"                    # результат неизвестен — проверить в кабинете Click
    NOTHING_TO_CANCEL = "nothing_to_cancel"


@dataclass(frozen=True)
class ReversalResult:
    status: ReversalStatus
    message: str = ""


async def cancel_click_payment(order_id: str, reason: str) -> ReversalResult:
    """
    Возврат денег и отмена брони, оплаченной через Click: completed -> reversing -> reversed.
    Три атомарных шага в БД; HTTP-запрос к Click выполняется между ними, вне транзакции.
    Двойной вызов безопасен: второй не найдёт платёж в состоянии completed.
    """
    payment = await db.click_begin_reversal(orders.ORDER_TYPE_BOOKING, order_id, reason)
    if payment is None:
        return ReversalResult(ReversalStatus.NOTHING_TO_CANCEL, "Нет завершённого платежа Click по заказу")

    try:
        response = await merchant_api.reverse_payment(payment["click_paydoc_id"])
        error_code, error_note = int(response["error_code"]), str(response.get("error_note", ""))
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        return await _reversal_unknown(order_id, payment["id"], f"{type(exc).__name__}: {exc}")

    if error_code == 0:
        return await _finish_reversal(order_id, payment["id"])
    if error_code < 0:
        await db.click_revert_reversal(payment["id"], f"{error_code}: {error_note}")
        await notifications.notify_admin_text(
            f"Click отказал в отмене платежа по заказу {order_id}: {error_code} {error_note}. "
            "Бронь не изменена — верните деньги вручную."
        )
        return ReversalResult(ReversalStatus.REFUSED, f"{error_code}: {error_note}")
    return await _reversal_unknown(order_id, payment["id"], f"Unexpected error_code: {error_code}")


async def _finish_reversal(order_id: str, payment_id: int) -> ReversalResult:
    try:
        booking = await db.click_finish_reversal(payment_id, order_id, orders.now_ms())
    except Exception:
        await notifications.notify_admin_text(
            f"Click принял отмену по заказу {order_id}, но сохранить результат не удалось. "
            "Платёж остаётся в состоянии reversing — разберите вручную."
        )
        return ReversalResult(ReversalStatus.UNKNOWN, "Не удалось сохранить результат отмены")

    if booking:
        await notifications.notify_booking_cancelled(booking)
    return ReversalResult(ReversalStatus.REVERSED)


async def _reversal_unknown(order_id: str, payment_id: int, error: str) -> ReversalResult:
    """Результат отмены неизвестен: остаётся `reversing`, автоматически не повторяем."""
    logger.error("Click reversal result unknown: order=%s error=%s", order_id, error)
    await db.click_note_reversal_error(payment_id, error)
    await notifications.notify_admin_text(
        f"Результат отмены платежа Click по заказу {order_id} неизвестен ({error}). "
        "Проверьте платёж в кабинете merchant.click.uz и вызовите разбор вручную."
    )
    return ReversalResult(ReversalStatus.UNKNOWN, error)


async def resolve_stuck_reversal(order_id: str, was_reversed: bool) -> bool:
    """
    Админ-разбор платежа в состоянии reversing по данным кабинета Click:
    was_reversed=True -> reversed + отмена брони, False -> обратно в completed.
    Возвращает False, если платежа в reversing нет.
    """
    outcome = await db.click_resolve_reversing(orders.ORDER_TYPE_BOOKING, order_id, was_reversed, orders.now_ms())
    if outcome["booking"]:
        await notifications.notify_booking_cancelled(outcome["booking"])
    return outcome["found"]
