"""空配置开通与协议凭据边界，无需连接任何外部服务。"""

from __future__ import annotations

import secrets
import sys
from uuid import uuid4

import pytest
from starlette.requests import Request

from app import notify_console
from app.core.auth import notify
from app.core.errors import ApiError
from app.notify.plan import encode
from app.services.admin_step_up import admin_intent
from app.services.notify.config import parse_command
from app.services.notify.management import parameters


def req(*headers: tuple[bytes, bytes]) -> Request:
    return Request({"type": "http", "headers": list(headers)})


@pytest.mark.parametrize("kind", ["ai_agent", "standard_service"])
@pytest.mark.parametrize("protocol", ["rest", "mcp"])
def test_protocol_partition(kind, protocol, monkeypatch):
    monkeypatch.setattr(notify, "mounted_key", lambda path: b"k" * 32)
    key = notify.issue_key(kind)
    other = notify.issue_key(kind)
    assert key != other and len(key) == 72 and "-" not in key
    assert notify.key_digest(key) != notify.key_digest(other)
    x = (b"X-Api-Key", key.encode())
    bearer = (b"Authorization", b"Bearer " + key.encode())
    right, wrong = (x, bearer) if protocol == "rest" else (bearer, x)
    assert notify.raw_credential(req(right), protocol) == key
    for headers in [
        (),
        (wrong,),
        (right, right),
        (right, wrong),
        (wrong, right),
        (right, (b"authorization", b"")),
        (right, (b"x-api-key", b"")),
        ((right[0], right[1] + b","),),
        ((right[0], right[1] + b" "),),
        ((right[0], b" " + right[1]),),
        ((right[0], right[1][:-1] + b"\xff"),),
    ]:
        with pytest.raises(ApiError) as exc:
            notify.raw_credential(req(*headers), protocol)
        assert exc.value.status_code == 401 and key not in str(exc.value)


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"ql2_svc_",
        b"abc.def.ghi",
        b"ql2_agt_" + b"a" * 63,
        b"ql2_agt_" + b"a" * 65,
        b"ql2_svc_" + b"A" * 64,
        b"ql2_agt_" + b"-" * 64,
        b"ql2_usr_" + b"a" * 64,
        b"legacy",
    ],
    ids=(
        "empty",
        "prefix-only",
        "dotted",
        "short",
        "long",
        "uppercase",
        "not-hex",
        "unknown-role",
        "legacy",
    ),
)
@pytest.mark.parametrize("protocol", ["rest", "mcp"])
def test_no_other_credentials(raw, protocol):
    item = (b"x-api-key", raw) if protocol == "rest" else (b"authorization", b"Bearer " + raw)
    with pytest.raises(ApiError):
        notify.raw_credential(req(item), protocol)


def policy(**kw):
    return dict(
        {
            "op": "principal.create",
            "app_id": 1,
            "kind": "standard_service",
            "owner_id": 3,
            "principal_id": str(uuid4()),
            "policy_id": str(uuid4()),
            "name": "service_a",
            "channels": ["wecom_app"],
            "categories": ["notice"],
            "lanes": ["bulk"],
            "max_recipients": 1,
            "free_limit": 1,
        },
        **kw,
    )


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "ai_agent"},
        {"kind": "ai_agent", "host_issuer": "host", "inline": {"wecom_app": True}},
        {"require_initiator": True},
        {"host_issuer": "service_direct"},
        {"version": 2},
        {"version": True},
        {"owner_id": False},
        {"owner_id": 0},
        {"security_version": 1},
        {"generation": 1},
        {"auto_sms": True},
        {"daily_segments": -1},
        {"email_domains": ["*.invalid"]},
        {"categories": ["market"]},
        {"categories": ["verify"]},
        {"lanes": []},
        {"lanes": ["bulk", "bulk"]},
        {"channels": ["wecom"]},
        {"free_limit": 2},
        {"max_recipients": 0},
        {"max_recipients": 101},
        {"inline": {"email": True}},
        {"kind": "web_user"},
        {"app_id": "1"},
        {"extra": None},
        {"owner_id": "3"},
    ],
)
def test_config_rejects_unauthorized_fields(change):
    with pytest.raises(ValueError):
        parse_command(encode(policy(**change)))


@pytest.mark.parametrize("v", [0, -1, False, "1", 901, 2**31, None])
def test_grace_bounds(v):
    with pytest.raises(ValueError):
        parse_command(
            encode(
                {
                    "op": "credential.rotate",
                    "app_id": 1,
                    "expected": 1,
                    "credential_id": str(uuid4()),
                    "grace": v,
                }
            )
        )


def test_reauthentication_binds_entire_command():
    data = policy()
    p = parse_command(encode(data))
    a = admin_intent("notify_configure", "1", parameters(p))
    b = admin_intent(
        "notify_configure", "1", parameters(parse_command(encode({**data, "owner_id": 4})))
    )
    assert a != b and "service_a" not in repr(a)
    for target in ("0", "-1", "1.0", "app"):
        with pytest.raises(ApiError):
            admin_intent("notify_configure", target, parameters(p))
    with pytest.raises(ApiError):
        admin_intent("notify_configure", "1", {"sha256": secrets.token_urlsafe(32)})
    with pytest.raises(ValueError):
        parse_command(
            b'{"op":"budget.advance","app_id":1,"app_id":2,"version":1,"daily_segments":42}'
        )


def test_terminal_rejects_non_interactive_and_args(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["console", "--file"])
    assert notify_console.main() == 2
    monkeypatch.setattr(sys, "argv", ["console"])
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert notify_console.main() == 2
