"""青鸾通知 REST 边界。只挂载到显式启用的进程。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Coroutine
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response, Security
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.security import APIKeyHeader
from sqlalchemy.exc import SQLAlchemyError

from app.api.auth import ERROR_RESPONSE
from app.core.audit import audited
from app.core.auth.notify import Scope, Subject, authenticate
from app.core.errors import ApiError
from app.notify.admission import Slots, require_active
from app.notify.plan import decode
from app.services.notify import orders
from app.services.notify.contracts import (
    NotifyCapabilities,
    NotifyEstimate,
    NotifyGrants,
    NotifyPreview,
    NotifyReceipt,
    NotifySend,
    OrderNumber,
    Reference,
    invalid,
)

scheme = APIKeyHeader(name="X-Api-Key", scheme_name="NotifyApiKey", auto_error=False)


def require_notification(scope: Scope) -> Callable[..., Awaitable[Subject]]:
    async def required(request: Request, _: Annotated[str | None, Security(scheme)]) -> Subject:
        return await authenticate(request, "rest", scope)

    required.__name__ = "notify_require_" + scope
    return required


class NotifyRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[object, object, Response]]:
        route = super().get_route_handler()
        allowed = {p.alias for p in self.dependant.query_params}

        async def dispatch(request: Request) -> Response:
            slots: Slots = request.app.state.notify_slots
            async with slots.hold("rest_v2"):
                await require_active(request.app.state.settings, "rest_v2")
                params = request.query_params
                if set(params) - allowed or len(params.multi_items()) != len(params):
                    raise invalid()
                if request.method == "POST":
                    types = request.headers.getlist("content-type")
                    if (
                        len(types) != 1
                        or types[0].split(";", 1)[0].strip().lower() != "application/json"
                    ):
                        raise ApiError(415, "INVALID_PARAM", "仅接受 JSON", None)
                    try:
                        decode(await request.body())
                    except (ValueError, RecursionError, OverflowError):
                        raise invalid() from None
                elif await request.body():
                    raise invalid()
                try:
                    response = await route(request)
                except RequestValidationError:
                    raise invalid() from None
                except (OSError, SQLAlchemyError, TimeoutError):
                    raise orders.unavailable() from None
                response.headers["Cache-Control"] = "no-store"
                return response

        return dispatch


router = APIRouter(
    prefix="/api/v2/notify",
    tags=["通知网关"],
    route_class=NotifyRoute,
    responses={c: ERROR_RESPONSE for c in (400, 401, 403, 404, 409, 413, 415, 422, 429, 503)},
)


@router.get("/capabilities")
async def get_notify_capabilities(
    request: Request,
    actor: Annotated[Subject, Depends(require_notification("discover"))],
) -> NotifyCapabilities:
    return await orders.capabilities(actor, settings=request.app.state.settings)


@router.get("/templates")
async def list_notify_templates(
    request: Request,
    actor: Annotated[Subject, Depends(require_notification("templates"))],
    limit: Annotated[int, Query(ge=1, le=10)] = 10,
    offset: Annotated[int, Query(ge=0, le=10000)] = 0,
) -> NotifyGrants:
    return await orders.templates(actor, limit, offset, settings=request.app.state.settings)


@router.post("/preview")
@audited("notify.preview")
async def preview_notification(
    request: Request,
    data: NotifyPreview,
    actor: Annotated[Subject, Depends(require_notification("preview"))],
) -> NotifyEstimate:
    return await orders.preview(actor, data, settings=request.app.state.settings)


@router.post("/messages")
@audited("notify.send")
async def create_notification(
    request: Request,
    data: NotifySend,
    actor: Annotated[Subject, Depends(require_notification("send"))],
) -> NotifyReceipt:
    return await orders.send(
        actor, data, settings=request.app.state.settings, slots=request.app.state.notify_slots
    )


@router.get("/messages/{order_no}")
async def get_notify_order(
    order_no: OrderNumber,
    actor: Annotated[Subject, Depends(require_notification("query"))],
) -> NotifyReceipt:
    return await orders.query(actor, order_no=order_no)


@router.get("/messages")
async def find_notify_order(
    biz_id: Reference,
    actor: Annotated[Subject, Depends(require_notification("query"))],
) -> NotifyReceipt:
    return await orders.query(actor, biz_id=biz_id)
