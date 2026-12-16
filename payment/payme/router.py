from fastapi import status
import json
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from database.database import db
from payment.common import PaymentLinkRequest, PaymentLinkResponse, reserve_order
from payment.orders import OrderRef, ORDER_TYPE_BOOKING
from payment.payme import errors
from payment.payme.auth import is_authorized
from payment.payme.dispatcher import dispatch, extract_request_id
from payment.payme.link import build_payme_url

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/payments/payme", tags=["Payme"])


@router.post("/link", response_model=PaymentLinkResponse)
async def create_payme_link(body: PaymentLinkRequest):
    """Ссылка на оплату Payme; сумма берётся из БД."""
    return JSONResponse(content={"status": "Currently unavalible"}, status_code=status.HTTP_503_SERVICE_UNAVAILABLE)
    # order = await reserve_order(body)
    # order_ref = OrderRef(ORDER_TYPE_BOOKING, order["order_id"])
    # return PaymentLinkResponse(url=build_payme_url(str(order_ref), order["amount"], await _payme_lang(body.user_id)))


@router.api_route("", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
async def payme_endpoint(request: Request):
    """JSON-RPC эндпоинт Payme. Ответ всегда HTTP 200."""

    if request.method != "POST":
        return _respond(errors.rpc_error(None, errors.method_not_post()))

    raw_body = await request.body()
    try:
        body = json.loads(raw_body)
    except ValueError:
        body = None
    request_id = extract_request_id(body)

    if not is_authorized(request.headers.get("Authorization")):
        logger.warning("Payme: unauthorized request")
        return _respond(errors.rpc_error(request_id, errors.unauthorized()))
    if body is None:
        return _respond(errors.rpc_error(None, errors.parse_error()))

    logger.info("Payme request: %s", raw_body.decode("utf-8", errors="replace"))
    response = await dispatch(body)
    logger.info("Payme response: %s", response)
    return _respond(response)


def _respond(content: dict) -> JSONResponse:
    return JSONResponse(content=content, status_code=200)


async def _payme_lang(user_id: int) -> str:
    """Payme поддерживает ru/uz/en; кириллический узбекский показываем как uz."""
    lang = await db.get_lang(user_id) or "ru"
    return "uz" if lang.startswith("uz") else lang if lang in ("ru", "en") else "ru"
