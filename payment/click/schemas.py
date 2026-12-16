from dataclasses import dataclass
from typing import Mapping

from payment.click.errors import ERROR_NOTES, ClickError

_REQUIRED_FIELDS = (
    "click_trans_id", "service_id", "click_paydoc_id", "merchant_trans_id",
    "amount", "action", "error", "sign_time", "sign_string",
)


@dataclass(frozen=True)
class ClickRequest:
    """Входящий запрос Prepare/Complete. `raw` хранит строки как пришли — они нужны для подписи."""
    raw: Mapping[str, str]
    click_trans_id: int
    service_id: int
    click_paydoc_id: int
    merchant_trans_id: str
    amount: str
    action: int
    error: int
    error_note: str
    merchant_prepare_id: int | None

    @classmethod
    def parse(cls, form: Mapping[str, object]) -> "ClickRequest | None":
        """None — не хватает полей или они неверного типа (ответ -8)."""
        raw = {key: str(value) for key, value in form.items() if value is not None}
        if any(not raw.get(field) and raw.get(field) != "0" for field in _REQUIRED_FIELDS):
            return None
        try:
            prepare_id = raw.get("merchant_prepare_id")
            return cls(
                raw=raw,
                click_trans_id=int(raw["click_trans_id"]),
                service_id=int(raw["service_id"]),
                click_paydoc_id=int(raw["click_paydoc_id"]),
                merchant_trans_id=raw["merchant_trans_id"],
                amount=raw["amount"],
                action=int(raw["action"]),
                error=int(raw["error"]),
                error_note=raw.get("error_note", ""),
                merchant_prepare_id=int(prepare_id) if prepare_id else None,
            )
        except ValueError:
            return None


def build_response(error: ClickError, request: ClickRequest | None = None, **extra) -> dict:
    """Ответ Click: всегда с click_trans_id и merchant_trans_id, если они пришли."""
    response: dict = {}
    if request is not None:
        response["click_trans_id"] = request.click_trans_id
        response["merchant_trans_id"] = request.merchant_trans_id
    response.update(extra)
    response["error"] = int(error)
    response["error_note"] = ERROR_NOTES[error]
    return response
