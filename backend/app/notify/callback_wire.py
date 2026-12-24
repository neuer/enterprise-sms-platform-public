"""七字段结果回调。域、配置版本和密钥版本全部参加签名。"""

from __future__ import annotations

import hmac
import re
from collections.abc import Mapping
from datetime import datetime
from uuid import UUID

from app.notify.plan import encode as canonical

FIELDS = frozenset(
    {
        "task_id",
        "order_id",
        "event_kind",
        "result_version",
        "overall_status",
        "reason_code",
        "created_at",
    }
)
FINAL = frozenset(
    {
        "delivered",
        "accepted_by_provider",
        "partial_delivered",
        "failed",
        "rejected",
        "cancelled",
        "expired",
        "completed_unknown",
    }
)
REASONS = frozenset(
    {
        "FILTERED",
        "BLACKLISTED",
        "FREQUENCY_LIMIT",
        "QUOTA_EXCEEDED",
        "POLICY_DENIED",
        "POST_CHECK_FAILED",
        "DELIVERY_FAILED",
        "RESULT_UNKNOWN",
        "CANCELLED",
        "EXPIRED",
        "APPROVAL_REJECTED",
        "PROVIDER_NOT_ACCEPTED",
        "LOCAL_STALL",
    }
)


def version(value: object) -> int:
    if type(value) is not int or not 1 <= value <= 9007199254740991:
        raise ValueError("invalid callback version")
    return value


def encode(ticket: Mapping[str, object], key: bytes) -> tuple[bytes, dict[str, str]]:
    """只接受由受限函数生成的规范结果，不传递调用方携带的扩展字段。"""
    body = ticket.get("body")
    if (
        ticket.get("decision") != "invoke"
        or not isinstance(body, dict)
        or set(body) != FIELDS
        or type(key) is not bytes
        or len(key) < 32
    ):
        raise ValueError("invalid callback")
    for name in ("task_id", "order_id"):
        item = body[name]
        if not isinstance(item, str) or str(UUID(item)) != item or not UUID(item).int:
            raise ValueError("invalid callback ID")
    cv = version(ticket.get("config_version"))
    kv = version(ticket.get("callback_key_version"))
    rev = version(body["result_version"])
    if body["event_kind"] != ("order.finished" if rev == 1 else "order.late_corrected"):
        raise ValueError("invalid callback event")
    reason = body["reason_code"]
    status = body["overall_status"]
    if (
        not isinstance(status, str)
        or status not in FINAL
        or reason is not None
        and (not isinstance(reason, str) or reason not in REASONS)
    ):
        raise ValueError("invalid callback result")
    if (status in ("accepted_by_provider", "delivered")) != (reason is None):
        raise ValueError("missing or extraneous callback reason")
    instant = body["created_at"]
    if not isinstance(instant, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z", instant
    ):
        raise ValueError("invalid callback timestamp")
    datetime.fromisoformat(instant)
    raw = canonical(body)
    prefix = f"qingluan/callback/v1\n{body['task_id']}\n{cv}\n{kv}\n".encode("ascii")
    return raw, {
        "Content-Type": "application/json",
        "X-Notify-Task": body["task_id"],
        "X-Notify-Config": str(cv),
        "X-Notify-Key": str(kv),
        "X-Notify-Signature": hmac.digest(key, prefix + raw, "sha256").hex(),
    }
