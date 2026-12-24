"""青鸾签名域的受限 JSON。编码前拒绝歧义，禁止把未知字段并入授权。"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import NoReturn

PLAN_FIELDS = frozenset(
    [
        "v",
        "aud",
        "issuer",
        "app_id",
        "principal_id",
        "credential_id",
        "owner_auth_generation",
        "policy_id",
        "policy_version",
        "intent_id",
        "purpose",
        "copilot",
        "initiator_id",
        "category",
        "lane",
        "mode",
        "ordered_channels",
        "allow_sms",
        "max_sms_segments",
        "expires_at",
        "otp_expires_at",
        "incident_ref",
        "fallback_if",
        "recipients",
        "content",
    ]
)
CHANNELS = frozenset(("wecom_app", "wecom_bot", "email", "webhook", "sms"))
MAX_SAFE = 2**53 - 1


def _invalid(_: str) -> NoReturn:
    raise ValueError("unsupported number")


def _key(s: str) -> str:
    value = unicodedata.normalize("NFC", s)
    value.encode("utf-8", "strict")
    return value


def _pairs(entries: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in entries:
        name = _key(key)
        if name in result:
            raise ValueError("duplicate field")
        result[name] = value
    return {k: result[k] for k in sorted(result, key=lambda s: s.encode("utf-16-be"))}


def normalized(value: object, depth: int = 0) -> object:
    """按 UTF-16 码元排序，只允许可精确表示的整数及合法 Unicode。"""
    if depth > 32:
        raise ValueError("maximum nesting")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return _key(value)
    if isinstance(value, int) and abs(value) <= MAX_SAFE:
        return value
    if isinstance(value, list):
        return [normalized(v, depth + 1) for v in value]
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return _pairs([(k, normalized(v, depth + 1)) for k, v in value.items()])
    raise ValueError("unsupported value")


def decode(raw: bytes, limit: int = 65536) -> object:
    if len(raw) > limit:
        raise ValueError("message size")
    try:
        return normalized(
            json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=_pairs,
                parse_float=_invalid,
                parse_constant=_invalid,
            )
        )
    except RecursionError as exc:
        raise ValueError("maximum nesting") from exc


def encode(value: object) -> bytes:
    return json.dumps(
        normalized(value), ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()


def digest(value: object) -> str:
    return hashlib.sha256(encode(value)).hexdigest()


def require_mode(kind: str, copilot: bool, mode: str) -> None:
    """凭据类型只能由可信身份提供，在解包模型输入前验证授权方式。"""
    if kind not in ("standard_service", "ai_agent") or mode not in (
        "service_direct",
        "host_intent_token",
    ):
        raise ValueError("unknown principal or authorization")
    if (copilot or kind == "ai_agent") and mode != "host_intent_token":
        raise ValueError("host signature required")


def plan_digest(plan: dict[str, object]) -> str:
    """计算完整计划承诺。摘要只是验签输入，不能产生发送权限。"""
    if set(plan) != PLAN_FIELDS or type(plan["v"]) is not int or plan["v"] != 1:
        raise ValueError("plan fields")
    if plan["aud"] != "qingluan-v2" or not re.fullmatch(r"[1-9][0-9]*", str(plan["app_id"])):
        raise ValueError("plan identity")
    channels = plan["ordered_channels"]
    if (
        not isinstance(channels, list)
        or not channels
        or not all(isinstance(t, str) and t in CHANNELS for t in channels)
        or len(set(channels)) != len(channels)
    ):
        raise ValueError("plan channels")
    return digest(plan)
