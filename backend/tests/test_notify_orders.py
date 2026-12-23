"""精确 REST 操作、依赖和预算覆盖。"""

from __future__ import annotations

import asyncio
import re
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.errors import ApiError
from app.main import create_app, get_settings
from app.notify import admission, release
from app.services.notify.contracts import NotifySend
from tests.integration.test_notify_orders_postgres import payload


def active():
    return get_settings().model_copy(
        update={
            "notify_flags": {**release.disabled_flags(), "rest_v2": True},
            "notify_approved_flags": frozenset({"rest_v2"}),
        }
    )


def test_enabled_exact_operations_and_security():
    base = create_app().openapi()
    assert not any(p.startswith("/api/v2/") for p in base["paths"])
    app = create_app(active())
    enabled = app.openapi()
    assert {p: v for p, v in enabled["paths"].items() if not p.startswith("/api/v2/")} == base[
        "paths"
    ]
    expected = {
        ("capabilities", "get"): "discover",
        ("templates", "get"): "templates",
        ("preview", "post"): "preview",
        ("messages", "post"): "send",
        ("messages", "get"): "query",
        ("messages/{order_no}", "get"): "query",
    }
    ops = {}
    from app.api.notify import router

    for route in router.routes:
        tail = route.path.removeprefix("/api/v2/notify/")
        [dependency] = route.dependant.dependencies
        [scheme] = dependency.dependencies
        assert scheme.call.scheme_name == "NotifyApiKey"
        for method in route.methods:
            assert enabled["paths"][route.path][method.lower()]["security"] == [
                {"NotifyApiKey": []}
            ]
            ops[tail, method.lower()] = dependency.call.__name__.removeprefix("notify_require_")
        if "POST" in route.methods:
            assert route.endpoint.__audited_action__ in ("notify.send", "notify.preview")
    assert ops == expected


@pytest.mark.parametrize(
    "key,value",
    [
        ("category", "marketing"),
        ("category", "verify"),
        ("lane", "unknown"),
        ("biz_id", "!"),
        pytest.param("biz_id", "1" * 11, id="phone-shaped-business-id"),
        pytest.param("incident_ref", "ql2_agt_" + ("e" * 48), id="key-shaped-reference"),
        ("order_no", "admin"),
        ("expires_at", "2028-01-01T00:00:00"),
        ("expires_at", "2028-02-31T00:00:00Z"),
        ("expires_at", "2028-01-01T00:00:00+08:60"),
        ("expires_at", "2028-01-01T00:00:00.012345-00:99"),
        ("otp_expires_at", "2028-02-15T00:00:00Z"),
        ("initiator_token", "x" * 32),
        ("auth_envelope.kind", "standard_service"),
        ("auth_envelope.mode", "host_intent_token"),
        ("auth_envelope.service_targets", []),
        pytest.param("auth_envelope.intent_id", "1" * 11, id="phone-shaped-intent-id"),
        ("strategy.allow_sms", True),
        ("strategy.allow_sms", 0),
        ("strategy.max_sms_segments", False),
        ("strategy.max_sms_segments", 1),
        ("strategy.mode", "parallel"),
        ("strategy.ordered_channels", ["email"]),
        ("strategy.ordered_channels", ["wecom_app", "sms"]),
        ("content_spec.variables", {"code": ""}),
        ("content_spec.variables", {"bad key": "x"}),
        ("content_spec.variables", {"code": True}),
        ("content_spec.template_id", True),
        ("content_spec.template_version", 2**31),
        ("content_spec.template_kind", "sms_v1"),
    ],
)
def test_reject_mutations(key, value):
    body = payload()
    target = body
    *parts, last = key.split(".")
    for item in parts:
        target = target[item]
    target[last] = value
    with pytest.raises(ValidationError):
        NotifySend.model_validate(body)


@pytest.mark.parametrize(
    "address",
    ["@all", "ALL", "x|y", "x;y", "x, y", "", "a" * 65, "x@y", "a\nb", "x\tb", "<b>", "x/y"],
)
def test_one_target_not_a_list(address):
    body = payload()
    item = body["auth_envelope"]["service_targets"][0]
    item["channel_coords"]["wecom_app"] = address
    with pytest.raises(ValidationError):
        NotifySend.model_validate(body)


def test_reject_batch_and_do_not_log_raw_values():
    raw = payload()
    parsed = NotifySend.model_validate(raw)
    assert not re.search("privatevariable|secretcoord", repr(parsed))
    target = raw["auth_envelope"]["service_targets"]
    target.append(target[0])
    with pytest.raises(ValidationError):
        NotifySend.model_validate(raw)


@pytest.mark.asyncio
async def test_slots_are_independent_and_cancellation_safe():
    s = admission.Slots()
    async with s.hold("rest_v2"), s.hold("sms_bridge"), s.hold("mcp"):
        with pytest.raises(ApiError) as e:
            async with s.hold("rest_v2"):
                pytest.fail()
        assert e.value.status_code == 429

    async def blocked():
        async with s.hold("mcp"):
            await asyncio.sleep(15)

    t = asyncio.create_task(blocked())
    await asyncio.sleep(0.01)
    assert s.sem_mcp.locked()
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert not any(m.locked() for m in (s.sem_mcp, s.sem_bridge, s.sem_rest_v2))


@pytest.mark.parametrize("head", [(1, release.OLD), (0, None), (2, release.NEW), (1, "bad")])
@pytest.mark.asyncio
async def test_pre_auth_compatibility_rejects_unknown_head_without_new_sql(monkeypatch, head):
    visited = []

    class Fake:
        @asynccontextmanager
        async def connect(self):
            yield self

        async def execute(self, s):
            visited.append(str(s))
            return SimpleNamespace(one=lambda: SimpleNamespace(cnt=head[0], rev=head[1]))

    monkeypatch.setattr(admission, "notify_pool", lambda _: Fake())
    with pytest.raises(ApiError) as err:
        await admission.require_active(active(), "rest_v2")
    assert err.value.status_code == 503 and visited == [release.HEAD_QUERY]


@pytest.mark.asyncio
async def test_dark_expiry_requires_complete_foundation(monkeypatch):
    """关闭全部入口时不允许读旧库的新表，也不能跳过迁移完整性检查。"""
    from app.services.notify import review

    revision = release.OLD
    visited = []

    class Fake:
        @asynccontextmanager
        async def connect(self):
            yield self

        async def execute(self, sql, *args):
            visited.append(str(sql))
            if str(sql) == release.HEAD_QUERY:
                return SimpleNamespace(one=lambda: SimpleNamespace(cnt=1, rev=revision))
            assert str(sql) == release.STEPS_QUERY
            return SimpleNamespace(mappings=lambda: [])

    async def stop(seconds):
        raise asyncio.CancelledError

    async def unexpected(*args):
        pytest.fail("unverified foundation must not process drafts")

    monkeypatch.setattr(admission, "notify_pool", lambda _: Fake())
    monkeypatch.setattr(review, "asyncio", SimpleNamespace(sleep=stop))
    monkeypatch.setattr(review, "expire", unexpected)
    settings = active().model_copy(
        update={"notify_flags": release.disabled_flags(), "notify_approved_flags": frozenset()}
    )
    with pytest.raises(ApiError) as error:
        await admission.require_active(settings, "approval")
    assert error.value.status_code == 404 and not visited
    with pytest.raises(asyncio.CancelledError):
        await review.watch(settings)
    assert visited == [release.HEAD_QUERY]
    visited.clear()
    revision = release.NEW
    with pytest.raises(asyncio.CancelledError):
        await review.watch(settings)
    assert visited == [release.HEAD_QUERY, release.STEPS_QUERY]
