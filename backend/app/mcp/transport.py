"""顶层精确路由。原生应用保留全部中间件与生命周期，协议层不处理浏览器会话。"""

from __future__ import annotations

import re

from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.auth.notify import Subject, authenticate_bearer, raw_credential
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.core.errors import ApiError
from app.core.request_limits import RequestBodyTooLarge, read_notify_body
from app.core.sensitive_text import PHONE_IN_METADATA
from app.mcp.business import call
from app.mcp.wire import NS, SCOPES, TOOLS, VERSION, bounded, failure, valid
from app.notify.admission import Slots, require_active
from app.notify.plan import decode, encode
from app.settings import Settings

_MESSAGES = {
    -32020: "HeaderMismatch",
    -32022: "Unsupported protocol version",
    -32601: "Method not found",
    -32602: "Invalid params",
    -32700: "Parse error",
    -32600: "Invalid Request",
    -32603: "Internal error",
}
_SINGLE = {
    "host",
    "origin",
    "authorization",
    "x-api-key",
    "mcp-method",
    "mcp-name",
    "mcp-protocol-version",
    "content-type",
    "content-length",
    "accept",
}


def _reply(status: int, body: bytes = b"") -> Response:
    headers = {"Cache-Control": "no-store"}
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    if status == 405:
        headers["Allow"] = "POST"
    return Response(body, status, headers=headers, media_type="application/json")


def _rpc(code: int, rid: str | int | None = None, data: object = None) -> Response:
    error: dict[str, object] = {"code": code, "message": _MESSAGES[code]}
    if data is not None:
        error["data"] = data
    return _reply(404 if code == -32601 else 400, encode(dict(jsonrpc="2.0", id=rid, error=error)))


def _accept(value: str) -> bool:
    """两种媒体类型都要显式接受，排除 q=0 和歧义参数。"""
    found = set()
    for item in value.lower().split(","):
        media, *params = (s.strip() for s in item.split(";"))
        weights = [p.split("=", 1)[1].strip() for p in params if re.match(r"q\s*=", p)]
        if not weights or (
            len(weights) == 1
            and re.fullmatch(r"(0(\.\d{0,3})?|1(\.0{0,3})?)", weights[0])
            and float(weights[0]) > 0
        ):
            found.add(media)
    return {"application/json", "text/event-stream"} <= found


def _shallow(value: object, level: int = 0) -> bool:
    if level > 16:
        return False
    if isinstance(value, dict):
        return all(_shallow(v, level + 1) for v in value.values())
    if isinstance(value, list):
        return all(_shallow(v, level + 1) for v in value)
    return True


async def _handle(
    body: bytes, h: dict[str, str], actor: Subject, settings: Settings, slots: Slots
) -> Response:
    try:
        msg = decode(body)
        if not _shallow(msg):
            raise ValueError("nested")
    except (ValueError, OverflowError):
        return _rpc(-32700)
    if (
        not isinstance(msg, dict)
        or set(msg) != {"jsonrpc", "id", "method", "params"}
        or msg["jsonrpc"] != "2.0"
        or type(msg["id"]) not in (int, str)
        or len(encode(msg["id"])) > 100
        or not isinstance(msg["method"], str)
        or not isinstance(msg["params"], dict)
    ):
        return _rpc(-32600)
    rid = msg["id"]
    if PHONE_IN_METADATA.search(str(rid)) or re.search(r"@|ql2_(?:agt|svc)_", str(rid), re.I):
        return _rpc(-32600)
    content = msg["params"].get("arguments")
    if isinstance(content, dict):
        spec = content.get("content_spec")
        if isinstance(spec, dict) and isinstance(spec.get("variables"), dict):
            otp = spec["variables"].get("otp_code")
            if isinstance(otp, str) and otp and otp in str(rid):
                return _rpc(-32600)
    method = msg["method"]
    params = msg["params"]
    name = params.get("name")
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        return _rpc(-32020, rid)
    version = meta.get(NS + "protocolVersion")
    ref = params.get("uri") if method == "resources/read" else name
    if (
        not method
        or h.get("mcp-method") != method
        or not isinstance(version, str)
        or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", version)
        or h.get("mcp-protocol-version") != version
        or method in ("tools/call", "resources/read", "prompts/get")
        and (not ref or h.get("mcp-name") != ref)
        or method not in ("tools/call", "resources/read", "prompts/get")
        and "mcp-name" in h
    ):
        return _rpc(-32020, rid)
    if version != VERSION:
        return _rpc(-32022, rid, dict(requested=version, supported=[VERSION]))
    ci = meta.get(NS + "clientInfo")
    if (
        not isinstance(ci, dict)
        or not all(isinstance(ci.get(k), str) and ci[k] for k in ("name", "version"))
        or not isinstance(meta.get(NS + "clientCapabilities"), dict)
    ):
        return _rpc(-32602, rid)
    info: dict[str, object] = {"resultType": "complete"}
    if method == "server/discover":
        info.update(
            supportedVersions=[VERSION],
            capabilities={"tools": {}},
            _meta={NS + "serverInfo": dict(name="qingluan", version="2.0.0-d132")},
        )
    elif method == "tools/list":
        info["tools"] = [dict(spec, name=k) for k, spec in TOOLS.items()]
    elif method == "tools/call":
        args = params.get("arguments", {})
        if (
            not isinstance(name, str)
            or name not in TOOLS
            or not isinstance(args, dict)
            or set(params) - {"_meta", "arguments", "name"}
        ):
            return _rpc(-32602, rid)
        try:
            actor.require(SCOPES[name])
            if args.get("include_health") is True:
                actor.require("capabilities:health")
            answer = (
                await call(rid, actor, name, args, settings, slots)
                if valid(name, "input", args)
                else failure("INVALID_INPUT")
            )
        except ApiError as err:
            answer = failure(
                "POLICY_DENIED"
                if err.status_code == 403
                else "UNAVAILABLE"
                if err.status_code >= 500
                else "INVALID_INPUT"
            )
        except (OSError, SQLAlchemyError, RuntimeError, TimeoutError):
            answer = failure("UNAVAILABLE")
        except (ValueError, OverflowError):
            answer = failure("INVALID_INPUT")
        return _reply(200, bounded(rid, name, answer))
    elif method != "ping":
        return _rpc(-32601, rid)
    return _reply(200, encode(dict(jsonrpc="2.0", id=rid, result=info)))


async def _process(
    scope: Scope, receive: Receive, settings: Settings, slots: Slots
) -> Response | None:
    if (
        scope["path"] != "/mcp"
        or scope.get("raw_path", b"/mcp") != b"/mcp"
        or scope.get("query_string")
    ):
        return _reply(404)
    if scope["method"] != "POST":
        return _reply(405)
    h: dict[str, str] = {}
    for key, value in scope["headers"]:
        field = key.decode("latin1").lower()
        if field in _SINGLE and field in h:
            return _rpc(-32020)
        h[field] = value.decode("latin1")
    hosts = {v.strip().lower() for v in settings.notify_mcp_hosts.split(",") if v.strip()}
    origins = {v.strip().lower() for v in settings.notify_mcp_origins.split(",") if v.strip()}
    host = h.get("host", "").lower()
    if (
        not host
        or host not in hosts
        or "*" in host
        or "origin" in h
        and (
            h["origin"].lower() not in origins
            or not h["origin"].lower().startswith(("https://", "http://"))
        )
    ):
        return _reply(403)
    request = Request(scope, receive)
    raw_credential(request, "mcp")
    async with slots.hold("mcp"):
        await require_active(settings, "mcp")
        actor = await authenticate_bearer(request)
        if (
            h.get("content-type", "").split(";")[0].strip().lower() != "application/json"
            or "content-encoding" in h
        ):
            return _reply(415)
        if not _accept(h.get("accept", "")):
            return _reply(406)
        if "content-length" in h:
            length = h["content-length"]
            if not re.fullmatch("[0-9]{1,12}", length) or "transfer-encoding" in h:
                return _rpc(-32020)
            if int(length) > 65536:
                return _reply(413)
        raw = await read_notify_body(receive)
        if raw is None:
            return None
        if "content-length" in h and int(h["content-length"]) != len(raw):
            return _rpc(-32020)
        return await _handle(raw, h, actor, settings, slots)


def gateway_for(application: ASGIApp, settings: Settings, slots: Slots) -> ASGIApp:
    """在 FastAPI 前检查路径原文和查询串，独立绑定请求审计与关联标识。"""

    async def gateway(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope.get("path", "").startswith("/mcp"):
            await application(scope, receive, send)
            return
        with correlation_scope(), audit_principal_scope():
            try:
                response = await _process(scope, receive, settings, slots)
            except RequestBodyTooLarge:
                response = _reply(413)
            except ApiError as err:
                response = _reply(err.status_code)
            except (SQLAlchemyError, OSError, TimeoutError, RuntimeError, ValueError):
                response = _reply(503)
            if response is not None:
                await response(scope, receive, send)

    return gateway
