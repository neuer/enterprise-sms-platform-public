"""D132 的五份工具定义、十份封闭 Schema 与完整响应字节预算。"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from jsonschema import Draft202012Validator, FormatChecker

from app.core.auth.notify import Scope
from app.notify.plan import encode

VERSION = "2026-07-28"
NS = "io.modelcontextprotocol/"
CAPABILITIES = "notify_discover_capabilities"
TEMPLATES = "notify_search_templates"
PREVIEW = "notify_preview_send"
SEND = "notify_send"
DIAGNOSE = "notify_diagnose_order"
SCOPES: dict[str, Scope] = {
    CAPABILITIES: "discover",
    TEMPLATES: "templates",
    PREVIEW: "preview",
    SEND: "send",
    DIAGNOSE: "query",
}
LIMIT = 7900
TOOLS: dict[str, dict[str, object]] = json.loads(
    Path(__file__).with_name("tools.json").read_text("utf-8")
)
FMT = FormatChecker()


@FMT.checks("date-time")
def _date(value: object) -> bool:
    if not isinstance(value, str):
        return True
    try:
        return bool(
            re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)", value)
            and datetime.fromisoformat(value).tzinfo
        )
    except ValueError:
        return False


def _validators() -> dict[tuple[str, str], Draft202012Validator]:
    if set(TOOLS) != set(SCOPES):
        raise ValueError("unexpected tool")
    checks = {}
    for name, spec in TOOLS.items():
        for side in ("input", "output"):
            schema = spec[side + "Schema"]
            if not isinstance(schema, dict):
                raise ValueError("schema")
            Draft202012Validator.check_schema(schema)
            checks[name, side] = Draft202012Validator(schema, format_checker=FMT)
    return checks


CHECKS = _validators()


class Answer(NamedTuple):
    values: dict[str, object]
    error: bool = False


def failure(code: str) -> Answer:
    return Answer(
        dict(error_code=code, allowed_action="STOP", remaining_attempts=0, next_tool=None), True
    )


def valid(name: str, side: str, body: object) -> bool:
    return CHECKS[name, side].is_valid(body)


def result(rid: str | int, answer: Answer) -> bytes:
    content = answer.values
    return encode(
        {
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "resultType": "complete",
                "isError": answer.error,
                "structuredContent": content,
                "content": [{"type": "text", "text": encode(content).decode()}],
            },
        }
    )


def fits(rid: str | int, name: str, answer: Answer) -> bool:
    return valid(name, "output", answer.values) and len(result(rid, answer)) <= LIMIT


def preflight(rid: str | int) -> bool:
    """写入前验证含最大单号、版本、截止和查询动作的响应可以原样返回。"""
    example = Answer(
        dict(
            accepted=True,
            acceptance_state="persisted",
            order_no="a" * 32,
            overall_status="pending_approval",
            state_version=2**53 - 1,
            error_code=None,
            allowed_action="LOOKUP_ONLY",
            retry_after_s=900,
            deadline_at="2099-12-31T23:59:59.999999+08:00",
            remaining_attempts=3,
            next_tool=DIAGNOSE,
        )
    )
    return fits(rid, SEND, example)


def bounded(rid: str | int, name: str, answer: Answer) -> bytes:
    """终检不读时钟。已提交响应按固定字段投影，始终保留订单和当前预算。"""
    if name == SEND and answer.values.get("accepted") is True:
        fields = (
            "accepted",
            "acceptance_state",
            "order_no",
            "overall_status",
            "state_version",
            "error_code",
            "allowed_action",
            "retry_after_s",
            "deadline_at",
            "remaining_attempts",
            "next_tool",
        )
        answer = Answer({key: answer.values[key] for key in fields})
    if not valid(name, "output", answer.values):
        answer = failure("UNAVAILABLE")
    body = result(rid, answer)
    if len(body) > LIMIT:
        return result(rid, failure("RESPONSE_BUDGET"))
    return body
