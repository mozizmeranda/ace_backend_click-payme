import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from payment.click import service
from payment.click.errors import ClickError
from payment.click.link import build_click_url
from payment.click.schemas import ClickRequest, build_response
from payment.common import PaymentLinkRequest, PaymentLinkResponse, reserve_order
from payment.orders import ORDER_TYPE_BOOKING, OrderRef

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/payments/click", tags=["Click"])


@router.post("/link", response_model=PaymentLinkResponse)
async def create_click_link(body: PaymentLinkRequest):
    """Ссылка на оплату Click; сумма берётся из БД."""
    order = await reserve_order(body)
    order_ref = OrderRef(ORDER_TYPE_BOOKING, order["order_id"])
    return PaymentLinkResponse(url=build_click_url(str(order_ref), order["amount"]))


@router.post("/prepare", include_in_schema=False)
async def click_prepare(request: Request):
    return await _handle(request, service.prepare, "prepare")


@router.post("/complete", include_in_schema=False)
async def click_complete(request: Request):
    return await _handle(request, service.complete, "complete")


async def _handle(request: Request, handler, name: str) -> JSONResponse:
    """Click ждёт HTTP 200 + JSON; ошибки обработки возвращаются в поле `error`."""
    fields = await _read_fields(request)
    logger.info("Click %s request: %s", name, _without_signature(fields))
    parsed = ClickRequest.parse(fields)
    try:
        response = await handler(parsed)
    except Exception:
        logger.exception("Click %s: unexpected error", name)
        response = build_response(ClickError.UPDATE_FAILED, parsed)
    logger.info("Click %s response: %s", name, response)
    return JSONResponse(content=response, status_code=200)


async def _read_fields(request: Request) -> dict:
    """Click шлёт форму (application/x-www-form-urlencoded); на всякий случай поддержан и JSON."""
    form = await request.form()
    if form:
        return dict(form)
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _without_signature(fields: dict) -> dict:
    return {key: value for key, value in fields.items() if key != "sign_string"}
