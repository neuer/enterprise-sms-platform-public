"""企微自建应用单人文本协议。错误和回执只保留固定枚举及不可逆引用。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from app.channels.invocation import (
    DENIED,
    REJECTED,
    UNKNOWN,
    Invocation,
    Material,
    OutcomeRecord,
    PolicyError,
    Unconfirmed,
)
from app.channels.transport import MockWire, exchange, validate_network
from app.core.sensitive_text import PHONE_IN_METADATA
from app.notify.plan import decode, digest, encode
from app.settings import Settings, read_secret_file

_CREDENTIALS = Path("/run/secrets/channel_wecom_credentials")
_EMPTY_LISTS = ("invaliduser", "invalidparty", "invalidtag", "unlicenseduser")
POST_CHECK = OutcomeRecord("rejected_policy", "POST_CHECK_FAILED")


@dataclass(frozen=True, slots=True, repr=False)
class Account:
    corp: str
    secret: str
    agent: int


def _account(settings: Settings) -> Account:
    raw = decode(read_secret_file(_CREDENTIALS).encode(), 65536)
    if not isinstance(raw, dict):
        raise PolicyError()
    if settings.channel_mock:
        if set(raw) != {"mock"} or raw["mock"] is not True:
            raise PolicyError()
        return Account("synthetic-corp", "synthetic-key", 1)
    if set(raw) - {"bots"} != {"corp_id", "corp_secret", "agent_id"}:
        raise PolicyError()
    corp, secret, agent = raw["corp_id"], raw["corp_secret"], raw["agent_id"]
    if (
        type(agent) is not int
        or not 1 <= agent <= 2147483647
        or not isinstance(corp, str)
        or not re.fullmatch("[A-Za-z0-9_-]{1,64}", corp)
        or not isinstance(secret, str)
        or not re.fullmatch("[A-Za-z0-9_-]{16,512}", secret)
    ):
        raise PolicyError()
    return Account(corp, secret, agent)


def _single(material: Material) -> bool:
    """解封后最后一次本地单收件人复核，拒绝广播符、列表语法及裸手机号。"""
    return (
        re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", material.target) is not None
        and material.target.lower() != "all"
        and not PHONE_IN_METADATA.search(material.target)
        and 0 < len(material.rendered.encode()) <= 2048
        and not PHONE_IN_METADATA.search(material.rendered)
        and not any(ord(c) < 32 and c not in "\n\t" for c in material.rendered)
    )


def _token(data: bytes) -> str:
    obj = decode(data)
    if (
        not isinstance(obj, dict)
        or type(obj.get("errcode")) is not int
        or obj["errcode"] != 0
        or type(obj.get("expires_in")) is not int
        or not 0 < obj["expires_in"] <= 86400
    ):
        raise Unconfirmed()
    token = obj.get("access_token")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~-]{1,2048}", token):
        raise Unconfirmed()
    return token


def _classify(data: bytes, target: str) -> OutcomeRecord:
    obj = decode(data)
    if not isinstance(obj, dict) or type(obj.get("errcode")) is not int:
        return UNKNOWN
    code = obj["errcode"]
    ref = obj.get("msgid")
    if (
        code == 81013
        and not ref
        and set(obj) <= {"errcode", "errmsg", *_EMPTY_LISTS}
        and obj.get("invaliduser", "") in ("", target.lower())
        and all(obj.get(k, "") == "" for k in ("unlicenseduser", "invalidparty", "invalidtag"))
    ):
        return REJECTED
    if code != 0 or any(obj.get(k, "") != "" for k in _EMPTY_LISTS):
        return UNKNOWN
    if ref is not None and (not isinstance(ref, str) or not 1 <= len(ref) <= 512):
        return UNKNOWN
    return OutcomeRecord(
        "accepted_by_provider", "PROVIDER_OK", digest(["wecom_app", ref]) if ref else None
    )


async def deliver(
    settings: Settings, permit: Invocation, material: Material, wire: MockWire | None
) -> OutcomeRecord:
    """只对已确认的单次调用发一次消息。令牌错误、模糊响应和断连均不重发。"""
    try:
        validate_network(settings, wire)
        if permit.channel != "wecom_app" or permit.bucket != "wecom-app-default":
            return DENIED
        if not _single(material):
            return POST_CHECK
        key = _account(settings)
        body = encode(
            {
                "touser": material.target,
                "msgtype": "text",
                "agentid": key.agent,
                "text": {"content": material.rendered},
                "safe": 1,
            }
        )
        access = _token(
            await exchange(
                settings, permit, "token", {"corpid": key.corp, "corpsecret": key.secret}, b"", wire
            )
        )
        raw = await exchange(settings, permit, "application", {"access_token": access}, body, wire)
        return _classify(raw, material.target)
    except PolicyError:
        return DENIED
    except (Unconfirmed, ValueError, OSError, RuntimeError):
        return UNKNOWN
