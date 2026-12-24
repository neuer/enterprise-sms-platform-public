"""机器人固定目标。别名只用于入站授权，始终按预登记的底层账号取密钥。"""

from __future__ import annotations

import re

from app.channels.invocation import (
    DENIED,
    UNKNOWN,
    Invocation,
    Material,
    OutcomeRecord,
    PolicyError,
    Unconfirmed,
)
from app.channels.transport import MockWire, exchange, validate_network
from app.channels.wecom import _CREDENTIALS, POST_CHECK
from app.core.sensitive_text import PHONE_IN_METADATA
from app.notify.plan import decode, encode
from app.settings import Settings, read_secret_file

_ACCOUNT = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_PREFIX = "wecom-bot-"


def bucket(account: str) -> str:
    if not _ACCOUNT.fullmatch(account) or PHONE_IN_METADATA.search(account):
        raise PolicyError()
    return _PREFIX + account


def _credential(settings: Settings, account: str) -> str:
    raw = decode(read_secret_file(_CREDENTIALS).encode(), 65536)
    if settings.channel_mock:
        if not isinstance(raw, dict) or set(raw) != {"mock"} or raw["mock"] is not True:
            raise PolicyError()
        return "synthetic-robot-" + account
    if not isinstance(raw, dict) or not isinstance(raw.get("bots"), dict):
        raise PolicyError()
    tokens = raw["bots"]
    if not 1 <= len(tokens) <= 100 or account not in tokens:
        raise PolicyError()
    seen: set[str] = set()
    for name, secret in tokens.items():
        bucket(name)
        if (
            not isinstance(secret, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", secret)
            or secret.casefold() in seen
        ):
            raise PolicyError()
        seen.add(secret.casefold())
    return str(tokens[account])


async def deliver(
    settings: Settings, permit: Invocation, material: Material, wire: MockWire | None
) -> OutcomeRecord:
    """不接受外部 URL、广播和联系人列表。所有模糊回复保留未知。"""
    try:
        validate_network(settings, wire)
        if permit.channel != "wecom_bot" or permit.bucket != bucket(material.target):
            return DENIED
        content = material.rendered
        if (
            not 0 < len(content.encode()) <= 2048
            or PHONE_IN_METADATA.search(content)
            or any(ord(c) < 32 and c not in "\n\t" for c in content)
            or re.search(r"@(?:all|所有人)", content, re.I)
        ):
            return POST_CHECK
        key = _credential(settings, material.target)
        raw = await exchange(
            settings,
            permit,
            "robot",
            {"key": key},
            encode({"msgtype": "text", "text": {"content": content}}),
            wire,
        )
        reply = decode(raw)
        if (
            isinstance(reply, dict)
            and type(reply.get("errcode")) is int
            and reply["errcode"] == 0
            and set(reply) <= {"errcode", "errmsg"}
            and isinstance(reply.get("errmsg", ""), str)
        ):
            return OutcomeRecord("accepted_by_provider", "PROVIDER_OK")
        return UNKNOWN
    except PolicyError:
        return DENIED
    except (Unconfirmed, ValueError, OSError, RuntimeError):
        return UNKNOWN
