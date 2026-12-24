"""D132 Stateless Streamable HTTP MCP (2026-07-28) ASGI Contract Adapter.
Mount at the outer ASGI entrypoint (exact path == '/mcp') rather than Starlette Mount
so prefix stripping never alters scope['path'] and trailing slashes return 404.
"""
from datetime import datetime
import json
from pathlib import Path
import re
import unicodedata
from jsonschema import Draft202012Validator, FormatChecker

VERSION = "2026-07-28"
NS = "io.modelcontextprotocol/"
tools = json.loads(Path(__file__).with_name("tools.json").read_text(encoding="utf-8"))
fmt = FormatChecker()

@fmt.checks("date-time")
def stamp(s) -> bool:
    if not isinstance(s, str):
        return True
    try:
        return bool(
            re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)", s)
            and datetime.fromisoformat(s).tzinfo
        )
    except ValueError:
        return False

validators = {}
for tool, spec in tools.items():
    for side in ("inputSchema", "outputSchema"):
        Draft202012Validator.check_schema(spec[side])
        validators[tool, side] = Draft202012Validator(spec[side], format_checker=fmt)

def compact(o) -> str:
    return json.dumps(o, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

def raw(o) -> bytes:
    return compact(o).encode("utf-8")

def invalid(*_):
    raise ValueError("invalid data")

def pairs(kv):
    out = {}
    for k, v in kv:
        k = unicodedata.normalize("NFC", k)
        if k in out:
            invalid()
        out[k] = v
    return out

def normalize(x, depth: int = 0):
    if depth > 16:
        invalid()
    if isinstance(x, dict):
        y = pairs(x.items())
        return {k: normalize(y[k], depth + 1) for k in sorted(y, key=lambda s: s.encode("utf-16be"))}
    if isinstance(x, list):
        return [normalize(v, depth + 1) for v in x]
    if isinstance(x, str):
        x.encode("utf-8")
        return unicodedata.normalize("NFC", x)
    if x is None or type(x) is bool or (type(x) is int and abs(x) <= 9007199254740991):
        return x
    invalid()

def decode(b: bytes):
    return normalize(json.loads(b.decode("utf-8"), object_pairs_hook=pairs, parse_float=invalid, parse_constant=invalid))

def failure(c: str) -> dict:
    return dict(error_code=c, allowed_action="STOP", remaining_attempts=0, next_tool=None)

def valid(tool: str, side: str, o: dict) -> bool:
    if not validators[tool, side + "Schema"].is_valid(o):
        return False
    if side == "input" and "auth_envelope" in o:
        e = o["auth_envelope"]
        if e["mode"] == "service_direct":
            refs = [v["recipient_ref"] for v in e["service_targets"]]
            if len(refs) != len(set(refs)):
                return False
        if o["category"] == "verify":
            if not re.fullmatch(r"[0-9]{4,8}", o["content_spec"]["variables"]["otp_code"]):
                return False
            if datetime.fromisoformat(o["otp_expires_at"]) > datetime.fromisoformat(o["expires_at"]):
                return False
    return True

def tool_result(o: dict, e: bool) -> dict:
    return {"resultType": "complete", "isError": e, "structuredContent": o, "content": [{"type": "text", "text": compact(o)}]}

def bounded(tool: str, o: dict, err: bool) -> dict:
    # P1-2 Fix: Deadline vs retry_after_s decision is atomically evaluated against PG clock_timestamp()
    # inside the backend transaction; never discard a persisted order_no due to post-commit Python wall-clock drift.
    if not valid(tool, "output", o):
        return tool_result(failure("UNAVAILABLE"), True)
    r = tool_result(o, err)
    if len(raw(r)) > 7900:
        return tool_result(failure("RESPONSE_BUDGET"), True)
    return r

def wrap_fastapi_with_exact_mcp(fastapi_app, mcp_asgi_app):
    """Top-level ASGI router ensuring exact '/mcp' reaches mcp_asgi_app without Starlette Mount prefix stripping."""
    async def root_app(scope, receive, send):
        if scope["type"] == "http" and (scope.get("path") == "/mcp" or scope.get("path", "").startswith("/mcp/")):
            return await mcp_asgi_app(scope, receive, send)
        return await fastapi_app(scope, receive, send)
    return root_app

def app_for(resolve, backend, hosts: set[str], origins: set[str]):
    allowed_hosts = {x.lower() for x in hosts}
    allowed_origins = {x.lower() for x in origins}

    async def app(scope, receive, send):
        rid = None

        async def reply(status: int, result=None, code: int | None = None, data=None):
            out = {"jsonrpc": "2.0", "id": rid}
            if code is not None:
                msg = {
                    -32020: "HeaderMismatch",
                    -32022: "Unsupported protocol version",
                    -32601: "Method not found",
                    -32602: "Invalid params",
                    -32700: "Parse error",
                    -32600: "Invalid Request",
                    -32603: "Internal error",
                }
                out["error"] = {"code": code, "message": msg[code]}
                if data is not None:
                    out["error"]["data"] = data
            else:
                out["result"] = result
            body = raw(out) if code is not None or result is not None else b""
            hh = [(b"content-type", b"application/json"), (b"cache-control", b"no-store")]
            if status == 405:
                hh.append((b"allow", b"POST"))
            if status == 401:
                hh.append((b"www-authenticate", b"Bearer"))
            await send({"type": "http.response.start", "status": status, "headers": hh})
            await send({"type": "http.response.body", "body": body})

        if scope["path"] != "/mcp" or scope.get("raw_path", b"/mcp") != b"/mcp" or scope.get("query_string"):
            return await reply(404)
        if scope["method"] != "POST":
            return await reply(405)
        h = {}
        for k, v in scope["headers"]:
            k = k.decode("latin1").lower()
            if k in h and k in {"authorization", "host", "origin", "mcp-method", "mcp-name", "mcp-protocol-version", "content-type", "accept"}:
                return await reply(400, code=-32020)
            h[k] = v.decode("latin1")
        if h.get("host", "").lower() not in allowed_hosts or ("origin" in h and h["origin"].lower() not in allowed_origins):
            return await reply(403)
        if "x-api-key" in h:
            return await reply(401)
        try:
            principal = await resolve(h.get("authorization"))
        except Exception:
            return await reply(503)
        if principal is None:
            return await reply(401)
        if h.get("content-type", "").split(";")[0].strip().lower() != "application/json" or "content-encoding" in h:
            return await reply(415)
        media = {v.split(";")[0].strip().lower() for v in h.get("accept", "").split(",") if not re.search(r";\s*q=0(?:\.0*)?(?:;|$)", v)}
        if not {"application/json", "text/event-stream"} <= media:
            return await reply(406)
        buf = bytearray()
        while True:
            part = await receive()
            if part["type"] == "http.disconnect":
                return
            if len(buf) + len(part.get("body", b"")) > 65536:
                return await reply(413)
            buf.extend(part.get("body", b""))
            if not part.get("more_body"):
                break
        try:
            j = decode(buf)
        except (ValueError, RecursionError):
            return await reply(400, code=-32700)
        if not isinstance(j, dict) or j.get("jsonrpc") != "2.0" or type(j.get("id")) not in (int, str) or len(raw(j["id"])) > 100 or not isinstance(j.get("method"), str) or not isinstance(j.get("params"), dict):
            return await reply(400, code=-32600)
        rid = j["id"]; m = j["method"]; p = j["params"]; name = p.get("name")
        meta = p.get("_meta")
        if not isinstance(meta, dict):
            return await reply(400, code=-32020)
        version = meta.get(NS + "protocolVersion")
        ref = p.get("uri") if m == "resources/read" else name
        if not m or h.get("mcp-method") != m or not isinstance(version, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", version) or h.get("mcp-protocol-version") != version or (m in ("tools/call", "resources/read", "prompts/get") and (not ref or h.get("mcp-name") != ref)):
            return await reply(400, code=-32020)
        if version != VERSION:
            return await reply(400, code=-32022, data={"requested": version, "supported": [VERSION]})
        ci = meta.get(NS + "clientInfo")
        if not isinstance(ci, dict) or not all(isinstance(ci.get(k), str) and ci[k] for k in ("name", "version")) or not isinstance(meta.get(NS + "clientCapabilities"), dict):
            return await reply(400, code=-32602)
        if m == "server/discover":
            return await reply(200, {"resultType": "complete", "supportedVersions": [VERSION], "capabilities": {"tools": {}}, "_meta": {NS + "serverInfo": {"name": "qingluan", "version": "2.0.0-d132"}}})
        if m == "tools/list":
            return await reply(200, {"resultType": "complete", "tools": [{"name": k, **v} for k, v in tools.items()]})
        if m == "ping":
            return await reply(200, {"resultType": "complete"})
        if m != "tools/call":
            return await reply(404, code=-32601)
        args = p.get("arguments", {})
        if not isinstance(name, str) or name not in tools or not isinstance(args, dict):
            return await reply(400, code=-32602)
        if not valid(name, "input", args):
            return await reply(200, bounded(name, failure("INVALID_INPUT"), True))
        try:
            out, err = await backend(principal, name, args)
            if out.get("allowed_action") == "STOP" and "accepted" not in out and out.get("error_code"):
                err = True
            res = bounded(name, out, err)
        except Exception:
            return await reply(500, code=-32603)
        return await reply(200, res)

    return app
