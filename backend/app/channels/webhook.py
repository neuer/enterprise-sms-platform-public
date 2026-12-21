"""仅使用部署注册表和通道密文，不复用 v1 回调凭据或其内网白名单。"""

from __future__ import annotations

from app.channels.invocation import (
    UNKNOWN,
    Invocation,
    Material,
    OutcomeRecord,
    PolicyError,
    Unconfirmed,
)
from app.channels.transport import MockWire, webhook
from app.channels.wecom import POST_CHECK
from app.notify.plan import decode, encode
from app.settings import Settings


async def deliver(
    settings: Settings, permit: Invocation, material: Material, wire: MockWire | None, aid: int
) -> OutcomeRecord:
    """正文只交给预审端点。非精确确认与超时均保留未知，绝不触发短信。"""
    try:
        raw = await webhook(
            settings,
            permit,
            aid,
            material.target,
            encode({"version": 1, "text": material.rendered}),
            wire,
        )
    except PolicyError:
        return POST_CHECK
    except Unconfirmed:
        return UNKNOWN
    try:
        result = decode(raw, 65536)
        if isinstance(result, dict) and set(result) == {"accepted"} and result["accepted"] is True:
            return OutcomeRecord("accepted_by_provider", "PROVIDER_OK")
    except (ValueError, UnicodeError):
        pass
    return UNKNOWN
