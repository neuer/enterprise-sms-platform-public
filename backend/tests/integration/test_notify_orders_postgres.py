"""真实 API、鉴权和受理角色。只在新建测试库内使用一次性合成值。"""

from __future__ import annotations

import asyncio
import base64
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from sqlalchemy import text

from app.core.audit import audit_uuid_ref
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.core.errors import ApiError
from app.main import create_app, get_settings
from app.notify.envelope import CHANNEL, Envelope, target_aad, unseal
from app.notify.plan import decode
from app.notify.pressure import record
from app.notify.release import disabled_flags
from app.services.notify import orders
from app.services.notify.contracts import NotifyPreview, NotifySend
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_fixtures import Lab
from tests.integration.notify_fixtures import lab as lab

pytestmark = [SECURITY_SESSION_POSTGRES_MARK, pytest.mark.asyncio]
ROOT = "/api/v2/notify"


@pytest.fixture(autouse=True)
async def healthy(lab: Lab) -> None:
    await refresh_leases(lab)


async def refresh_leases(lab: Lab) -> None:
    """ASGITransport 不启动 lifespan，显式产生一次独立监控进程心跳。"""
    async with lab.db.begin() as db:
        await record(db, "control", (True, True))
        await record(db, "broker", (True, True))


def payload(**kw: Any) -> dict[str, Any]:
    return dict(
        {
            "biz_id": "incident-" + audit_uuid_ref(uuid4()),
            "auth_envelope": {
                "mode": "service_direct",
                "intent_id": "intent-" + audit_uuid_ref(uuid4()),
                "service_targets": [
                    {"recipient_ref": "duty-a", "channel_coords": {"wecom_app": "secretcoord"}}
                ],
            },
            "category": "notice",
            "lane": "bulk",
            "strategy": {
                "mode": "single",
                "ordered_channels": ["wecom_app"],
                "allow_sms": False,
                "max_sms_segments": 0,
            },
            "content_spec": {
                "kind": "template",
                "template_kind": "group_v2",
                "template_id": 1,
                "template_version": 1,
                "variables": {"code": "privatevariable"},
            },
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        },
        **kw,
    )


@pytest.fixture
def channel_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> X25519PrivateKey:
    private = X25519PrivateKey.generate()
    for name, data in (
        ("_BINDING", os.urandom(32)),
        ("_PUBLIC", private.public_key().public_bytes_raw()),
    ):
        key = tmp_path / name
        key.touch(mode=0o600)
        key.write_bytes(base64.b64encode(data))
        monkeypatch.setattr("app.services.notify.planning." + name, key)
    return private


async def counts(lab: Lab) -> dict[str, int]:
    names = (
        "notify_order",
        "notify_leg",
        "notify_outbox",
        "notify_target_pacer",
        "notify_leg_target_secret",
        "notify_idempotency",
        "notify_intent_guard",
        "notify_intent_biz_map",
        "notify_order_jti",
        "sms_batch",
        "usage_reservation",
        "outbox_event",
    )
    async with lab.db.connect() as db:
        return {
            n: int((await db.execute(text("SELECT count(*) FROM " + n))).scalar_one())
            for n in names
        }


async def test_preview_race_and_recovery(lab: Lab, channel_keys: X25519PrivateKey) -> None:
    data = payload()
    body = NotifySend.model_validate(data)
    start = await counts(lab)
    with audit_principal_scope(), correlation_scope():
        actor = await lab.auth()
        preview = await orders.preview(
            actor, NotifyPreview.model_validate({k: v for k, v in data.items() if k != "biz_id"})
        )
        assert preview.valid and not preview.estimated_sms_segments and await counts(lab) == start
        receipts = await asyncio.gather(*(orders.send(actor, body) for _ in range(8)))
        assert all(r == receipts[0] for r in receipts)
        first = receipts[0]
        assert await orders.query(actor, order_no=first.order_no) == first
        assert await orders.query(actor, biz_id=body.biz_id) == first
        final = await counts(lab)
        assert all(final[n] == start[n] + int(n.startswith("notify_")) for n in start)
        async with lab.db.connect() as db:
            row = (
                (
                    await db.execute(
                        text("""SELECT o.app_id,o.order_id,o.owner_auth_generation,
                o.policy_version,o.plan_digest,l.channel,l.provider_bucket_id,t.*
                FROM notify_order o JOIN notify_leg l USING(order_id)
                JOIN notify_leg_target_secret t USING(leg_id) WHERE o.order_no=:num"""),
                        {"num": first.order_no},
                    )
                )
                .mappings()
                .one()
            )
            assert row["plan_digest"] == preview.plan_digest
            envelope = Envelope(
                row["target_nonce"], row["target_ciphertext"], row["wrapped_target_dek"]
            )
            aad = target_aad(dict(row, aad_version=1))
            plain = decode(unseal(channel_keys, envelope, aad, CHANNEL))
            assert plain == {
                "version": 1,
                "target": "secretcoord",
                "rendered": "测试通知 privatevariable",
            }
            for name in (*start, "audit_log"):
                leak = await db.scalar(
                    text(
                        "SELECT EXISTS (SELECT FROM "
                        + name
                        + " r WHERE to_jsonb(r)::text ~ :pattern)"
                    ),
                    {
                        "pattern": "secretcoord|privatevariable|测试通知|"
                        + lab.key.get_secret_value()
                    },
                )
                assert not leak, name
        for changed in ("target", "content", "biz", "intent"):
            variant = payload()
            variant["biz_id"] = body.biz_id if changed != "biz" else "another"
            if changed != "intent":
                variant["auth_envelope"]["intent_id"] = body.auth_envelope.intent_id
            if changed == "target":
                variant["auth_envelope"]["service_targets"][0]["channel_coords"]["wecom_app"] = (
                    "another"
                )
            if changed == "content":
                variant["content_spec"]["variables"]["code"] = "changed"
            with pytest.raises(ApiError) as err:
                await orders.send(actor, NotifySend.model_validate(variant))
            assert err.value.status_code == 409 and err.value.detail is None
        assert await counts(lab) == final


async def test_cross_principal_collision(lab: Lab, channel_keys: X25519PrivateKey) -> None:
    body = NotifySend.model_validate(payload())
    with audit_principal_scope(), correlation_scope():
        first = await orders.send(await lab.auth(), body)
        pid = str(uuid4())
        await lab.write(
            "principal.create",
            **lab.proposal(principal_id=pid, policy_id=str(uuid4())),
            kind="standard_service",
            name="second",
            owner_id=lab.people[0].account_id,
        )
        key = await lab.write(
            "credential.create",
            principal_id=pid,
            owner_generation=1,
            credential_id=str(uuid4()),
            scopes=["send", "query"],
            ttl_seconds=900,
        )
        assert key
        other = await lab.auth(key=key)
        with pytest.raises(ApiError) as err:
            await orders.send(other, body)
        assert err.value.status_code == 409 and err.value.detail is None
        for field, value in (("biz_id", body.biz_id), ("order_no", first.order_no)):
            with pytest.raises(ApiError) as hidden:
                await orders.query(other, **{field: value})
            assert hidden.value.status_code == 404 and hidden.value.detail is None


async def test_six_operations_and_raw_body(lab: Lab, channel_keys: X25519PrivateKey) -> None:
    config = get_settings().model_copy(
        update={
            "notify_flags": {**disabled_flags(), "rest_v2": True},
            "notify_approved_flags": frozenset({"rest_v2"}),
        }
    )
    app = create_app(config)
    body = payload()
    secret = lab.key.get_secret_value()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost" + ROOT + "/",
        headers={"X-Api-Key": secret},
    ) as client:
        for path in ["capabilities", "templates"]:
            result = await client.get(path)
            assert result.status_code == 200, result.text
            assert "privatevariable" not in result.text and "测试通知" not in result.text
        preview = {k: v for k, v in body.items() if k != "biz_id"}
        await refresh_leases(lab)
        assert (await client.post("preview", json=preview)).status_code == 200
        await refresh_leases(lab)
        result = await client.post("messages", json=body)
        assert result.status_code == 200, result.text
        receipt = result.json()
        for route in ["messages/" + receipt["order_no"], "messages?biz_id=" + body["biz_id"]]:
            lookup = await client.get(route)
            assert lookup.status_code == 200 and lookup.json() == receipt
        for raw in [
            b'{"badprivate":0,"badprivate":1}',
            b'{"badprivate":0}',
            b'{"badprivate":3.14}',
        ]:
            fault = await client.post(
                "messages", content=raw, headers={"Content-Type": "application/json"}
            )
            assert fault.status_code == 422 and "badprivate" not in fault.text
        assert (await client.get("messages?biz_id=a&biz_id=b")).status_code == 422
        bad = await client.get("templates", headers={"Authorization": "Bearer bad"})
        assert bad.status_code == 401 and secret not in bad.text


@pytest.mark.parametrize("recovery_down", [False, True])
@pytest.mark.parametrize("committed", [False, True])
async def test_commit_unknown_only_looks_up(
    lab: Lab,
    channel_keys: X25519PrivateKey,
    monkeypatch: pytest.MonkeyPatch,
    committed: bool,
    recovery_down: bool,
) -> None:
    from contextlib import asynccontextmanager

    from app.core.auth.notify import notify_pool

    pool = notify_pool("accept")
    begin = pool.begin
    calls = 0

    @asynccontextmanager
    async def uncertain():
        nonlocal calls
        calls += 1
        if calls == 1:
            async with begin() as db:
                yield db
                if not committed:
                    raise ConnectionResetError()
            raise ConnectionResetError()
        if recovery_down:
            raise ConnectionResetError()
        async with begin() as db:
            yield db

    monkeypatch.setattr(pool, "begin", uncertain)
    with audit_principal_scope(), correlation_scope():
        actor = await lab.auth()
        body = NotifySend.model_validate(payload())
        before = await counts(lab)
        if committed and not recovery_down:
            result = await orders.send(actor, body)
            assert result.order_no and result.overall_status == "queued"
        else:
            with pytest.raises(ApiError) as err:
                await orders.send(actor, body)
            assert err.value.code == "ACCEPTANCE_UNKNOWN"
        assert calls == 2
        monkeypatch.setattr(pool, "begin", begin)
        if committed and recovery_down:
            found = await orders.query(actor, biz_id=body.biz_id)
            assert found.order_no and found.overall_status == "queued"
        final = await counts(lab)
        assert final["notify_order"] - before["notify_order"] == int(committed)
        assert final["notify_outbox"] - before["notify_outbox"] == int(committed)


async def test_queue_refusals_and_stale_authority(lab: Lab, channel_keys: X25519PrivateKey) -> None:
    from dataclasses import replace

    with audit_principal_scope(), correlation_scope():
        actor = await lab.auth()
        data = payload()
        body = NotifySend.model_validate(data)
        before = await counts(lab)
        for field, value in (
            ("kind", "ai_agent"),
            ("initiator_required", True),
            ("channels", frozenset()),
            ("categories", frozenset()),
            ("free_limit", 0),
            ("lanes", frozenset({"realtime"})),
            ("generation", actor.generation + 1),
        ):
            with pytest.raises(ApiError) as err:
                await orders.send(replace(actor, **{field: value}), body)
            assert err.value.status_code == 403
        data["content_spec"]["template_version"] = 2
        with pytest.raises(ApiError) as err:
            await orders.send(actor, NotifySend.model_validate(data))
        assert err.value.status_code == 403
        await lab.write("template.disable", template_id=1, version=1, channel="wecom_app")
        with pytest.raises(ApiError) as err:
            await orders.send(actor, body)
        assert err.value.status_code == 403 and before == await counts(lab)


async def test_pressure_preserves_first_and_denies_preview(
    lab: Lab, channel_keys: X25519PrivateKey
) -> None:
    data = payload()
    body = NotifySend.model_validate(data)
    estimate = NotifyPreview.model_validate({k: v for k, v in data.items() if k != "biz_id"})
    with audit_principal_scope(), correlation_scope():
        actor = await lab.auth()
        first = await orders.send(actor, body)
        baseline = await counts(lab)
        async with lab.db.begin() as db:
            await record(db, "control", (False, True))
        assert await orders.query(actor, biz_id=body.biz_id) == first
        assert await orders.send(actor, body) == first
        for action in (
            lambda: orders.preview(actor, estimate),
            lambda: orders.send(actor, NotifySend.model_validate(payload())),
        ):
            with pytest.raises(ApiError) as denied:
                await action()
            assert denied.value.status_code == 503 and denied.value.headers["Retry-After"] == "3"
        assert await counts(lab) == baseline
        async with lab.db.begin() as db:
            await record(db, "control", (True, True))
        short = NotifySend.model_validate(
            payload(expires_at=(datetime.now(UTC) + timedelta(seconds=4)).isoformat())
        )
        with pytest.raises(ApiError) as late:
            await orders.send(actor, short)
        assert late.value.status_code == 429 and late.value.code == "BACKLOG_EXCEEDS_TTL"
        assert await counts(lab) == baseline


async def test_callback_threshold_exactly_200(lab: Lab, channel_keys: X25519PrivateKey) -> None:
    from app.notify.pressure import require_capacity

    with audit_principal_scope(), correlation_scope():
        order = await orders.send(await lab.auth(), NotifySend.model_validate(payload()))
    async with lab.db.connect() as db:
        stmt = text("""INSERT INTO notify_callback_task(task_id,order_id,app_id,event_kind,
                 result_version,callback_config_ver,callback_key_version,url_sha256,
                 secret_cipher_sha256,payload_digest,overall_status,status,next_retry_at)
             SELECT gen_random_uuid(),order_id,app_id,'order.late_corrected',seq,
                 1,1,repeat('a',64),repeat('a',64),repeat('a',64),'delivered','pending',now()
             FROM notify_order,generate_series(CAST(:low AS integer),CAST(:high AS integer)) seq
             WHERE order_no=:number""")
        await db.execute(
            text("""UPDATE notify_callback_task SET status='delivered',
              finished_at=now(),next_retry_at=NULL,lease_id=NULL,lease_until=NULL,invoke_started_at=NULL
              WHERE status NOT IN ('delivered','dead')""")
        )
        await db.execute(stmt, {"low": 2, "high": 200, "number": order.order_no})
        await require_capacity(db)
        await db.execute(stmt, {"low": 201, "high": 201, "number": order.order_no})
        with pytest.raises(ApiError) as e:
            await require_capacity(db)
        assert e.value.status_code == 503
        await db.rollback()


async def test_dynamic_backlog_refresh(lab: Lab, channel_keys: X25519PrivateKey) -> None:
    from app.core.auth.notify import notify_pool
    from app.notify.backlog import refresh

    with audit_principal_scope(), correlation_scope():
        row = await orders.send(await lab.auth(), NotifySend.model_validate(payload()))
    async with notify_pool("accept").begin() as db:
        count = text(
            "SELECT queued_count FROM notify_bucket_backlog WHERE scope_kind='app' AND scope_id=:id"
        )
        key = {"id": str(lab.aid).zfill(20)}
        assert await db.scalar(count, key) == 1
        await db.execute(
            text("""UPDATE notify_leg SET status='cancelled' WHERE order_id=
                   (SELECT order_id FROM notify_order WHERE order_no=:number)"""),
            {"number": row.order_no},
        )
        assert await refresh(db) >= 3
        assert await db.scalar(count, key) == 0
        assert await refresh(db) == 0


async def test_replay_needs_no_new_envelope(
    lab: Lab, channel_keys: X25519PrivateKey, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同参重放只读已落单的回执，不需要重新装配通道密文。"""
    request = NotifySend.model_validate(payload())
    with audit_principal_scope(), correlation_scope():
        subject = await lab.auth()
        first = await orders.send(subject, request)
        original = await counts(lab)

        def unexpected_seal(*args: object, **kwargs: object) -> None:
            pytest.fail("repeated order should not be sealed again")

        monkeypatch.setattr(orders, "_seal", unexpected_seal)
        assert await orders.send(subject, request) == first
        changed = request.model_dump()
        changed["content_spec"]["variables"]["code"] = "changed"
        with pytest.raises(ApiError) as error:
            await orders.send(subject, NotifySend.model_validate(changed))
        assert error.value.status_code == 409
        assert await counts(lab) == original
