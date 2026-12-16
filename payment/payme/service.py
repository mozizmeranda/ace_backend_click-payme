"""
Бизнес-слой методов Payme Merchant API: разбор параметров, вызов атомарного метода БД,
перевод его результата в ответ/ошибку Payme и уведомления (только после commit внутри БД-метода).
"""
from database.database import db
from payment import notifications, orders
from payment.orders import OrderRef
from payment.payme import errors

TRANSACTION_TIMEOUT_MS = 43_200_000  # 12 часов
REASON_TIMEOUT = 4


# ---------- Разбор параметров ----------

def _parse_int(params: dict, key: str) -> int:
    value = params.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise errors.invalid_request()
    return value


def _parse_account(params: dict) -> tuple[OrderRef, dict]:
    account = params.get("account")
    if not isinstance(account, dict):
        raise errors.invalid_request()
    ref = orders.parse_order_ref(account.get("order_id"))
    if ref is None:
        raise errors.order_not_found()
    return ref, account


def _parse_payme_id(params: dict) -> str:
    payme_id = params.get("id")
    if not isinstance(payme_id, str) or not payme_id:
        raise errors.invalid_request()
    return payme_id


_ORDER_ERRORS = {
    "not_found": errors.order_not_found,
    "unavailable": errors.order_unavailable,
    "bad_amount": errors.invalid_amount,
    "cannot_perform": errors.cannot_perform,
}


def _raise_for(result: str) -> None:
    if result != "ok":
        raise _ORDER_ERRORS[result]()


# ---------- Методы ----------

async def check_perform_transaction(params: dict) -> dict:
    ref, _ = _parse_account(params)
    result = await db.payme_check_perform(ref.order_type, ref.order_id, _parse_int(params, "amount"))
    _raise_for(result)
    return {"allow": True}


async def create_transaction(params: dict) -> dict:
    payme_id = _parse_payme_id(params)
    payme_time = _parse_int(params, "time")
    ref, account = _parse_account(params)
    amount = _parse_int(params, "amount")

    outcome = await db.payme_create_transaction(
        payme_id, payme_time, ref.order_type, ref.order_id, account, amount,
        now_ms=orders.now_ms(), timeout_ms=TRANSACTION_TIMEOUT_MS, timeout_reason=REASON_TIMEOUT,
    )
    _raise_for(outcome["result"])
    tx = outcome["tx"]
    return {"create_time": tx["create_time"], "transaction": str(tx["id"]), "state": tx["state"]}


async def perform_transaction(params: dict) -> dict:
    outcome = await db.payme_perform_transaction(
        _parse_payme_id(params), now_ms=orders.now_ms(),
        timeout_ms=TRANSACTION_TIMEOUT_MS, failure_reason=REASON_TIMEOUT,
    )
    if outcome["result"] == "not_found":
        raise errors.transaction_not_found()
    _raise_for(outcome["result"])

    if outcome["booking"]:
        await notifications.notify_booking_paid(outcome["booking"])
    tx = outcome["tx"]
    return {"transaction": str(tx["id"]), "perform_time": tx["perform_time"], "state": tx["state"]}


async def cancel_transaction(params: dict) -> dict:
    reason = params.get("reason")
    reason = reason if isinstance(reason, int) and not isinstance(reason, bool) else None
    outcome = await db.payme_cancel_transaction(_parse_payme_id(params), reason, orders.now_ms())
    if outcome["result"] == "not_found":
        raise errors.transaction_not_found()
    if outcome["result"] == "cannot_cancel":
        raise errors.cannot_cancel()

    booking = outcome["booking"]
    if booking:
        await notifications.notify_booking_cancelled(booking)
        await notifications.notify_admin_text(
            f"Payme: возврат по брони {booking['order_id']} (reason={reason}), бронь отменена."
        )
    tx = outcome["tx"]
    return {"transaction": str(tx["id"]), "cancel_time": tx["cancel_time"], "state": tx["state"]}


async def check_transaction(params: dict) -> dict:
    tx = await db.payme_get_transaction(_parse_payme_id(params))
    if tx is None:
        raise errors.transaction_not_found()
    return {
        "create_time": tx["create_time"],
        "perform_time": tx["perform_time"],
        "cancel_time": tx["cancel_time"],
        "transaction": str(tx["id"]),
        "state": tx["state"],
        "reason": tx["reason"],
    }


async def get_statement(params: dict) -> dict:
    transactions = await db.payme_get_statement(_parse_int(params, "from"), _parse_int(params, "to"))
    return {
        "transactions": [
            {
                "id": tx["payme_id"],
                "time": tx["payme_time"],
                "amount": tx["amount"],
                "account": tx["account"],
                "create_time": tx["create_time"],
                "perform_time": tx["perform_time"],
                "cancel_time": tx["cancel_time"],
                "transaction": str(tx["id"]),
                "state": tx["state"],
                "reason": tx["reason"],
                "receivers": None,
            }
            for tx in transactions
        ]
    }
