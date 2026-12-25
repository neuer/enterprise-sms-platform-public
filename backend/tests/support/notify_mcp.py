"""通知 MCP 的请求体与协议头。"""

from __future__ import annotations

from typing import Any

from app.mcp.wire import CAPABILITIES, NS, VERSION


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
