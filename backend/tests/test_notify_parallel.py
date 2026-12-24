"""并行策略、封闭节点和预登记 HTTPS 投递。全部网络 API 由离线替身接管。"""

from __future__ import annotations

import ipaddress
import os
import socket
from copy import deepcopy

import httpx
import pytest
from pydantic import ValidationError

from app.channels import targets, transport, webhook, wecom
from app.channels.invocation import UNKNOWN, Material, PolicyError
from app.channels.transport import MockReply, MockWire
from app.core.errors import ApiError
from app.notify.plan import encode
from app.services.notify.contracts import NotifyInline, NotifySend
from app.services.notify.inline import render
from tests.integration.test_notify_orders_postgres import payload
from tests.test_notify_transport import config as config
from tests.test_notify_transport import no_sockets as no_sockets
from tests.test_notify_transport import permit

APPROVED = dict(
    app_id=1,
    channel="webhook",
    alias_id="alerts",
    alias_version=1,
    account="sink",
    host="events.invalid",
    prefix="/v2/duty",
    path="/v2/duty/alarm",
)
DOMAINS = frozenset({"alerts.invalid"})


def hook():
    return permit(channel="webhook", bucket="webhook-sink")


def endpoint(config, **override):
    rows = encode([dict(APPROVED, **override)]).decode()
    return config.model_copy(update={"notify_channel_targets": rows})


@pytest.mark.parametrize(
    "risk",
    [
        {"host": "127.0.0.1"},
        {"host": "fake@events.invalid"},
        {"host": "events.invalid:8443"},
        {"path": "/v2/dutyx"},
        {"path": "/v2/duty/../public"},
        {"path": "/v2/duty//admin"},
        {"path": "/v2/duty/%2e%2e/admin"},
        {"path": "/v2/duty/%2f"},
        {"path": "/v2/duty?key"},
        {"path": "/v2/duty#url"},
        {"path": "//events.invalid/"},
        {"path": "/v2/duty\\other"},
        {"method": "GET"},
        {"port": 80},
        {"scheme": "http"},
        {"host": "qyapi.weixin.qq.com"},
    ],
)
def test_reject_unreviewed_endpoint(config, risk):
    with pytest.raises(PolicyError):
        targets.registry(endpoint(config, **risk))


@pytest.mark.asyncio
async def test_binding_and_proxy(config, monkeypatch):
    cfg = endpoint(config)
    key = targets.match(cfg, 1, "webhook", alias="alerts").binding
    material = Material(key, "授权消息")
    wire = MockWire()
    for other in (
        config,
        endpoint(config, path="/v2/duty/change"),
        endpoint(config, alias_version=2),
    ):
        assert await webhook.deliver(other, hook(), material, wire, 1) == wecom.POST_CHECK
    assert await webhook.deliver(cfg, hook(), material, wire, 2) == wecom.POST_CHECK
    assert not wire.operations
    for hidden in (
        "10.0.0.1",
        "fd00::5",
        "fe80::1",
        "::ffff:192.168.1.4",
        "169.254.169.254",
        "0.0.0.0",
        "100.100.100.200",
        "127.0.0.1",
        str(ipaddress.IPv4Address(socket.INADDR_ALLHOSTS_GROUP)),
        "::1",
    ):
        bad = MockWire(addresses=("2000::2", hidden))
        assert await webhook.deliver(cfg, hook(), material, bad, 1) == wecom.POST_CHECK
        assert not bad.operations
    result = await webhook.deliver(cfg, hook(), material, wire, 1)
    assert result.outcome == "accepted_by_provider" and wire.operations == ["webhook"]
    for reply in (
        MockReply(status=302),
        MockReply(encoding="gzip"),
        MockReply(declared=65537),
        MockReply(body=b'{"accepted":1}'),
        MockReply(body=b'{"accepted":true,"other":0}'),
    ):
        assert await webhook.deliver(cfg, hook(), material, MockWire([reply]), 1) == UNKNOWN
    prod = cfg.model_copy(update={"environment": "production", "channel_mock": False})
    for k in list(os.environ):
        if k.lower() in ("https_proxy", "http_proxy", "all_proxy"):
            monkeypatch.delenv(k)
    seen = []

    async def resolver(host):
        seen.append(host)
        return ("2000::1", "2000::2")

    async def sink(self, request):
        assert request.url.scheme == "https" and request.method == "POST"
        assert request.headers["Host"] == request.extensions["sni_hostname"] == APPROVED["host"]
        assert request.url.host == "2000::1" and request.url.path == APPROVED["path"]
        assert not request.url.query and request.headers["Accept-Encoding"] == "identity"
        seen.append("direct")
        raise httpx.ReadError("unknown")

    monkeypatch.setattr(transport, "_resolve", resolver)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", sink)
    monkeypatch.setenv("https_proxy", "http://proxy.invalid")
    assert await webhook.deliver(prod, hook(), material, None, 1) == wecom.POST_CHECK
    assert not seen
    monkeypatch.delenv("https_proxy")
    assert await webhook.deliver(prod, hook(), material, None, 1) == UNKNOWN
    assert seen == ["events.invalid", "direct"]


def inline_case(body, subject=""):
    return NotifyInline(kind="inline_ast", subject=subject, inline_markdown=body)


def test_inline_allowed_nodes_only():
    assert (
        render(
            inline_case("值班\n[明细](https://alerts.invalid/report/day)", "告警"),
            DOMAINS,
            ["禁止"],
        )
        == "告警 值班\n明细 https://alerts.invalid/report/day "
    )
    with pytest.raises(ApiError):
        render(inline_case("止", "禁"), DOMAINS, ["禁止"])
    with pytest.raises(ValidationError):
        NotifyInline.model_validate(
            {
                "kind": "inline_ast",
                "inline_markdown": "x",
                "subject": "",
                "variables": {"unexpected": "extra"},
            }
        )


@pytest.mark.parametrize(
    "raw",
    [
        "[[嵌套]](https://alerts.invalid)",
        "![图片](https://alerts.invalid)",
        "a\n" * 65,
        "\x00",
        "\r",
        "\t",
        "\u202eabc",
        "ｈｔｔｐｓ：//alerts.invalid",
        "＜b＞",
        "&lt;tag&gt;",
        "禁\n止",
        "禁[止](https://alerts.invalid/a)",
        "[禁](https://alerts.invalid)止",
        "禁 止",
        "禁\u200b止",
        "ht\ntps://alerts.invalid",
        "foo.invalid",
        "<a>",
        "javascript:go",
        "[点](http://alerts.invalid)",
        "[点](https://alerts.invalid.evil.invalid/)",
        "[点](https://sub.alerts.invalid/)",
        "[点](https://alerts.invalid/a/../b)",
        "[点](https://alerts.invalid/a%0d)",
        "[点](https://user@alerts.invalid/)",
        "[点](https://alerts.invalid:443/path)",
        "CONTACT@corp.invalid",
        "1" + "2" * 3 + "\n" + "3" * 7,
        "1 2 3 4 5 6 7 8 9 0 1",
        "１ ２ ３ ４",
        "{1}",
        "${user}",
        "**bold**",
        "`code`",
        "ql2_\nsvc_abc",
        "[服务](https://alerts.invalid/private/123456)",
    ],
)
def test_six_inline_checks(raw):
    with pytest.raises(ApiError):
        render(inline_case(raw), DOMAINS, ["禁止"])


def test_no_wider_target_or_strategy():
    body = payload()
    t = body["auth_envelope"]["service_targets"][0]
    for n in range(1, 20):
        person = deepcopy(t)
        person.update(recipient_ref=f"item{n}", channel_coords={"wecom_app": f"target{n}"})
        body["auth_envelope"]["service_targets"].append(person)
    NotifySend.model_validate(body)
    body["auth_envelope"]["service_targets"].append(dict(t, recipient_ref="extra"))
    with pytest.raises(ValidationError):
        NotifySend.model_validate(body)
    for channels in (["wecom_app"] * 2, ["sms", "email"], ["wecom_bot", "sms", "email", "webhook"]):
        sample = payload()
        sample["strategy"].update(mode="parallel", ordered_channels=channels)
        with pytest.raises(ValidationError):
            NotifySend.model_validate(sample)
