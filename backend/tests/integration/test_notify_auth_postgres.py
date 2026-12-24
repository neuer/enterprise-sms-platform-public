"""合成开通、受理锁、撤权、双人交接和审计原子性。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.auth.notify import lock_subject, notify_pool
from app.core.errors import ApiError
from tests.integration.auth_flow_fixtures import (
    SECURITY_SESSION_POSTGRES_MARK,
)
from tests.integration.auth_flow_fixtures import (
    flow_owner as flow_owner,
)
from tests.integration.notify_fixtures import Lab
from tests.integration.notify_fixtures import lab as lab

pytestmark = [SECURITY_SESSION_POSTGRES_MARK, pytest.mark.asyncio]


async def test_from_empty(lab: Lab) -> None:
    subject = await lab.auth()
    assert subject.protocol == "rest"
    assert await lab.auth(mcp=True) == replace(subject, protocol="mcp")
    assert subject.app.app_id == lab.aid and subject.kind == "standard_service"
    async with notify_pool("accept").begin() as db:
        await lock_subject(db, subject, "send")
    with pytest.raises(ApiError, match="权限"):
        await lab.auth("capabilities:health")
    with pytest.raises(ApiError) as exc:
        await lab.auth(ip="192.0.2.25")
    assert exc.value.code == "IP_NOT_ALLOWED"
    async with lab.db.connect() as db:
        rows = (
            (
                await db.execute(
                    text("""SELECT after_val FROM audit_log
             WHERE action='notify.configure' AND object_id=:aid"""),
                    {"aid": str(lab.aid)},
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 4
        assert all(set(row) == {"op", "xid", "digest"} for row in rows)
        assert lab.key.get_secret_value() not in str(rows) and "测试通知" not in str(rows)


async def test_rotate_and_revoke(lab: Lab) -> None:
    old = await lab.auth()
    new = await lab.write("credential.rotate", credential_id=lab.cid, expected=1, grace=900)
    assert new and old == await lab.auth() and (await lab.auth(key=new)).credential_version == 2
    with pytest.raises(ApiError, match="配置版本"):
        await lab.write("credential.rotate", credential_id=lab.cid, expected=2, grace=10)
    async with notify_pool("accept").begin() as db:
        await lock_subject(db, old, "send")
        task = asyncio.create_task(lab.write("credential.revoke", credential_id=lab.cid))
        for _ in range(100):
            async with lab.db.connect() as inspector:
                if await inspector.scalar(
                    text("""SELECT EXISTS(
                  SELECT FROM pg_stat_activity WHERE usename='sms_auth'
                    AND wait_event_type='Lock' AND cardinality(pg_blocking_pids(pid))>0)""")
                ):
                    break
            await asyncio.sleep(0.02)
        else:
            await asyncio.wait_for(asyncio.shield(task), 0.1)
            pytest.fail("未观察到撤权等待受理锁")
        assert not task.done()
    await task
    for secret in (lab.key, new):
        with pytest.raises(ApiError):
            await lab.auth(key=secret)
    with pytest.raises(ApiError):
        async with notify_pool("accept").begin() as db:
            await lock_subject(db, old, "send")


async def test_handover_requires_two_current_approvers(lab: Lab) -> None:
    old = await lab.auth()
    owner, future, first, second, external = lab.people
    params = {**lab.bound(), "owner_id": future.account_id}
    for invalid in (owner, future, external, lab.admin):
        with pytest.raises(ApiError):
            await lab.write("handover.request", actor=invalid, **params)
    await lab.write("handover.request", actor=first, **params)
    for invalid in (first, external):
        with pytest.raises(ApiError):
            await lab.write("handover.confirm", actor=invalid, **params)
    await lab.write("handover.confirm", actor=second, **params)
    assert (await lab.auth()).generation == 2
    with pytest.raises(ApiError):
        async with notify_pool("accept").begin() as db:
            await lock_subject(db, old, "send")
    with pytest.raises(ApiError):
        await lab.write("handover.request", actor=first, **params)


async def test_failed_audit_and_policy_activation(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = await lab.auth()
    with monkeypatch.context() as scoped:

        async def unavailable(*args: object) -> None:
            raise RuntimeError("audit blocked")

        scoped.setattr("app.services.notify.management.insert_audit", unavailable)
        with pytest.raises(RuntimeError, match="audit blocked"):
            await lab.write("principal.disable", **lab.bound())
    assert await lab.auth() == old
    await lab.write("policy.advance", **lab.proposal(version=2, owner_generation=1))
    assert (await lab.auth()).policy_version == 2
    with pytest.raises(ApiError):
        async with notify_pool("accept").begin() as db:
            await lock_subject(db, old, "query")
    await lab.write("principal.disable", **lab.bound())
    with pytest.raises(ApiError):
        await lab.auth()


async def test_window_expiry_and_short_lived_bearer(lab: Lab) -> None:
    old = await lab.auth()
    new = await lab.write("credential.rotate", credential_id=lab.cid, expected=1, grace=1)
    assert new
    async with lab.db.connect() as db:
        await db.execute(
            text("""SELECT pg_sleep(greatest(0,extract(epoch from
          prev_key_expires_at-clock_timestamp()))+0.01)
            FROM notify_credential WHERE credential_id=:cid"""),
            {"cid": lab.cid},
        )
    with pytest.raises(ApiError):
        await lab.auth()
    with pytest.raises(ApiError):
        async with notify_pool("accept").begin() as db:
            await lock_subject(db, old, "send")
    assert (await lab.auth(key=new)).credential_version == 2
    current = await lab.write("credential.rotate", credential_id=lab.cid, expected=2, grace=900)
    assert current and (await lab.auth(key=current)).credential_version == 3
    long = await lab.write(
        "credential.create",
        **lab.bound(),
        credential_id=str(uuid4()),
        scopes=["query"],
        ttl_seconds=901,
    )
    assert long and (await lab.auth(key=long, scope="query")).scopes == {"query"}
    with pytest.raises(ApiError):
        await lab.auth(key=long, scope="query", mcp=True)
    with pytest.raises(ApiError):
        await lab.auth(key=long, scope="send")


async def test_transfer_changed_at_confirmation(lab: Lab) -> None:
    _, future, first, second, _ = lab.people
    params = {**lab.bound(), "owner_id": future.account_id}
    await lab.write("handover.request", actor=first, **params)
    with pytest.raises(ApiError, match="配置版本"):
        await lab.write("handover.request", actor=second, **params)
    async with lab.db.begin() as db:
        await db.execute(
            text("UPDATE user_account SET status=0 WHERE id=:id"), {"id": first.account_id}
        )
    with pytest.raises(ApiError, match="通知权限"):
        await lab.write("handover.confirm", actor=second, **params)
    assert (await lab.auth()).generation == 1


async def test_grant_disabled_after_auth_and_budget_cas(lab: Lab) -> None:
    who = await lab.auth()
    async with lab.db.connect() as db:
        digest = await db.scalar(
            text("SELECT content_digest FROM notify_app_template_grant WHERE app_id=:id"),
            {"id": lab.aid},
        )
    key = {"channel": "wecom_app", "template_id": 1, "version": 1}

    async def check(value: str) -> None:
        async with notify_pool("accept").begin() as db:
            await lock_subject(
                db,
                who,
                "send",
                templates=(
                    {
                        "kind": "group_v2",
                        "id": 1,
                        "version": 1,
                        "channel": "wecom_app",
                        "digest": value,
                    },
                ),
            )

    await check(digest)
    with pytest.raises(ApiError):
        await check("f" * 64)
    await lab.write("template.disable", **key)
    with pytest.raises(ApiError):
        await check(digest)
    with pytest.raises(ApiError, match="配置版本"):
        await lab.write("budget.advance", version=4, daily_segments=5)
    await lab.write("budget.advance", version=2, daily_segments=50)
    with pytest.raises(ApiError, match="配置版本"):
        await lab.write("budget.advance", version=2, daily_segments=80)
    async with lab.db.connect() as db:
        assert (
            await db.scalar(
                text("SELECT active_version FROM notify_app_budget_active WHERE app_id=:id"),
                {"id": lab.aid},
            )
            == 2
        )


async def test_agent_cannot_rebind_and_current_app_source(lab: Lab) -> None:
    pid, policy = str(uuid4()), str(uuid4())
    await lab.write(
        "principal.create",
        **lab.proposal(principal_id=pid, policy_id=policy),
        kind="ai_agent",
        host_issuer="host",
        name="bot",
        owner_id=lab.people[1].account_id,
    )
    key = await lab.write(
        "credential.create",
        principal_id=pid,
        owner_generation=1,
        credential_id=str(uuid4()),
        scopes=["send"],
        ttl_seconds=300,
    )
    who = await lab.auth(key=key)
    assert key and who.kind == "ai_agent" and who.host_required
    with pytest.raises(DBAPIError):
        async with lab.db.begin() as db:
            await db.execute(
                text("""UPDATE notify_credential SET principal_id=:pid,
              policy_id=:policy,kind='ai_agent' WHERE credential_id=:cid"""),
                {"pid": pid, "policy": policy, "cid": lab.cid},
            )
    async with lab.db.begin() as db:
        await db.execute(
            text("UPDATE app SET allowed_ips=ARRAY['192.0.2.2'] WHERE id=:id"), {"id": lab.aid}
        )
    with pytest.raises(ApiError):
        async with notify_pool("accept").begin() as db:
            await lock_subject(db, who, "send")
    with pytest.raises(ApiError):
        await lab.auth(key=key)


async def test_callback_rotation_and_admin_rights(lab: Lab) -> None:
    with pytest.raises(ApiError):
        await lab.write("callback.rotate", enabled=True, version=1, key_version=1)
    await lab.write("callback.rotate", enabled=False, version=1, key_version=1)
    await lab.write("callback.rotate", enabled=False, version=2, key_version=1)
    with pytest.raises(ApiError, match="配置版本"):
        await lab.write("callback.rotate", enabled=False, version=2, key_version=1)
    for actor in lab.people:
        with pytest.raises(ApiError):
            await lab.write("principal.disable", actor=actor, **lab.bound())
