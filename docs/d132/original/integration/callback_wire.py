"""Versioned wire encoder for closed 7-field v2 result callback."""
import hmac
import json
import re
import uuid

FIELDS = {"task_id", "order_id", "event_kind", "result_version", "overall_status", "reason_code", "created_at"}

def encode(ticket: dict, key: bytes) -> tuple[bytes, dict[str, str]]:
    b = ticket["body"]
    if ticket["decision"] != "invoke" or set(b) != FIELDS or len(key) < 32:
        raise ValueError("contract")
    for k in ("task_id", "order_id"):
        if str(uuid.UUID(b[k])) != b[k]:
            raise ValueError("id")
    for k in ("event_kind", "overall_status", "created_at", "reason_code"):
        if k == "reason_code" and b[k] is None:
            continue
        if not isinstance(b[k], str) or not re.fullmatch(r"[a-zA-Z0-9_.:+-]{1,96}", b[k]):
            raise ValueError("scalar")
    cv, kv = ticket["config_version"], ticket["callback_key_version"]
    if any(type(n) is not int or n < 1 for n in (cv, kv, b["result_version"])) or b["result_version"] > 9007199254740991:
        raise ValueError("version")
    body = json.dumps(b, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    prefix = f"qingluan/callback/v1\n{b['task_id']}\n{cv}\n{kv}\n".encode("ascii")
    return body, {
        "Content-Type": "application/json",
        "X-Notify-Task": b["task_id"],
        "X-Notify-Config": str(cv),
        "X-Notify-Key": str(kv),
        "X-Notify-Signature": hmac.digest(key, prefix + body, "sha256").hex(),
    }
