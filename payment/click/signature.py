import hashlib
import hmac

from config import config
from payment.click.schemas import ClickRequest


def _md5(*parts: str) -> str:
    return hashlib.md5("".join(parts).encode("utf-8")).hexdigest()


def is_valid_sign(request: ClickRequest) -> bool:
    """
    Prepare : md5(click_trans_id + service_id + SECRET + merchant_trans_id + amount + action + sign_time)
    Complete: md5(click_trans_id + service_id + SECRET + merchant_trans_id + merchant_prepare_id + amount + action + sign_time)
    Значения берутся ровно так, как пришли (строки), без приведения типов.
    """
    secret = config.CLICK_SECRET_KEY
    if not secret:
        return False

    raw = request.raw
    parts = [raw["click_trans_id"], raw["service_id"], secret, raw["merchant_trans_id"]]
    if request.action == 1:
        parts.append(raw.get("merchant_prepare_id", ""))
    parts += [raw["amount"], raw["action"], raw["sign_time"]]
    return hmac.compare_digest(_md5(*parts), raw["sign_string"].lower())
