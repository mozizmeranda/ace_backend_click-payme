"""Единственный используемый метод Merchant API Click — отмена платежа (reversal)."""
import hashlib
import time

from config import config
from network.client import get_http_client

REVERSAL_URL = "https://api.click.uz/v2/merchant/payment/reversal/{service_id}/{payment_id}"
REQUEST_TIMEOUT_SECONDS = 20


def _auth_header() -> str:
    timestamp = str(int(time.time()))
    digest = hashlib.sha1((timestamp + config.CLICK_SECRET_KEY).encode("utf-8")).hexdigest()
    return f"{config.CLICK_MERCHANT_USER_ID}:{digest}:{timestamp}"


async def reverse_payment(payment_id: int) -> dict:
    """Бросает httpx.HTTPError / ValueError при сетевой ошибке, не-200 или невалидном JSON —
    результат отмены тогда неизвестен."""
    url = REVERSAL_URL.format(service_id=config.CLICK_SERVICE_ID, payment_id=payment_id)
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Auth": _auth_header(),
    }
    response = await get_http_client().delete(url, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()
    return response.json()
