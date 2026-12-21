"""顶层 HTTP 协议、原始超限反例和动作顺序。"""

from __future__ import annotations

import base64
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from app.core.auth.notify import issue_key
from app.core.errors import ApiError
from app.mcp import transport, wire
from app.mcp.actions import action
from app.mcp.catalog import Page, shrink
from app.mcp.wire import CAPABILITIES, DIAGNOSE, NS, PREVIEW, SEND, TEMPLATES, VERSION, Answer
from app.notify.admission import Slots
from app.notify.plan import encode


def message(
    method: str = "tools/call",
    name: str = CAPABILITIES,
    args: dict[str, Any] | None = None,
    rid: Any = 1,
    version: str = VERSION,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "_meta": {
            NS + "protocolVersion": version,
            NS + "clientInfo": {"name": "local", "version": "1"},
            NS + "clientCapabilities": {},
        }
    }
    if method == "tools/call":
        params.update(name=name, arguments={} if args is None else args)
    return {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}


def headers(
    key: str, method: str = "tools/call", name: str = CAPABILITIES, version: str = VERSION
) -> dict[str, str]:
    h = {
        "host": "mock.invalid",
        "authorization": "Bearer " + key,
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        "mcp-method": method,
        "mcp-protocol-version": version,
    }
    if method == "tools/call":
        h["mcp-name"] = name
    return h


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    file = tmp_path / "cursor"
    file.touch(mode=0o600)
    file.write_bytes(base64.b64encode(os.urandom(32)))
    monkeypatch.setattr("app.mcp.catalog._KEY", file)
    return SimpleNamespace(
        app=SimpleNamespace(app_id=4),
        credential_id=uuid4(),
        principal_id=uuid4(),
        credential_version=1,
        policy_id=uuid4(),
        policy_version=3,
        generation=5,
        require=lambda _: None,
    )


@pytest.fixture
async def client(configured: SimpleNamespace, monkeypatch: pytest.MonkeyPatch):
    from starlette.responses import Response

    settings = SimpleNamespace(
        notify_mcp_hosts="mock.invalid", notify_mcp_origins="https://mock.invalid"
    )
    monkeypatch.setattr(transport, "require_active", AsyncMock())
    monkeypatch.setattr(transport, "authenticate_bearer", AsyncMock(return_value=configured))
    entry = transport.gateway_for(Response(b"v1-ok"), settings, Slots())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=entry), base_url="http://mock.invalid"
    ) as c:
        yield c


@pytest.mark.parametrize("url", ["/mcp/", "/mcp/nested", "/mcp?a=1", "/%6dcp", "/mcp%2f", "/mcpv2"])
async def test_exact_path(client: httpx.AsyncClient, url: str) -> None:
    resp = await client.post(url)
    assert resp.status_code == 404
    assert (await client.get("/api/v1/health")).content == b"v1-ok"


async def test_protocol_head_and_budget(client: httpx.AsyncClient) -> None:
    key = issue_key("standard_service")
    for method in ("server/discover", "tools/list", "ping", "invalid"):
        res = await client.post("/mcp", headers=headers(key, method), json=message(method))
        assert res.headers["cache-control"] == "no-store"
        if method == "invalid":
            assert res.status_code == 404 and res.json()["error"]["code"] == -32601
            continue
        assert res.status_code == 200
        if method == "tools/list":
            tools = res.json()["result"]["tools"]
            assert len(tools) == 5 and len(wire.CHECKS) == 10
            assert [x["name"] for x in tools] == [CAPABILITIES, TEMPLATES, PREVIEW, SEND, DIAGNOSE]
            assert all(any("\u4e00" <= c <= "\u9fff" for c in t["description"]) for t in tools)
            assert len(res.content) == 31143
    assert (await client.get("/mcp")).headers["allow"] == "POST"
    assert (await client.post("/mcp")).headers["www-authenticate"] == "Bearer"
    h = headers(key)
    for field, value, status in [
        ("host", "mock.invalid.evil", 403),
        ("origin", "null", 403),
        ("origin", "https://else.invalid", 403),
        ("authorization", "Bearer legacy", 401),
        ("x-api-key", key, 401),
        ("content-type", "text/plain", 415),
        ("content-encoding", "gzip", 415),
        ("accept", "application/json", 406),
        ("accept", "application/json,text/event-stream;Q=0", 406),
        ("accept", "*/*", 406),
        ("mcp-name", "other", 400),
        ("mcp-method", "ping", 400),
        ("mcp-protocol-version", "2025-02-01", 400),
    ]:
        resp = await client.post("/mcp", headers=h | {field: value}, json=message())
        assert resp.status_code == status
        if status == 400:
            assert resp.json()["error"]["code"] == -32020
    duplicate = list(h.items()) + [("Authorization", "Bearer " + key)]
    resp = await client.post("/mcp", headers=duplicate, json=message())
    assert resp.status_code == 400 and resp.json()["error"]["code"] == -32020

    async def chunked():
        yield b"x" * 65536
        yield b"x"

    assert (await client.post("/mcp", headers=h, content=chunked())).status_code == 413
    exactly = await client.post("/mcp", headers=h, content=b"x" * 65536)
    assert exactly.status_code == 400 and exactly.json()["error"]["code"] == -32700


async def test_rpc_status(client: httpx.AsyncClient) -> None:
    key = issue_key("ai_agent")
    for method, body, name, version, code in [
        ("tools/call", message(version="2026-01-01"), CAPABILITIES, "2026-01-01", -32022),
        ("tools/call", message(name="other"), "other", VERSION, -32602),
        ("tools/call", message(rid="a" * 99), CAPABILITIES, VERSION, -32600),
        ("tools/call", [message()], CAPABILITIES, VERSION, -32600),
        ("tools/call", message(rid="1" + "2" * 10), CAPABILITIES, VERSION, -32600),
        ("tools/call", message(rid="fake@mail.invalid"), CAPABILITIES, VERSION, -32600),
        ("tools/call", message(rid=True), CAPABILITIES, VERSION, -32600),
        ("tools/call", message() | {"params": {}}, CAPABILITIES, VERSION, -32020),
    ]:
        res = await client.post("/mcp", headers=headers(key, method, name, version), json=body)
        assert res.status_code == 400 and res.json()["error"]["code"] == code
    for malformed in (b'{"a":1,"a":2}', b'{"n":1.0}', b'"\xff"', b"[" * 18 + b"]" * 18):
        res = await client.post("/mcp", headers=headers(key), content=malformed)
        assert res.status_code == 400 and res.json()["error"]["code"] == -32700
    for tool in wire.TOOLS:
        res = await client.post(
            "/mcp",
            headers=headers(key, name=tool),
            json=message(name=tool, args={"untrusted": "privatefixture"}),
        )
        assert res.status_code == 200 and res.json()["result"]["isError"]
        assert "privatefixture" not in res.text and key not in res.text
        assert wire.valid(tool, "output", res.json()["result"]["structuredContent"])


def fixture(index: int) -> dict[str, object]:
    return dict(
        template_kind="group_v2",
        template_id=index,
        version=1,
        category="notice",
        channels=["wecom_app"],
        content_digest="d" * 64,
        variables=[
            dict(name="field", var_type="string", allowed_source="host_injected", max_bytes=64)
        ],
        synthetic_example={"field": "x" * 41},
    )


def test_7937_and_shrink(configured: SimpleNamespace) -> None:
    rows = [(str(i), fixture(i)) for i in range(1, 11)]
    unsafe = Answer(dict(items=[v for _, v in rows], truncated=False, next_cursor=None))
    rid = "A" * 98
    assert wire.valid(TEMPLATES, "output", unsafe.values) and len(encode(rid)) == 100
    assert len(wire.result(rid, unsafe)) == 7937
    now = datetime.now(UTC)
    page = Page.read(configured, TEMPLATES, {}, now)
    safe = shrink(rid, TEMPLATES, page, {}, "items", rows, 10)
    assert not safe.error and safe.values["truncated"] and len(wire.result(rid, safe)) <= 7900
    token = str(safe.values["next_cursor"])
    second = Page.read(configured, TEMPLATES, {"cursor": token}, now)
    following = shrink(rid, TEMPLATES, second, {}, "items", rows[int(second.after) :], 10)
    assert safe.values["items"] + following.values["items"] == unsafe.values["items"]
    assert not following.values["truncated"] and following.values["next_cursor"] is None
    for name, actor, when, params in [
        (DIAGNOSE, configured, now, dict(cursor=token)),
        (TEMPLATES, configured, now, dict(cursor=token, limit=5)),
        (TEMPLATES, configured, now + timedelta(minutes=15), dict(cursor=token)),
        (TEMPLATES, configured, now, dict(cursor=token + "A")),
    ]:
        with pytest.raises((ApiError, ValueError)):
            Page.read(actor, name, params, when)
    last = Page.read(configured, TEMPLATES, {"cursor": second.following("11")}, now)
    with pytest.raises(ApiError):
        last.following("12")
    # 第三页后即使库里还有记录，也不允许签发第四页或返回无游标的 truncated=true。
    capped = shrink(rid, TEMPLATES, last, {}, "items", rows[:2], 1)
    assert not capped.error and capped.values["items"] == [rows[0][1]]
    assert capped.values["truncated"] is False and capped.values["next_cursor"] is None
    assert wire.valid(TEMPLATES, "output", capped.values)

    configured.generation += 1
    with pytest.raises(ApiError):
        Page.read(configured, TEMPLATES, {"cursor": token}, now)
    large = fixture(1) | {"synthetic_example": {"long" + str(i): "中" * 64 for i in range(16)}}
    huge = Answer(dict(items=[large], truncated=False, next_cursor=None))
    assert wire.valid(TEMPLATES, "output", huge.values)
    if len(wire.result(rid, huge)) <= 7900:
        large["synthetic_example"] = {"long" + str(i): "🟡" * 64 for i in range(16)}
    assert wire.valid(TEMPLATES, "output", huge.values) and len(wire.result(rid, huge)) > 7900
    assert shrink(rid, TEMPLATES, page, {}, "items", [("1", large)], 1) == wire.failure(
        "RESPONSE_BUDGET"
    )


@pytest.mark.parametrize(
    "state,acceptance,used,when,expected",
    [
        ("completed_unknown", "persisted", 0, True, "STOP_ESCALATE"),
        ("unknown_terminal", "persisted", 1, False, "STOP_ESCALATE"),
        (None, "unknown", 3, True, "STOP_ESCALATE"),
        (None, "unknown", 1, False, "STOP_ESCALATE"),
        ("delivered", "persisted", 1, True, "STOP"),
        ("rejected", "persisted", 1, True, "STOP"),
        ("pending_approval", "persisted", 0, True, "WAIT_HUMAN"),
        ("dispatching", "persisted", 1, True, "LOOKUP_ONLY"),
        ("queued", "persisted", 3, True, "STOP"),
        (None, "unknown", 0, True, "LOOKUP_ONLY"),
        (None, "none", 0, False, "RETRY_SAME"),
    ],
)
def test_action_order(state, acceptance, used, when, expected):
    assert action(state, acceptance, used, open_lookup=when, correction="RETRY_SAME") == expected
    assert action(None, "none", 0, open_lookup=False, correction="FIX_INPUT") == "FIX_INPUT"
    assert action(None, "none", 0, open_lookup=False) == "STOP"


def test_committed_order_survives_serialization() -> None:
    assert wire.preflight("a" * 98)
    receipt = dict(
        accepted=True,
        acceptance_state="persisted",
        order_no="a" * 32,
        overall_status="queued",
        state_version=3,
        error_code=None,
        allowed_action="LOOKUP_ONLY",
        retry_after_s=5,
        deadline_at="2001-02-01T00:00:00+08:00",
        remaining_attempts=2,
        next_tool=DIAGNOSE,
    )
    raw = wire.bounded("x" * 98, SEND, Answer(receipt | {"ignore": "x" * 8192}))
    assert len(raw) <= 7900 and json.loads(raw)["result"]["structuredContent"] == receipt
