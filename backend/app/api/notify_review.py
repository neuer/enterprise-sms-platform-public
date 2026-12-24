"""沿用 Web 会话与角色依赖的通知审批入口。"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from app.api.auth import ERROR_RESPONSE
from app.api.authorization import ReaderActor
from app.core.audit import audited
from app.core.client_ip import trusted_client_ip
from app.core.query_bounds import PAGE_MAX
from app.notify.admission import Slots, require_active
from app.notify.plan import decode
from app.services.notify.contracts import OrderNumber, invalid
from app.services.notify.review import (
    Group,
    NotifyDecision,
    NotifyReviewItem,
    NotifyReviewPage,
    decide,
    list_orders,
)


class ReviewRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[object, object, Response]]:
        route = super().get_route_handler()
        allowed = {p.alias for p in self.dependant.query_params}

        async def dispatch(request: Request) -> Response:
            slots: Slots = request.app.state.notify_slots
            async with slots.hold("rest_v2"):
                await require_active(request.app.state.settings, "approval")
                if (
                    len(request.headers.getlist("authorization")) != 1
                    or "x-api-key" in request.headers
                ):
                    from app.core.errors import ApiError

                    raise ApiError(401, "UNAUTHORIZED", "需要有效 Web 身份", None)
                params = request.query_params
                if set(params) - allowed or len(params) != len(params.multi_items()):
                    raise invalid()
                if request.method == "POST":
                    if (
                        request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                        != "application/json"
                    ):
                        raise invalid()
                    try:
                        decode(await request.body())
                    except (ValueError, RecursionError, OverflowError):
                        raise invalid() from None
                elif await request.body():
                    raise invalid()
                try:
                    result = await route(request)
                except RequestValidationError:
                    raise invalid() from None
                result.headers["Cache-Control"] = "no-store"
                return result

        return dispatch


router = APIRouter(
    prefix="/api/v2/web/notify-orders",
    route_class=ReviewRoute,
    tags=["通知审批"],
    responses={c: ERROR_RESPONSE for c in (401, 403, 404, 409, 413, 422, 429, 503)},
)


@router.get("")
async def review_orders(
    actor: ReaderActor,
    group: Group = "pending",
    order_no: OrderNumber | None = None,
    page: Annotated[int, Query(ge=1, le=PAGE_MAX)] = 1,
    size: Annotated[int, Query(ge=1, le=50)] = 20,
) -> NotifyReviewPage:
    return await list_orders(actor, group, order_no, page, size)


@router.post("/{order_no}/decision")
@audited("notify.decide")
async def decide_order(
    request: Request, actor: ReaderActor, order_no: OrderNumber, data: NotifyDecision
) -> NotifyReviewItem:
    return await decide(
        actor, order_no, data, request.app.state.settings, ip=trusted_client_ip(request)
    )
