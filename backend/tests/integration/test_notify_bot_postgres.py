"""同机器人别名、权限、并发认领与三层容量守恒。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.channels import bot, wecom
from app.channels.reference import Reference
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.core.errors import ApiError
from app.notify.backlog import refresh
from app.services.notify import orders
from app.services.notify.contracts import NotifySend
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_fixtures import lab as lab
from tests.integration.test_notify_delivery_postgres import Run
from tests.integration.test_notify_delivery_postgres import run as run
from tests.integration.test_notify_orders_postgres import channel_keys as channel_keys
from tests.integration.test_notify_orders_postgres import payload, refresh_leases

pytestmark = [SECURITY_SESSION_POSTGRES_MARK, pytest.mark.asyncio]


async def activate(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bot, "_CREDENTIALS", wecom._CREDENTIALS)
    sample = run.lab
    await sample.write(
        "policy.advance",
        **sample.proposal(version=2, owner_generation=1, channels=["wecom_app", "wecom_bot"]),
    )
    for v, account in ((1, f"shared{sample.aid}"), (2, "other")):
        try:
            await sample.write(
                "template.create",
                template_id=2,
                version=v,
                channel="wecom_bot",
                category="notice",
                source="测试通知 {1}",
                variables=[dict(name="code", pos=1, max_len=28, source="validated_id_regex")],
                aliases=[
                    dict(alias_id=alias, alias_version=1, account=account)
                    for alias in ("first", "second")
                ],
            )
        except ApiError as exc:
            assert v == 2 and exc.status_code == 403
        else:
            assert v == 1
    await refresh_leases(sample)


def request(
    expiry: str, alias: str = "first", incident: str | None = "event-a", variable: str = "same"
) -> NotifySend:
    data = payload(incident_ref=incident, expires_at=expiry)
    data["content_spec"].update(template_id=2, variables={"code": variable})
    data["strategy"]["ordered_channels"] = ["wecom_bot"]
    data["auth_envelope"]["service_targets"][0]["channel_coords"] = {"wecom_bot": alias}
    return NotifySend.model_validate(data)


async def minute(run: Run) -> str:
    async with run.lab.db.begin() as c:
        sec = float(await c.scalar(text("SELECT extract(second FROM clock_timestamp())")))
    if sec >= 57:
        await asyncio.sleep(60.1 - sec)
    await refresh_leases(run.lab)
    return (datetime.now(UTC) + timedelta(minutes=10)).isoformat()


async def publish(run: Run, num: str) -> Reference:
    async with run.lab.db.begin() as c:
        r = (
            await c.execute(
                text("""UPDATE notify_outbox w SET status='published',
             next_check_at=clock_timestamp()+interval '30 sec'
        FROM notify_leg l JOIN notify_order o USING(order_id)
        WHERE o.order_no=:n AND w.resource_id=l.leg_id
        RETURNING w.id,w.resource_id,w.generation"""),
                {"n": num},
            )
        ).one()
    return Reference(*r)


async def snapshot(run: Run, count: int, *, rebuild: bool = False) -> None:
    async with run.lab.db.begin() as c:
        if rebuild:
            await refresh(c)
        params = {"a": run.lab.aid, "b": bot.bucket(f"shared{run.lab.aid}")}
        stats = (
            await c.execute(
                text("""SELECT scope_kind,scope_id,queued_count,queued_bytes
          FROM notify_bucket_backlog WHERE scope_kind='global' OR scope_id IN (:b,:app)"""),
                dict(params, app=str(run.lab.aid).zfill(20)),
            )
        ).all()
        assert len(stats) == 3
        for kind, _, n, size in stats:
            if kind != "global":
                assert n == count + int(kind == "app")
            actual = (
                await c.execute(
                    text("""SELECT count(*),coalesce(sum(queued_bytes),0)
              FROM notify_leg JOIN notify_order USING(order_id)
              WHERE status IN ('ready','executing') AND channel<>'sms'
               AND (:scope<>'bucket' OR provider_bucket_id=:b)
               AND (:scope<>'app' OR app_id=:a)"""),
                    dict(params, scope=kind),
                )
            ).one()
            assert (n, size) == actual


async def test_three_claims_one_queued_order_and_replay(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    await activate(run, monkeypatch)
    expiry = await minute(run)
    data = [request(expiry) for _ in range(3)]

    async def send(req: NotifySend) -> str:
        with audit_principal_scope(), correlation_scope():
            return (await orders.send(await run.lab.auth(), req)).order_no

    numbers = await asyncio.gather(*(send(d) for d in data))
    assert len(set(numbers)) == 1
    await snapshot(run, 1)
    for d in data:
        assert await send(d) == numbers[0]
        with audit_principal_scope(), correlation_scope():
            r = await orders.query(await run.lab.auth("query"), biz_id=d.biz_id)
            assert r.order_no == numbers[0] and len(r.legs) == 1
    async with run.lab.db.begin() as c:
        assert (
            await c.execute(
                text("""SELECT count(DISTINCT w.id),count(DISTINCT l.leg_id),
            count(DISTINCT i.biz_id),max(o.merge_count)
          FROM notify_order o JOIN notify_leg l USING(order_id)
          JOIN notify_outbox w ON l.leg_id=w.resource_id
          JOIN notify_idempotency i ON i.order_id=o.order_id WHERE o.order_no=:n"""),
                {"n": numbers[0]},
            )
        ).one() == (1, 1, 3, 3)
    ref = await publish(run, numbers[0])
    assert await run.delivery.run(ref) == "accepted_by_provider"
    assert await run.delivery.run(ref) == "skip"
    assert run.wire.operations == ["robot"]
    await snapshot(run, 0, rebuild=True)

    # 本测试没有运行采样器。先证明旧心跳过期后关闭入口，再以真实心跳开始下一次受理。
    followup = request(expiry)
    async with run.lab.db.begin() as db:
        expired = await db.scalar(
            text("""UPDATE send_runtime_heartbeat SET lease_until=clock_timestamp()
                    WHERE component='notify-control-accept' RETURNING component""")
        )
        assert expired == "notify-control-accept"
    with pytest.raises(ApiError) as blocked:
        await send(followup)
    assert (blocked.value.status_code, blocked.value.code) == (503, "NOTIFY_BACKPRESSURE")
    await snapshot(run, 0)
    assert run.wire.operations == ["robot"]
    await refresh_leases(run.lab)
    assert await send(followup) != numbers[0]
    await snapshot(run, 1)


async def test_policy_alias_body_ttl_and_bucket_boundaries(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    await activate(run, monkeypatch)
    expiry = await minute(run)
    with audit_principal_scope(), correlation_scope():
        actor = await run.lab.auth()
        with pytest.raises(ApiError) as exc:
            await orders.send(actor, request(expiry, "missing"))
        assert exc.value.status_code == 403
        numbers = []
        for data in (
            request(expiry),
            request(expiry, "second"),
            request(expiry, variable="other"),
            request(expiry, incident=None),
            request(expiry, incident=None),
        ):
            numbers.append((await orders.send(actor, data)).order_no)
        assert len(set(numbers)) == 5
        await snapshot(run, 5)
        await refresh_leases(run.lab)
        with pytest.raises(ApiError) as exc:
            await orders.send(
                actor, request((datetime.now(UTC) + timedelta(seconds=4)).isoformat())
            )
        assert exc.value.code == "BACKLOG_EXCEEDS_TTL" and exc.value.status_code == 429
        await snapshot(run, 5)
    first, second = [await publish(run, n) for n in numbers[:2]]
    assert await run.delivery.run(first) == "accepted_by_provider"
    assert await run.delivery.run(second) == "deferred"
    assert run.wire.operations == ["robot"]
    await snapshot(run, 4, rebuild=True)
    with audit_principal_scope(), correlation_scope():
        await run.lab.write(
            "policy.advance",
            **run.lab.proposal(version=3, owner_generation=1, channels=["wecom_bot"]),
        )
        await refresh_leases(run.lab)
        assert (
            await orders.send(await run.lab.auth(), request(expiry, "second"))
        ).order_no not in numbers
    await snapshot(run, 5)


async def test_finish_delays_only_ready_peers_with_the_same_physical_bucket(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    """结案与同桶冷却一次提交，其他桶和更晚的重试时间不变。"""
    await activate(run, monkeypatch)
    expiry = await minute(run)
    with audit_principal_scope(), correlation_scope():
        actor = await run.lab.auth()
        numbers = [
            (await orders.send(actor, request(expiry, alias, incident=None))).order_no
            for alias in ("first", "second", "second", "first")
        ]
        other = (await orders.send(actor, NotifySend.model_validate(payload()))).order_no
    first = await publish(run, numbers[0])
    published = await publish(run, numbers[3])
    async with run.lab.db.begin() as c:
        future = await c.scalar(
            text("""UPDATE notify_outbox w SET next_check_at=now()+interval '3 minutes'
                FROM notify_leg l JOIN notify_order o USING(order_id)
                WHERE o.order_no=:num AND w.resource_id=l.leg_id RETURNING w.next_check_at"""),
            {"num": numbers[2]},
        )
        assert future is not None
        facts = text("""SELECT o.order_no,w.status,w.next_check_at,w.not_before,w.publish_attempts,
                        p.cooldown_until,l.status AS leg_status
                   FROM notify_outbox w JOIN notify_leg l ON w.resource_id=l.leg_id
                   JOIN notify_order o ON o.order_id=l.order_id
                   JOIN notify_target_pacer p USING(provider_bucket_id)
                  WHERE o.app_id=:app AND w.kind='channel_attempt'""")
        before = {r.order_no: r for r in await c.execute(facts, {"app": run.lab.aid})}
    assert await run.delivery.run(first) == "accepted_by_provider"
    async with run.lab.db.begin() as c:
        after = {r.order_no: r for r in await c.execute(facts, {"app": run.lab.aid})}
    peer = after[numbers[1]]
    assert peer.status == "ready" and peer.leg_status == "ready"
    assert peer.next_check_at == peer.cooldown_until > before[numbers[1]].next_check_at
    assert peer.not_before == before[numbers[1]].not_before and peer.publish_attempts == 0
    assert after[numbers[2]].next_check_at == future
    assert after[numbers[3]].next_check_at == before[numbers[3]].next_check_at
    assert after[other] == before[other]
    assert after[numbers[0]].status == "done"
    assert await run.delivery.run(first) == "skip"
    assert await run.delivery.run(published) == "deferred"
    assert run.wire.operations == ["robot"]
