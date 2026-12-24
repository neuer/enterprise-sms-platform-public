"""通过顶层 ASGI 实施完整的五个工具调用和意图竞争。"""

from __future__ import annotations

import asyncio
import base64
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from app.channels.reference import Reference
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.core.errors import ApiError
from app.main import create_app, get_settings, wrap_fastapi_with_exact_mcp
from app.mcp import actions
from app.mcp.actions import diagnose, refused
from app.mcp.wire import CAPABILITIES, DIAGNOSE, PREVIEW, SEND, TEMPLATES, valid
from app.notify.release import disabled_flags
from app.services.notify import orders
from app.services.notify.contracts import NotifySend
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_fixtures import Lab
from tests.integration.notify_fixtures import lab as lab
from tests.integration.notify_sms_fixtures import sms_lab
from tests.integration.test_notify_delivery_postgres import Run
from tests.integration.test_notify_delivery_postgres import run as run
from tests.integration.test_notify_host_postgres import facts, setup
from tests.integration.test_notify_orders_postgres import channel_keys as channel_keys
from tests.integration.test_notify_orders_postgres import payload, refresh_leases
from tests.integration.test_notify_parallel_postgres import switches
from tests.test_notify_mcp import headers, message

pytestmark = [
    SECURITY_SESSION_POSTGRES_MARK,
    pytest.mark.asyncio,
    pytest.mark.usefixtures("channel_keys"),
]


@asynccontextmanager
async def client(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, verify_only: bool = False
) -> AsyncIterator[httpx.AsyncClient]:
    enabled = {
        "mcp",
        "channel",
        "publisher",
        "rest_v2",
        "sms_bridge" if verify_only else "approval",
    }
    config = get_settings().model_copy(
        update={
            "notify_flags": disabled_flags() | dict.fromkeys(enabled, True),
            "notify_approved_flags": frozenset(enabled),
            "notify_mcp_hosts": "mock.invalid",
        }
    )
    path = tmp_path / "cursor"
    path.touch(mode=0o600)
    path.write_bytes(base64.b64encode(os.urandom(32)))
    monkeypatch.setattr("app.mcp.catalog._KEY", path)
    gateway = wrap_fastapi_with_exact_mcp(create_app(config))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gateway), base_url="http://mock.invalid"
    ) as http:
        await refresh_leases(lab)
        yield http


async def invoke(
    http: httpx.AsyncClient, lab: Lab, name: str, body: dict[str, Any], *, error: bool = False
) -> dict[str, Any]:
    key = lab.key.get_secret_value()
    r = await http.post(
        "/mcp", headers=headers(key, name=name), json=message(name=name, args=body, rid="A" * 98)
    )
    assert r.status_code == 200 and len(r.content) <= 7900
    assert all(v not in r.text for v in (key, "privatecoord", "privatevariable", "intent_token"))
    info = r.json()["result"]
    out = info["structuredContent"]
    assert info["isError"] == error, out.get("error_code")
    assert valid(name, "output", out)
    return out


async def test_verify_only_offers_realtime_in_both_protocols(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """审批关闭且免审线为零时仍允许验证码，但不应列出批量车道。"""
    await sms_lab(lab, monkeypatch, free=0)
    lab.settings.notify_flags["approval"] = False
    async with client(lab, tmp_path, monkeypatch, verify_only=True) as http:
        found = await invoke(http, lab, CAPABILITIES, {})
        templates = await invoke(http, lab, TEMPLATES, {})
    with audit_principal_scope(), correlation_scope():
        actor = await lab.auth("discover")
        rest = await orders.capabilities(actor, settings=lab.settings)
        visible = await orders.templates(actor, settings=lab.settings)
    assert rest.allowed_categories == found["allowed_categories"] == ["verify"]
    assert rest.allowed_channels == found["allowed_channels"] == ["sms"]
    assert rest.allowed_lanes == found["allowed_lanes"] == ["realtime"]
    assert rest.max_recipients == 1
    assert (
        [r.category for r in visible.items]
        == [r["category"] for r in templates["items"]]
        == ["verify"]
    )


async def test_discovery_excludes_missing_host_and_unavailable_approval(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无宿主主体不能使用注入变量。关闭审批后人数受免审线上限约束。"""
    await lab.write(
        "policy.advance",
        **lab.proposal(version=2, owner_generation=1, max_recipients=20, free_limit=3),
    )
    await lab.write(
        "template.create",
        template_id=2,
        version=1,
        channel="wecom_app",
        category="notice",
        source="宿主通知 {1}",
        variables=[dict(name="who", pos=1, max_len=30, source="host_injected")],
    )
    async with client(lab, tmp_path, monkeypatch) as http:
        tools = await invoke(http, lab, TEMPLATES, {})
    with audit_principal_scope(), correlation_scope():
        actor = await lab.auth("discover")
        config = get_settings().model_copy(
            update={"notify_flags": disabled_flags() | {"rest_v2": True}}
        )
        rest = await orders.capabilities(actor, settings=config)
        visible = await orders.templates(actor, settings=config)
        assert rest.max_recipients == 3
        config.notify_flags["approval"] = True
        assert (await orders.capabilities(actor, settings=config)).max_recipients == 20
    assert [r.template_id for r in visible.items] == [1]
    assert tools["items"] == []


async def test_five_tools_and_rest_share_claims(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issuer, data, checksum = await setup(lab, tmp_path, monkeypatch)
    async with client(lab, tmp_path, monkeypatch) as http:
        found = await invoke(http, lab, CAPABILITIES, {})
        assert found["allowed_channels"] == ["wecom_app"] and found["channel_health"] is None
        rejected = await invoke(http, lab, CAPABILITIES, {"include_health": True}, error=True)
        assert rejected["error_code"] == "POLICY_DENIED"
        found = await invoke(http, lab, TEMPLATES, {"query": "code"})
        assert len(found["items"]) == 1 and found["items"][0]["content_digest"] == checksum
        preview = await invoke(http, lab, PREVIEW, {k: v for k, v in data.items() if k != "biz_id"})
        assert preview["plan_digest"] == issuer.fields["plan_digest"]
        assert await facts(lab) == (0, 0, 0, 0, 0)
        await refresh_leases(lab)
        confirm = await invoke(http, lab, SEND, data)
        assert confirm["accepted"] and confirm["allowed_action"] == "WAIT_HUMAN"
        assert await invoke(http, lab, SEND, data) == confirm
        order_no = confirm["order_no"]
        for body in (dict(order_no=order_no), dict(biz_id=data["biz_id"])):
            out = await invoke(http, lab, DIAGNOSE, body)
            assert out["query_outcome"] == "FOUND" and out["order_no"] == order_no
            assert out["legs"][0]["status"] == "blocked_approval"
        out = await invoke(http, lab, DIAGNOSE, dict(order_no=order_no, known_state_version=1))
        assert out["query_outcome"] == "UNCHANGED_STATE_VERSION" and not out["legs"]
        assert await facts(lab) == (1, 1, 1, 1, 1)
        r = await http.get(
            "/api/v2/notify/messages/" + order_no, headers={"X-Api-Key": lab.key.get_secret_value()}
        )
        assert r.status_code == 200 and r.json()["order_no"] == order_no


async def test_signed_catalog_paging(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for tid in range(10, 16):
        await lab.write(
            "template.create",
            template_id=tid,
            version=1,
            channel="wecom_app",
            category="notice",
            source="测试 {1}",
            variables=[dict(name="id", source="validated_id_regex", pos=1, max_len=30)],
        )
    async with client(lab, tmp_path, monkeypatch) as http:
        args: dict[str, Any] = {"limit": 1}
        for tid in range(10, 13):
            out = await invoke(http, lab, TEMPLATES, args)
            assert [v["template_id"] for v in out["items"]] == [tid]
            if tid < 12:
                assert out["truncated"]
                args["cursor"] = out["next_cursor"]
                denied = await invoke(http, lab, TEMPLATES, args | {"limit": 2}, error=True)
                assert denied["error_code"] == "INVALID_INPUT"
            else:
                assert not out["truncated"] and out["next_cursor"] is None


@pytest.mark.parametrize("recipients", [15, 20])
async def test_diagnosis_distinguishes_full_and_capped_third_page(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recipients: int
) -> None:
    """第三页不能再翻页，但恰好三十腿和仍有剩余必须可区分。"""
    switches(lab)
    await lab.write(
        "policy.advance",
        **lab.proposal(
            version=2,
            owner_generation=1,
            channels=["wecom_app", "email"],
            max_recipients=20,
            free_limit=0,
            email_domains=["recipient.invalid"],
        ),
    )
    await lab.write(
        "template.create",
        template_id=1,
        version=1,
        channel="email",
        category="notice",
        source="通知 {1}",
        variables=[dict(name="code", pos=1, max_len=25, source="validated_id_regex")],
    )
    data = payload()
    data["strategy"].update(mode="parallel", ordered_channels=["wecom_app", "email"])
    data["auth_envelope"]["service_targets"] = [
        {
            "recipient_ref": f"team-{i}",
            "channel_coords": {"wecom_app": f"member{i}", "email": f"member{i}@recipient.invalid"},
        }
        for i in range(recipients)
    ]
    await refresh_leases(lab)
    with audit_principal_scope(), correlation_scope():
        receipt = await orders.send(
            await lab.auth(), NotifySend.model_validate(data), settings=lab.settings
        )
    assert receipt.overall_status == "pending_approval" and len(receipt.legs) == recipients * 2
    async with client(lab, tmp_path, monkeypatch) as http:
        args: dict[str, Any] = {"order_no": receipt.order_no}
        for page in range(1, 4):
            result = await invoke(http, lab, DIAGNOSE, args)
            assert [leg["channel"] for leg in result["legs"]] == ["wecom_app", "email"] * 5
            assert result["allowed_action"] == "WAIT_HUMAN"
            assert bool(result["next_cursor"]) == (page < 3)
            assert result["truncated"] == (page * 10 < len(receipt.legs))
            args["cursor"] = result["next_cursor"]
            if page == 1:
                absent = {"biz_id": "no-such-diagnosis"}
                missing = await invoke(http, lab, DIAGNOSE, absent)
                assert missing["query_outcome"] == "NOT_FOUND_NEVER_SEEN"
                wrong = await invoke(
                    http, lab, DIAGNOSE, dict(absent, cursor=args["cursor"]), error=True
                )
                assert wrong["error_code"] == "INVALID_INPUT"


async def due(lab: Lab) -> None:
    async with lab.db.begin() as db:
        await db.execute(
            text("""
          UPDATE notify_intent_guard SET next_lookup_at=clock_timestamp()-interval '1 s'
            WHERE app_id=:a
        """),
            {"a": lab.aid},
        )


async def test_query_cas_and_remaining(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await lab.write(
        "template.create",
        template_id=3,
        version=1,
        channel="wecom_app",
        category="notice",
        source="工单 {1}",
        variables=[dict(name="code", source="validated_id_regex", pos=1, max_len=18)],
    )
    data = payload()
    data["content_spec"].update(template_id=3, variables={"code": "sample-id"})
    async with client(lab, tmp_path, monkeypatch) as http:
        sent = await invoke(http, lab, SEND, data)
        assert sent["allowed_action"] == "LOOKUP_ONLY"
        assert sent["remaining_attempts"] == 3 and sent["retry_after_s"] == 5
        args = {"order_no": sent["order_no"]}
        early = await invoke(http, lab, DIAGNOSE, args)
        assert not early["legs"] and early["remaining_attempts"] == 3

        async def query():
            with audit_principal_scope(), correlation_scope():
                actor = await lab.auth("query", mcp=True)
                return (await diagnose(1, actor, args)).values

        # 首次真实等待 PG 五秒门槛，以后在可销毁合成库单独推进控制行时钟。
        await asyncio.sleep(5.05)
        for remain, delay in ((2, 15), (1, 60), (0, None)):
            await due(lab)
            results = await asyncio.gather(query(), query(), query())
            assert sum(bool(x["legs"]) for x in results) == 1
            assert {x["remaining_attempts"] for x in results} == {remain}
            assert results[0]["retry_after_s"] == delay
        assert (await query())["allowed_action"] == "STOP"


async def _queued_order(sample: Lab) -> str:
    await sample.write(
        "policy.advance",
        **sample.proposal(version=2, owner_generation=1, max_recipients=12, free_limit=12),
    )
    data = payload()
    data["auth_envelope"]["service_targets"] = [
        {"recipient_ref": f"team-{i}", "channel_coords": {"wecom_app": f"member{i}"}}
        for i in range(12)
    ]
    await refresh_leases(sample)
    with audit_principal_scope(), correlation_scope():
        receipt = await orders.send(await sample.auth(), NotifySend.model_validate(data))
    assert receipt.overall_status == "queued"
    return receipt.order_no


async def test_diagnosis_charges_only_a_consistent_page(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """父单并发推进。已读父单和明细不一致要回滚扣次，重读后按新版本签发可用游标。"""
    sample = run.lab
    args = {"order_no": await _queued_order(sample)}
    clock = actions._now

    async def advance(db):
        nonlocal tick
        tick -= 1
        if tick == 0:
            async with sample.db.begin() as writer:
                await writer.execute(text("SET LOCAL lock_timeout='500ms'"))
                await writer.execute(
                    text("""UPDATE notify_order SET state_version=state_version+1
                            WHERE order_no=:order_no"""),
                    args,
                )
        return await clock(db)

    async with client(sample, tmp_path, monkeypatch) as http:
        await asyncio.sleep(5.05)
        with monkeypatch.context() as patch:
            patch.setattr(actions, "_now", advance)
            tick = 2
            failed = await invoke(http, sample, DIAGNOSE, args, error=True)
            assert tick == 0 and failed["error_code"] == "UNAVAILABLE"
            tick = 1
            first = await invoke(http, sample, DIAGNOSE, args)
            assert tick == -1 and first["remaining_attempts"] == 2
        second = await invoke(http, sample, DIAGNOSE, dict(args, cursor=first["next_cursor"]))
        assert len(second["legs"]) == 2 and second["state_version"] == first["state_version"]
        assert second["remaining_attempts"] == 2


async def test_active_diagnosis_tracks_legs_without_parent_version_change(
    run: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """分腿先于父单变化。旧游标不得拼接新快照，下一次到期查询须返回新结果。"""
    sample = run.lab
    args = {"order_no": await _queued_order(sample)}
    async with sample.db.begin() as db:
        ref = (
            await db.execute(
                text("""
            UPDATE notify_outbox w SET status='published',next_check_at=now()+interval '60 sec'
              FROM notify_leg l JOIN notify_order o USING(order_id)
             WHERE w.resource_id=l.leg_id AND o.order_no=:order_no AND l.leg_ordinal=1
             RETURNING w.id,w.resource_id,w.generation
        """),
                args,
            )
        ).one()
    async with client(sample, tmp_path, monkeypatch) as http:
        await asyncio.sleep(5.05)
        first = await invoke(http, sample, DIAGNOSE, args)
        assert first["remaining_attempts"] == 2 and first["legs"][0]["status"] == "ready"
        continuation = dict(args, cursor=first["next_cursor"])
        second = await invoke(http, sample, DIAGNOSE, continuation)
        assert len(second["legs"]) == 2 and second["remaining_attempts"] == 2
        assert await run.delivery.run(Reference(*ref)) == "accepted_by_provider"
        with audit_principal_scope(), correlation_scope():
            changed = await orders.query(await sample.auth("query"), order_no=args["order_no"])
        assert changed.state_version == first["state_version"]
        assert changed.legs[0].status == "accepted_by_provider"
        stale = await invoke(http, sample, DIAGNOSE, continuation, error=True)
        assert stale["error_code"] == "INVALID_INPUT"
        early = await invoke(http, sample, DIAGNOSE, args)
        assert not early["legs"] and early["remaining_attempts"] == 2
        await due(sample)
        fresh = await invoke(
            http, sample, DIAGNOSE, dict(args, known_state_version=changed.state_version)
        )
        assert fresh["query_outcome"] == "FOUND" and fresh["remaining_attempts"] == 1
        assert fresh["legs"][0]["status"] == changed.legs[0].status
        assert run.wire.operations == ["token", "application"]


async def test_one_fix_one_retry_then_order(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issuer, data, _ = await setup(lab, tmp_path, monkeypatch)
    async with client(lab, tmp_path, monkeypatch) as http:
        body = NotifySend.model_validate(data)

        async def single(code: str):
            with audit_principal_scope(), correlation_scope():
                actor = await lab.auth(mcp=True)
                return (await refused(actor, body, ApiError(422, code, "test", None))).values

        for name, code in (
            ("FIX_INPUT", "VALIDATION_ERROR"),
            ("RETRY_SAME", "NOTIFY_BACKPRESSURE"),
        ):
            rows = await asyncio.gather(*(single(code) for _ in range(3)))
            assert sorted(r["allowed_action"] for r in rows) == [name, "STOP", "STOP"]
        assert await facts(lab) == (0, 0, 1, 0, 0)
        await refresh_leases(lab)
        sent = await invoke(http, lab, SEND, data)
        assert sent["allowed_action"] == "WAIT_HUMAN"
        assert await facts(lab) == (1, 1, 1, 1, 1)


async def test_unknown_commit_no_recovery_send(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issuer, data, _ = await setup(lab, tmp_path, monkeypatch)
    async with client(lab, tmp_path, monkeypatch) as http:
        with audit_principal_scope(), correlation_scope():
            actor = await lab.auth(mcp=True)
            row = await refused(
                actor,
                NotifySend.model_validate(data),
                ApiError(503, "ACCEPTANCE_UNKNOWN", "test", None),
            )
            assert row.values["allowed_action"] == "LOOKUP_ONLY"
        await invoke(http, lab, SEND, data, error=True)
        for n in range(3):
            await due(lab)
            outcome = await invoke(http, lab, DIAGNOSE, dict(biz_id=data["biz_id"]))
            assert outcome["allowed_action"] == ("STOP_ESCALATE" if n == 2 else "LOOKUP_ONLY")
        assert await facts(lab) == (0, 0, 1, 0, 0)
