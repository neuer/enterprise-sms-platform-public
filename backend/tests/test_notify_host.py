"""测试宿主的独立实现、注册边界与带时间的令牌。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from app.core.auth.host import Signature, resolve
from app.core.errors import ApiError
from app.services.notify.contracts import NotifySend
from tests.integration.test_notify_orders_postgres import payload
from tests.notify_host_fixture import Host, packed


@pytest.fixture
def issuer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    return Host(
        SimpleNamespace(
            kind="ai_agent",
            app=SimpleNamespace(app_id=42),
            issuer="trusted",
            initiator_required=False,
            principal_id=uuid4(),
            credential_id=uuid4(),
        ),
        tmp_path,
        monkeypatch,
    )


def body(token: str) -> NotifySend:
    return NotifySend.model_validate(
        payload(auth_envelope=dict(mode="host_intent_token", intent_token=token))
    )


def refused(issuer: Host, token: str) -> None:
    request = body(token)
    with pytest.raises(ApiError) as caught:
        resolve(issuer.actor, request)
    assert caught.value.status_code == 403 and caught.value.detail is None
    for hidden in (token, "privatecoord", "privatevariable"):
        assert hidden not in str(caught.value) + repr(request)


@pytest.mark.parametrize(
    "iat,exp,now,valid",
    [
        (1000, 1900, 939, False),
        (1000, 1900, 940, True),
        (1000, 1900, 1899, True),
        (1000, 1900, 1900, False),
        (1000, 1901, 1500, False),
        (1000, 1000, 1000, False),
        (1000, 999, 998, False),
        (1000, 1001, 1000, True),
    ],
)
def test_signed_clock(issuer: Host, iat: int, exp: int, now: int, valid: bool) -> None:
    issuer.fields.update(iat=iat, exp=exp)
    signed = resolve(issuer.actor, body(issuer.sign())).signature
    assert isinstance(signed, Signature)
    when = datetime.fromtimestamp(now, UTC)
    if valid:
        signed.validate_time(when)
    else:
        with pytest.raises(ApiError):
            signed.validate_time(when)


@pytest.mark.parametrize(
    "key,value",
    [
        ("iss", "other"),
        ("app_id", "43"),
        pytest.param("principal_id", str(uuid4()), id="wrong-principal"),
        ("aud", "other"),
        pytest.param("credential_id", str(uuid4()), id="wrong-credential"),
        ("purpose", "verification"),
        ("iat", True),
        ("exp", 1001.0),
        ("jti", ""),
        ("exp", 2**53),
        ("extra", "no"),
        ("target", "in-clear"),
        ("plan_digest", "NA"),
    ],
)
def test_identity_claims(issuer: Host, key: str, value: Any) -> None:
    issuer.fields[key] = value
    refused(issuer, issuer.sign())


def test_clock_and_coordinate_binding(issuer: Host) -> None:
    p = issuer.payload()
    msg = packed(p)
    assert b"privatecoord" not in msg and b"privatevariable" not in msg
    for minted in (
        issuer.sign(msg.replace(b'"iss":', b'"iss":"trusted","iss":')),
        issuer.sign(msg.replace(b'"jti":"', b'"jti":"\\ud8aa')),
        issuer.sign(packed(issuer.payload(domain=b"channel-target"))),
        issuer.sign(packed(issuer.payload(aad_suffix=b"\n"))),
        issuer.sign(packed(dict(p, jti="new"))),
        issuer.sign(kid="unknown"),
        issuer.sign(typ="JWT"),
        issuer.sign(jku="https://invalid.example"),
        issuer.sign() + "=",
        issuer.sign() + ".",
        issuer.sign()[:-12] + "a" * 12,
    ):
        refused(issuer, minted)
    for part in ("nonce", "wrapped", "ciphertext"):
        changed = issuer.payload()
        changed["sealed"][part] = "Z" * len(changed["sealed"][part])
        refused(issuer, issuer.sign(packed(changed)))
    with pytest.raises(ApiError):
        resolve(issuer.actor, NotifySend.model_validate(payload()))
    for identity in (None, "1", "01", str(2**63), "bad"):
        issuer.inner["initiator_id"] = identity
        issuer.actor.initiator_required = identity is None
        refused(issuer, issuer.sign())


def test_no_self_injection(issuer: Host) -> None:
    issuer.inner["variables"]["code"] = "not-model"
    refused(issuer, issuer.sign())
    issuer.inner["variables"].pop("code")
    sig = issuer.sign()
    public = issuer.ring.read_text()
    for index in ("41:trusted:local-v1", "42:other:local-v1", "local-v1"):
        issuer.ring.write_text(public.replace(issuer.index, index))
        refused(issuer, sig)
    issuer.ring.write_text(public)
    issuer.actor.issuer = None
    refused(issuer, sig)
