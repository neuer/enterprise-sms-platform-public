"""单次调用协议和无网出站测试。所有 HTTP、DNS 和 Socket 均被禁用。"""

from __future__ import annotations

import asyncio
import base64
import os
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from app.channels import invocation, transport, wecom
from app.channels.invocation import Invocation, Material, PolicyError, open_target
from app.channels.transport import MockReply, MockWire
from app.notify.envelope import CHANNEL, HOST, seal, target_aad
from app.notify.plan import encode
from app.settings import get_settings


@pytest.fixture(autouse=True)
def no_sockets(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("test opened network")

    monkeypatch.setattr(socket.socket, "connect", fail)
    monkeypatch.setattr(socket, "getaddrinfo", fail)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fail)


@pytest.fixture
def config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    key = tmp_path / "wecom"
    key.touch(mode=0o600)
    key.write_bytes(encode({"mock": True}))
    monkeypatch.setattr(wecom, "_CREDENTIALS", key)
    return get_settings().model_copy(
        update={
            "environment": "test",
            "sms_component": "channel",
            "db_runtime_role": "channel",
            "redis_broker_role": "channel",
            "channel_mock": True,
            "notify_flags": {"channel": True},
            "notify_approved_flags": frozenset({"channel"}),
        }
    )


def permit(**kw):
    now = datetime.now(UTC)
    return Invocation.after_commit(
        **dict(
            {
                "decision": "invoke",
                "confirmed": True,
                "attempt_id": uuid4(),
                "channel": "wecom_app",
                "bucket": "wecom-app-default",
                "started": now,
                "deadline": now + timedelta(seconds=25),
                "before_begin": monotonic(),
            },
            **kw,
        )
    )


@pytest.fixture
def sealed(tmp_path, monkeypatch):
    private = X25519PrivateKey.generate()
    key = tmp_path / "private"
    key.touch(mode=0o600)
    key.write_bytes(base64.b64encode(private.private_bytes_raw()))
    monkeypatch.setattr(invocation, "_PRIVATE", key)
    row = {
        "aad_version": 1,
        "app_id": 3,
        "order_id": uuid4(),
        "leg_id": uuid4(),
        "channel": "wecom_app",
        "provider_bucket_id": "wecom-app-default",
        "recipient_ref": "person-1",
        "policy_version": 1,
        "owner_auth_generation": 1,
        "enc_key_version": 1,
        "key_id": "channel-v1",
    }

    def make(obj, label=CHANNEL):
        data = seal(private.public_key(), encode(obj), target_aad(row), label)
        return dict(
            row,
            target_nonce=data.nonce,
            target_ciphertext=data.ciphertext,
            wrapped_target_dek=data.wrapped,
        )

    return make


VALID = {"version": 1, "target": "privateUser", "rendered": "通知正文"}


@pytest.mark.parametrize(
    "field",
    [
        "aad_version",
        "app_id",
        "order_id",
        "leg_id",
        "channel",
        "provider_bucket_id",
        "recipient_ref",
        "policy_version",
        "owner_auth_generation",
        "enc_key_version",
        "key_id",
        "target_nonce",
        "target_ciphertext",
        "wrapped_target_dek",
        "private",
    ],
)
def test_aad_or_key_substitution(sealed, field):
    row = sealed(VALID)
    assert len(decode_aad := target_aad(row)) > 12
    from app.notify.plan import decode

    assert len(decode(decode_aad)) == 12
    assert len(row["wrapped_target_dek"]) == 93
    assert open_target(row) == Material("privateUser", "通知正文")
    if field == "private":
        invocation._PRIVATE.write_bytes(base64.b64encode(os.urandom(32)))
    elif isinstance(row[field], bytes):
        row[field] = bytes([row[field][0] ^ 1]) + row[field][1:]
    else:
        row[field] = str(row[field]) + "x"
    with pytest.raises(PolicyError):
        open_target(row)


@pytest.mark.parametrize(
    "change",
    [
        {"version": 2},
        {"version": True},
        {"target": None},
        {"rendered": ""},
        {"vars": []},
        {"to": "another"},
    ],
)
def test_sealed_type_or_domain(sealed, change):
    with pytest.raises(PolicyError):
        open_target(sealed(dict(VALID, **change)))
    with pytest.raises(PolicyError):
        open_target(sealed(VALID, HOST))


@pytest.mark.parametrize(
    "change",
    [
        {"confirmed": False},
        {"confirmed": 1},
        {"decision": "deferred"},
        {"decision": "expired"},
        {"decision": "error"},
        {"before_begin": float("nan")},
    ],
)
def test_commit_is_required(change):
    with pytest.raises(PolicyError):
        permit(**change)


@pytest.mark.parametrize(
    "addr",
    [
        "0.0.0.0",
        "127.0.0.1",
        "10.1.2.3",
        "172.16.0.1",
        "192.168.1.1",
        "100.64.0.1",
        "169.254.169.254",
        "ff05::1",
        "255.255.255.255",
        "::1",
        "::",
        "fe80::1%en0",
        "fc00::1",
        "ff02::1",
        "::ffff:10.1.2.3",
        "2002:0a01:0203::",
        "64:ff9b::a00:1",
        "not-ip",
    ],
)
@pytest.mark.asyncio
async def test_whole_answer_set_and_no_network(config, addr):
    wire = MockWire(addresses=("2000::1", addr))
    with pytest.raises(PolicyError):
        transport.vetted_ips(wire.addresses)
    result = await wecom.deliver(config, permit(), Material("user", "hello"), wire)
    assert not wire.operations and result.outcome not in ("accepted_by_provider", "rejected_safe")


@pytest.mark.parametrize(
    "value",
    ["@all", "ab|cd", "a,b", "a;b", "a\nb", "a" * 65, "1" * 11],
    ids=("broadcast", "pipe", "comma", "semicolon", "newline", "too-long", "phone"),
)
@pytest.mark.asyncio
async def test_post_decrypt_check_precedes_socket(config, value):
    wire = MockWire()
    result = await wecom.deliver(config, permit(), Material(value, "message"), wire)
    assert result == wecom.POST_CHECK and not wire.operations


@pytest.mark.asyncio
async def test_mock_restrictions_and_no_reuse(config, sealed, caplog):
    m = open_target(sealed(VALID))
    assert "privateUser" not in repr(m)
    for cfg, wire in [
        (config, None),
        (config.model_copy(update={"channel_mock": False}), None),
        (config.model_copy(update={"environment": "production"}), MockWire()),
    ]:
        result = await wecom.deliver(cfg, permit(), m, wire)
        assert result == invocation.DENIED
    wire = MockWire()
    grant = permit()
    result = await wecom.deliver(config, grant, m, wire)
    assert result.outcome == "accepted_by_provider" and len(result.reference) == 64
    assert result.reason == "PROVIDER_OK"
    assert await wecom.deliver(config, grant, m, wire) == invocation.DENIED
    assert (
        await wecom.deliver(config, permit(before_begin=monotonic() - 20), m, wire)
        == invocation.DENIED
    )
    assert wire.operations == ["token", "application"]
    assert all(v not in caplog.text for v in ("privateUser", "通知正文", "synthetic-app-token"))


TOKEN = MockReply(body=encode({"errcode": 0, "access_token": "mock", "expires_in": 60}))


@pytest.mark.parametrize(
    "reply",
    [
        MockReply(301),
        MockReply(302),
        MockReply(307),
        MockReply(308),
        MockReply(400),
        MockReply(500),
        MockReply(body=b"\xff"),
        MockReply(body=b'{"errcode":0,"errcode":1}'),
        MockReply(body=b'{"errcode":false}'),
        MockReply(body=b'{"errcode":81013,"msgid":"x"}'),
        MockReply(body=b'{"errcode":0,"invaliduser":"x"}'),
        MockReply(body=b'{"errcode":1234}'),
        MockReply(declared=65537),
        MockReply(body=b" " * 65537),
        MockReply(declared=1),
        MockReply(encoding="gzip"),
        MockReply(encoding="deflate"),
    ],
)
@pytest.mark.asyncio
async def test_ambiguous_result_no_retry(config, reply):
    wire = MockWire([TOKEN, reply])
    assert (
        await wecom.deliver(config, permit(), Material("person", "body"), wire)
        == invocation.UNKNOWN
    )
    assert wire.operations == ["token", "application"]


@pytest.mark.asyncio
async def test_single_explicit_rejection_and_token_failure(config):
    wire = MockWire([TOKEN, MockReply(body=b'{"errcode":81013,"invaliduser":"user"}')])
    assert (
        await wecom.deliver(config, permit(), Material("User", "body"), wire) == invocation.REJECTED
    )
    wire = MockWire([MockReply(body=b'{"errcode":81013}')])
    assert (
        await wecom.deliver(config, permit(), Material("User", "body"), wire) == invocation.UNKNOWN
    )
    assert wire.operations == ["token"]


@pytest.mark.asyncio
async def test_offline_pinning_and_certificate_failure(config, monkeypatch):
    from ssl import SSLCertVerificationError

    cfg = config.model_copy(update={"environment": "production", "channel_mock": False})
    for k in list(os.environ):
        if k.lower() in ("http_proxy", "https_proxy", "all_proxy"):
            monkeypatch.delenv(k)
    monkeypatch.setenv("HTTPS_PROXY", "http://localhost")
    with pytest.raises(PolicyError):
        transport.validate_network(cfg, None)
    monkeypatch.delenv("HTTPS_PROXY")
    checked = []

    async def resolver(host):
        assert host == transport.WECOM
        return ("2000::1", "2000::2")

    async def fail_tls(self, request):
        assert request.url.host == "2000::1" and request.url.scheme == "https"
        assert request.url.path == "/cgi-bin/gettoken"
        assert request.headers["Host"] == request.extensions["sni_hostname"] == transport.WECOM
        assert request.headers["Accept-Encoding"] == "identity"
        checked.append(1)
        raise SSLCertVerificationError()

    monkeypatch.setattr(transport, "_resolve", resolver)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fail_tls)
    with pytest.raises(invocation.Unconfirmed):
        await transport.exchange(
            cfg, permit(), "token", {"corpid": "x", "corpsecret": "y"}, b"", None
        )
    assert len(checked) == 1


@pytest.mark.asyncio
async def test_deadline_after_resolution_and_exact_limit(config, monkeypatch):
    reply = MockReply(body=b" " * 65536, declared=65536)
    assert len(await transport._bounded(MockWire([reply]).response("token"))) == 65536
    with pytest.raises(PolicyError):
        await transport.exchange(config, permit(), "../gettoken", {}, b"", MockWire())
    with pytest.raises(PolicyError):
        await transport.exchange(
            config, permit(), "token", {"corpid": "x", "corpsecret": "y?x=2"}, b"", MockWire()
        )
    grant = permit()
    grant.expires = monotonic() + 0.001
    await asyncio.sleep(0.01)
    with pytest.raises(PolicyError):
        await transport.exchange(
            config, grant, "token", {"corpid": "x", "corpsecret": "y"}, b"", MockWire()
        )
