"""五工具只做协议映射，受理、授权、查单和渲染使用通知网关的业务服务。"""

from __future__ import annotations

from app.core.auth.notify import Subject
from app.core.errors import ApiError
from app.mcp.actions import Capture, diagnose, refused
from app.mcp.catalog import catalog
from app.mcp.wire import (
    CAPABILITIES,
    DIAGNOSE,
    PREVIEW,
    SCOPES,
    SEND,
    TEMPLATES,
    Answer,
    failure,
    preflight,
)
from app.notify.admission import Slots
from app.services.notify import orders
from app.services.notify.contracts import NotifyPreview, NotifySend
from app.settings import Settings


async def call(
    rid: str | int,
    actor: Subject,
    name: str,
    args: dict[str, object],
    settings: Settings,
    slots: Slots,
) -> Answer:
    """写操作先保证最小成功包可返回，再进入受理事务。"""
    actor.require(SCOPES[name])
    if name in (CAPABILITIES, TEMPLATES):
        return await catalog(rid, actor, name, args, settings)
    if name == DIAGNOSE:
        return await diagnose(rid, actor, args)
    if name == PREVIEW:
        estimate = await orders.preview(
            actor, NotifyPreview.model_validate(args), settings=settings
        )
        return Answer(dict(estimate.model_dump(), error_code=None))
    if name != SEND:
        return failure("INVALID_INPUT")
    if not preflight(rid):
        return failure("RESPONSE_BUDGET")
    data = NotifySend.model_validate(args)
    capture = Capture(actor, data.biz_id)
    try:
        await orders.send(actor, data, settings=settings, slots=slots, observe=capture.record)
    except ApiError as err:
        return await refused(actor, data, err)
    if capture.accepted is None:
        raise RuntimeError("missing receipt")
    return capture.accepted
