from urllib.parse import urlencode

from config import config

CLICK_PAY_URL = "https://my.click.uz/services/pay"


def build_click_url(order_ref: str, amount_sum: int) -> str:
    params = {
        "service_id": config.CLICK_SERVICE_ID,
        "merchant_id": config.CLICK_MERCHANT_ID,
        "amount": amount_sum,
        "transaction_param": order_ref,
    }
    if config.CLICK_RETURN_URL:
        params["return_url"] = config.CLICK_RETURN_URL
    return f"{CLICK_PAY_URL}?{urlencode(params)}"
