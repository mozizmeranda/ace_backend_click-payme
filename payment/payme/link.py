import base64

from config import config

_TIYIN_IN_SUM = 100


def sum_to_tiyin(amount_sum: int) -> int:
    return amount_sum * _TIYIN_IN_SUM


def build_payme_url(order_ref: str, amount_sum: int, lang: str = "ru") -> str:
    """Ссылка на оплату (GET-метод Payme): {checkout}/{base64(параметры)}. Сумма — в тийинах."""
    params = [
        f"m={config.PAYME_MERCHANT_ID}",
        f"ac.order_id={order_ref}",
        f"a={sum_to_tiyin(amount_sum)}",
        f"l={lang}",
    ]
    if config.PAYME_RETURN_URL:
        params.append(f"c={config.PAYME_RETURN_URL}")  # не должен содержать ';'
    encoded = base64.b64encode(";".join(params).encode("utf-8")).decode("ascii")
    return f"{config.PAYME_CHECKOUT_URL.rstrip('/')}/{encoded}"
