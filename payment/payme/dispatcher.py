import logging

from payment.payme import errors, service
from payment.payme.errors import PaymeError

logger = logging.getLogger(__name__)

_HANDLERS = {
    "CheckPerformTransaction": service.check_perform_transaction,
    "CreateTransaction": service.create_transaction,
    "PerformTransaction": service.perform_transaction,
    "CancelTransaction": service.cancel_transaction,
    "CheckTransaction": service.check_transaction,
    "GetStatement": service.get_statement,
}


def extract_request_id(body: object):
    return body.get("id") if isinstance(body, dict) else None


async def dispatch(body: object) -> dict:
    """JSON-RPC запрос -> JSON-RPC ответ (всегда словарь; ошибки превращаются в `error`)."""
    request_id = extract_request_id(body)
    try:
        if not isinstance(body, dict) or request_id is None:
            raise errors.invalid_request()
        method, params = body.get("method"), body.get("params")
        if not isinstance(method, str) or not isinstance(params, dict):
            raise errors.invalid_request()

        handler = _HANDLERS.get(method)
        if handler is None:
            raise errors.method_not_found(method)
        return errors.rpc_result(request_id, await handler(params))
    except PaymeError as exc:
        return errors.rpc_error(request_id, exc)
    except Exception:
        logger.exception("Payme: unexpected error, body=%s", body)
        return errors.rpc_error(request_id, errors.internal_error())
