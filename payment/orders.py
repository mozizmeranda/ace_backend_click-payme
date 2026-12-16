"""Общие типы и хелперы заказов для платёжных систем (без обращения к БД — SQL живёт в database.py)."""
import re
import time
from dataclasses import dataclass

ORDER_TYPE_BOOKING = "booking"
_ORDER_REF_RE = re.compile(r"^(booking)_([0-9A-Za-z]{1,32})$")


@dataclass(frozen=True)
class OrderRef:
    """Идентификатор заказа во внешних системах: `booking_<temporary_order_id>`."""
    order_type: str
    order_id: str

    def __str__(self) -> str:
        return f"{self.order_type}_{self.order_id}"


def parse_order_ref(raw: object) -> OrderRef | None:
    match = _ORDER_REF_RE.match(raw) if isinstance(raw, str) else None
    return OrderRef(match.group(1), match.group(2)) if match else None


def now_ms() -> int:
    return int(time.time() * 1000)
