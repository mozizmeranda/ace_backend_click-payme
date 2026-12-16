import base64
import binascii
import hmac

from config import config


def is_authorized(header: str | None) -> bool:
    """Basic-авторизация Payme: логин строго `Paycom`, пароль — ключ кассы (сравнение за постоянное время)."""
    if not config.PAYME_KEY or not header or not header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(header[6:], validate=True)
    except (binascii.Error, ValueError):
        return False
    login, separator, key = decoded.partition(b":")
    return (
        bool(separator)
        and hmac.compare_digest(login, b"Paycom")
        and hmac.compare_digest(key, config.PAYME_KEY.encode("utf-8"))
    )
