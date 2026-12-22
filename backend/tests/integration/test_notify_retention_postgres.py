"""隔离 PG16 实测回调结案、保留、未知收敛、用途密文擦除及回算。"""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core import jobtrack
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.notify.results import aggregate
from app.tasks import notify_maintenance as maintenance
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_fixtures import lab as lab
from tests.integration.notify_sms_fixtures import sms_lab
from tests.integration.test_notify_callback_postgres import Case
from tests.integration.test_notify_callback_postgres import case as case
from tests.integration.test_notify_delivery_postgres import Run
from tests.integration.test_notify_delivery_postgres import run as run
from tests.integration.test_notify_orders_postgres import channel_keys as channel_keys

pytestmark = [SECURITY_SESSION_POSTGRES_MARK, pytest.mark.asyncio]


async def check(run: Run, oid: UUID) -> tuple[object, ...]:
    async with run.lab.db.connect() as db:
        return tuple(
            (
                await db.execute(
                    text("""SELECT o.overall_status, o.result_version,
        o.payload_erased_at IS NOT NULL,o.payload_erase_reason,
        (SELECT count(*) FROM notify_sms_slot WHERE order_id=o.order_id),
        (SELECT count(*) FROM notify_leg_target_secret s JOIN notify_leg l USING(leg_id)
          WHERE l.order_id=o.order_id),
        (SELECT bool_and(l.payload_erased_at IS NOT DISTINCT FROM o.payload_erased_at
             AND l.erase_policy_version IS NOT DISTINCT FROM o.erase_policy_version)
             FROM notify_leg l WHERE l.order_id=o.order_id),
        o.retention_until>=o.created_at+interval '180 days'
        FROM notify_order o WHERE o.order_id=:o"""),
                    {"o": oid},
                )
            ).one()
        )


async def age(c: Case) -> None:
    async with c.run.lab.db.begin() as db:
        await db.execute(
            text("""UPDATE notify_order SET terminal_at=now()-interval '169 hours',
            payload_expires_at=now()-interval '1 hour' WHERE order_id=:o"""),
            {"o": c.oid},
        )


async def test_retention_job_and_explicit_callback_close(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = case.run
    await case.close()
    await age(case)
    sweep = maintenance.Sweep()
    before = ("accepted_by_provider", 1, False, None, 0, 1, True, True)
    assert await check(run, case.oid) == before
    await sweep.tick(run.scheduler, True, threading.Event())
    assert await check(run, case.oid) == before
    assert await case.attempt(await case.publish()) == "delivered"
    config = SimpleNamespace(
        database_url=run.scheduler.url,
        sms_component="beat",
        db_runtime_role="scheduler",
        notify_flags={"callback_v2": True},
    )
    monkeypatch.setattr(maintenance, "get_settings", lambda: config)
    monkeypatch.setattr(maintenance, "database_engine", lambda _: run.scheduler)
    monkeypatch.setattr(jobtrack, "get_settings", lambda: config)
    monkeypatch.setattr(jobtrack.SqlJobRunRepository, "_engine", lambda _: run.scheduler)
    jobtrack.get_default_tracker.cache_clear()
    try:
        await maintenance.maintain(sweep, threading.Event())
        after = await check(run, case.oid)
        assert after == (
            "accepted_by_provider",
            1,
            True,
            "PAYLOAD_RETENTION_EXPIRED",
            0,
            0,
            True,
            True,
        )
        await maintenance.maintain(sweep, threading.Event())
        assert await check(run, case.oid) == after
        async with run.lab.db.connect() as db:
            latest = (
                (
                    await db.execute(
                        text("""SELECT status FROM job_run WHERE
              job_name='notify_maintenance' AND finished_at IS NOT NULL ORDER BY id DESC LIMIT 2""")
                    )
                )
                .scalars()
                .all()
            )
            assert latest == ["success", "success"]
        assert await run.delivery.run(run.ref) == "skip"
        assert run.wire.operations == ["token", "application"]
    finally:
        jobtrack.get_default_tracker.cache_clear()


@pytest.mark.parametrize("barrier", ["hold", "lease", "deadline", "leg"])
async def test_ineligible_until_cleared(case: Case, barrier: str) -> None:
    await case.close(enabled=False)
    run = case.run
    await age(case)
    changes = {
        "hold": """UPDATE notify_order SET legal_hold_until=now()+interval '1 hour'
                       WHERE order_id=:o""",
        "lease": """UPDATE notify_leg SET lease_id=gen_random_uuid(),
                     lease_until=now()+interval '1 hour'
                       WHERE order_id=:o""",
        "deadline": """UPDATE notify_order SET terminal_at=now()-interval '167 hours',
             payload_expires_at=now()+interval '1 hour' WHERE order_id=:o""",
        "leg": "UPDATE notify_leg SET status='unknown_pending' WHERE order_id=:o",
    }
    async with run.lab.db.begin() as db:
        await db.execute(text(changes[barrier]), {"o": case.oid})
    async with run.scheduler.begin() as db:
        assert not await db.scalar(text("SELECT notify_erase_payload(:o,1)"), {"o": case.oid})
    assert (await check(run, case.oid))[2:6] == (False, None, 0, 1)
    async with run.lab.db.begin() as db:
        await db.execute(
            text("UPDATE notify_order SET legal_hold_until=NULL WHERE order_id=:o"), {"o": case.oid}
        )
        await db.execute(
            text("""UPDATE notify_leg SET lease_id=NULL,lease_until=NULL,
            status='accepted_by_provider' WHERE order_id=:o"""),
            {"o": case.oid},
        )
    await age(case)

    async def erase() -> bool:
        async with run.scheduler.begin() as db:
            return await db.scalar(text("SELECT notify_erase_payload(:o,1)"), {"o": case.oid})

    assert sorted(await asyncio.gather(erase(), erase())) == [False, True]
    assert (await check(run, case.oid))[2:6] == (True, "PAYLOAD_RETENTION_EXPIRED", 0, 0)


async def test_late_terminal_recomputes_retention(run: Run) -> None:
    async with run.lab.db.begin() as db:
        oid = await db.scalar(
            text("""UPDATE notify_order SET payload_expires_at=now()-interval '8 days'
             WHERE order_id=(SELECT order_id FROM notify_leg WHERE leg_id=:resource_id)
             RETURNING order_id"""),
            run.ref.wire(),
        )
    assert await run.delivery.run(run.ref) == "accepted_by_provider"
    async with run.scheduler.begin() as db:
        assert await aggregate(db, oid, callbacks=False) == 1
        assert not await db.scalar(text("SELECT notify_erase_payload(:o,1)"), {"o": oid})
    async with run.lab.db.connect() as db:
        assert await db.scalar(
            text("""SELECT payload_expires_at-terminal_at=interval '168 hours'
            AND terminal_at<=now() AND payload_expires_at>now() FROM notify_order
            WHERE order_id=:o"""),
            {"o": oid},
        )
    assert (await check(run, oid))[2:6] == (False, None, 0, 1)


@pytest.mark.parametrize(("late", "callbacks"), [("delivered", False), ("failed", True)])
async def test_sms_unknown_and_otp_erasure_preserve_accounts(
    case: Case, monkeypatch: pytest.MonkeyPatch, late: str, callbacks: bool
) -> None:
    run = case.run
    fx = await sms_lab(run.lab, monkeypatch)
    with audit_principal_scope(), correlation_scope():
        body = fx.request(otp_expires_at=(datetime.now(UTC) + timedelta(seconds=5)).isoformat())
        result = await fx.send(body)
    async with run.lab.db.begin() as db:
        oid, bid, cost = (
            await db.execute(
                text("""SELECT o.order_id,m.sms_batch_id,h.cost_segments
          FROM notify_order o JOIN notify_auto_hold h USING(order_id)
          JOIN notify_sms_bridge_map m USING(leg_id)
          WHERE o.order_no=:n"""),
                {"n": result.order_no},
            )
        ).one()
        await db.execute(
            text("UPDATE sms_message SET status='unknown' WHERE batch_id=:b"), {"b": bid}
        )
    async with run.scheduler.begin() as db:
        assert await aggregate(db, oid, callbacks=False) == 0
        assert await db.scalar(text("SELECT notify_converge_unknown(:o)"), {"o": oid}) == 0
    async with run.lab.db.begin() as db:
        assert await db.scalar(
            text("""SELECT status='unknown_pending' AND
            reconcile_until>now()+interval '71 hours' FROM notify_leg WHERE order_id=:o"""),
            {"o": oid},
        )
        await db.execute(
            text("""UPDATE notify_leg SET reconcile_until=clock_timestamp()
            WHERE order_id=:o"""),
            {"o": oid},
        )
    sweep = maintenance.Sweep()
    await sweep.tick(run.scheduler, False, threading.Event())
    assert (await check(run, oid))[:2] == ("completed_unknown", 1)
    async with run.lab.db.begin() as db:
        remaining = await db.scalar(
            text("""SELECT extract(epoch FROM otp_expires_at-clock_timestamp())
             FROM notify_order WHERE order_id=:o"""),
            {"o": oid},
        )
    if remaining > 0:
        assert (await check(run, oid))[2:5] == (False, None, 1)
        await asyncio.sleep(float(remaining) + 0.05)
    await sweep.tick(run.scheduler, False, threading.Event())
    assert await check(run, oid) == (
        "completed_unknown",
        1,
        True,
        "OTP_TTL_EXPIRED",
        0,
        0,
        True,
        True,
    )
    async with run.scheduler.begin() as db:
        assert await db.scalar(text("SELECT notify_converge_unknown(:o)"), {"o": oid}) == 0
        assert await aggregate(db, oid, callbacks=False) == 1
    async with run.lab.db.begin() as db:
        ledger = (
            await db.execute(
                text("""SELECT h.state, a.held,a.committed,p.held,p.committed,
            u.state,l.status, b.id FROM notify_auto_hold h JOIN notify_leg l USING(leg_id)
            JOIN notify_auto_app_day a ON (a.shanghai_date,a.app_id)=(h.shanghai_date,h.app_id)
            JOIN notify_auto_principal_day p ON (p.shanghai_date,p.app_id,p.principal_id)=
                 (h.shanghai_date,h.app_id,h.principal_id)
            JOIN notify_bridged_sms_batches m ON m.sms_batch_id=:b
            JOIN sms_batch b ON b.id=m.sms_batch_id
            JOIN usage_reservation u ON u.id=b.usage_reservation_id WHERE h.order_id=:o"""),
                {"o": oid, "b": bid},
            )
        ).one()
        assert tuple(ledger) == (
            "committed_unknown",
            0,
            cost,
            0,
            cost,
            "committed",
            "unknown_terminal",
            bid,
        )
        assert await db.scalar(
            text("""SELECT count(*)=4 AND bool_and(attnotnull) FROM pg_attribute
           WHERE attrelid='notify_sms_slot'::regclass
           AND attname IN ('phone_hmac','phone_enc','phone_mask','key_version')""")
        )
    with pytest.raises(DBAPIError) as info:
        async with run.scheduler.begin() as db:
            await db.execute(text("SELECT phone_enc FROM notify_sms_slot"))
    assert info.value.orig.sqlstate == "42501"

    # 只靠 beat 复核已移交的短信。后期开通回调不能补发旧版本。
    corrected = replace(case, oid=oid)
    if callbacks:
        await corrected.configure()
    await sweep.tick(run.scheduler, callbacks, threading.Event())
    assert not await corrected.state()
    assert (await check(run, oid))[:2] == ("completed_unknown", 1)
    async with run.lab.db.begin() as db:
        initial = (
            await db.execute(
                text("""SELECT terminal_at, payload_expires_at, payload_erased_at
                        FROM notify_order WHERE order_id=:o"""),
                {"o": oid},
            )
        ).one()
        await db.execute(
            text("UPDATE sms_message SET status=:status WHERE batch_id=:b"),
            {"b": bid, "status": late},
        )
    await sweep.tick(run.scheduler, callbacks, threading.Event())
    assert (await check(run, oid)) == (
        late,
        2,
        True,
        "OTP_TTL_EXPIRED",
        0,
        0,
        True,
        True,
    )
    await sweep.tick(run.scheduler, callbacks, threading.Event())
    async with run.lab.db.connect() as db:
        state = (
            await db.execute(
                text("""SELECT o.terminal_at,o.payload_expires_at,o.payload_erased_at,
                           o.result_version,l.status,h.state,u.state,
                           (SELECT count(*) FROM notify_callback_task WHERE order_id=o.order_id),
                           (SELECT count(*) FROM sms_batch WHERE app_id=o.app_id)
                         FROM notify_order o JOIN notify_leg l USING(order_id)
                         JOIN notify_auto_hold h USING(leg_id)
                         JOIN sms_batch b ON b.id=:b
                         JOIN usage_reservation u ON u.id=b.usage_reservation_id
                        WHERE o.order_id=:o"""),
                {"o": oid, "b": bid},
            )
        ).one()
    assert tuple(state) == (*initial, 2, late, "committed_unknown", "committed", int(callbacks), 1)
    if callbacks:
        ref = await corrected.publish(2)
        assert await corrected.attempt(ref) == "delivered"
        assert await corrected.attempt(ref) == "skip"
        [(body, _)] = corrected.sink.seen
        assert json.loads(body)["event_kind"] == "order.late_corrected"
        assert await corrected.state() == [(2, "delivered", None, 0, "done")]
