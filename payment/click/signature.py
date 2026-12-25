import hashlib
import hmac
import logging

from config import config
from payment.click.schemas import ClickRequest

logger = logging.getLogger(__name__)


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
        logger.warning("Click sign check failed: CLICK_SECRET_KEY is empty")
        return False

    raw = request.raw
    logger.warning("CLICK RAW: %r", {k: v for k, v in request.raw.items() if k != "sign_string"})
    logger.warning("SECRET: len=%d, has_spaces=%s", len(secret), secret != secret.strip())
    parts = [raw["click_trans_id"], raw["service_id"], secret, raw["merchant_trans_id"]]
    if request.action == 1:
        parts.append(raw.get("merchant_prepare_id", ""))
    parts += [raw["amount"], raw["action"], raw["sign_time"]]

    expected = _md5(*parts)
    received = raw["sign_string"].lower()
    if not hmac.compare_digest(expected, received):
        masked = parts[:2] + [f"<secret len={len(secret)}>"] + parts[3:]
        logger.warning(
            "Click sign mismatch: expected=%s received=%s parts=%s",
            expected, received, masked,
        )
        return False
    return True
