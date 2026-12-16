"""Коды ошибок Payme Merchant API и многоязычные сообщения."""


class PaymeError(Exception):
    def __init__(self, code: int, ru: str, uz: str, en: str, data: str | None = None):
        super().__init__(en)
        self.code = code
        self.message = {"ru": ru, "uz": uz, "en": en}
        self.data = data


def rpc_result(request_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def rpc_error(request_id, error: PaymeError) -> dict:
    body: dict = {"code": error.code, "message": error.message}
    if error.data is not None:
        body["data"] = error.data
    return {"jsonrpc": "2.0", "id": request_id, "error": body}


# --- Общие (JSON-RPC) ---
def method_not_post() -> PaymeError:
    return PaymeError(-32300, "Метод должен быть POST", "Usul POST bo'lishi kerak", "Method must be POST")


def parse_error() -> PaymeError:
    return PaymeError(-32700, "Ошибка разбора JSON", "JSON xatosi", "JSON parse error")


def invalid_request() -> PaymeError:
    return PaymeError(-32600, "Неверный запрос", "Noto'g'ri so'rov", "Invalid request")


def method_not_found(method: str) -> PaymeError:
    return PaymeError(-32601, "Метод не найден", "Metod topilmadi", "Method not found", data=method)


def unauthorized() -> PaymeError:
    return PaymeError(-32504, "Недостаточно привилегий", "Huquqlar yetarli emas", "Insufficient privileges")


def internal_error() -> PaymeError:
    return PaymeError(-32400, "Внутренняя ошибка", "Ichki xato", "Internal error")


# --- Методы ---
def invalid_amount() -> PaymeError:
    return PaymeError(-31001, "Неверная сумма", "Noto'g'ri summa", "Invalid amount")


def transaction_not_found() -> PaymeError:
    return PaymeError(-31003, "Транзакция не найдена", "Tranzaksiya topilmadi", "Transaction not found")


def cannot_cancel() -> PaymeError:
    return PaymeError(
        -31007, "Заказ выполнен. Невозможно отменить транзакцию",
        "Buyurtma bajarilgan. Tranzaksiyani bekor qilib bo'lmaydi", "Order completed. Cannot cancel transaction",
    )


def cannot_perform() -> PaymeError:
    return PaymeError(
        -31008, "Невозможно выполнить операцию", "Operatsiyani bajarib bo'lmaydi", "Unable to perform operation"
    )


def order_not_found() -> PaymeError:
    return PaymeError(-31050, "Заказ не найден", "Buyurtma topilmadi", "Order not found", data="order_id")


def order_unavailable() -> PaymeError:
    return PaymeError(
        -31099, "Заказ недоступен для оплаты", "Buyurtma to'lov uchun mavjud emas",
        "Order is not available for payment", data="order_id",
    )
