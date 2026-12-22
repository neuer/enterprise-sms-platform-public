"""只读核账与独立告警实测。差异注入只在一次性 PostgreSQL 的回滚事务内。"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from app.services.crypto import get_crypto_service
from app.services.notify.shadow import Watch, _read_day, _record, reconcile_day
from app.services.stats import SHANGHAI
from app.services.stats_repository import AGGREGATE_SQL
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_fixtures import Lab
from tests.integration.notify_fixtures import lab as lab
from tests.integration.notify_sms_fixtures import sms_lab
from tests.integration.test_notify_orders_postgres import channel_keys as channel_keys

pytestmark = [SECURITY_SESSION_POSTGRES_MARK, pytest.mark.asyncio]


@pytest.mark.usefixtures("channel_keys")
async def test_physical_consumption_without_second_business_order(lab: Lab, monkeypatch) -> None:
    fake = await sms_lab(lab, monkeypatch)
    day = datetime.now(SHANGHAI).date()
    initial = await reconcile_day(day)
    receipt = await fake.send()
    assert receipt.legs[0].status == "dispatched_sms"
    check = await reconcile_day(day)
    assert check.public()["business"] == initial.public()["business"] + 1
    for k in ["orders", "legs", "batches", "bridges", "sms_legs"]:
        assert check.counts[k] == initial.counts[k] + 1, k
    for k in ["ledger_segments", "physical_segments", "billed"]:
        assert check.counts[k] == initial.counts[k] + 2, k
    for k in ["mapping_mismatch", "ledger_mismatch", "day_mismatch", "receipt_mismatch"]:
        assert check.counts[k] == initial.counts[k], k
    start = datetime.combine(day, datetime.min.time(), SHANGHAI)
    async with lab.db.connect() as db:
        args = dict(a=lab.aid, d=day)
        await db.execute(text("DELETE FROM stat_daily WHERE stat_date=:d"), args)
        await db.execute(
            AGGREGATE_SQL, dict(start_at=start, end_at=start + timedelta(days=1), stat_date=day)
        )
        clean = await _read_day(db, day)
        assert clean.counts["daily_mismatch"] == 0
        assert clean.counts["physical_segments"] == clean.counts["snapshot_segments"]
        event = secrets.token_hex(32)
        for table, statement in [
            (
                "report_event",
                """INSERT INTO report_event(
                event_key,vendor_task_id,custom_id,phone_enc,phone_hmac,phone_mask,
                key_version,report_status,message_status,report_desc,report_time)
                VALUES (:k,:vendor,:custom,:enc,:h,:mask,:v,1,'delivered','mock',now())""",
            ),
            (
                "unmatched_report",
                """INSERT INTO unmatched_report(
                event_key,vendor_task_id,custom_id,phone_enc,phone_hmac,phone_mask,
                key_version,report_status,report_desc,report_time)
                VALUES (:k,:vendor,:custom,:enc,:h,:mask,:v,1,'mock',now())""",
            ),
        ]:
            protected = get_crypto_service().protect_phone(fake.phone, table=table)
            await db.execute(
                text(statement),
                dict(
                    k=event,
                    vendor=event,
                    custom=event,
                    enc=protected.phone_enc,
                    h=protected.phone_hmac,
                    mask=protected.phone_mask,
                    v=protected.key_version,
                ),
            )
            orphan = await _read_day(db, day)
            assert orphan.counts["orphan_receipt"] == clean.counts["orphan_receipt"] + 1
            assert orphan.counts["unmatched"] == clean.counts["unmatched"] + int(
                table == "unmatched_report"
            )
            assert not orphan.comparable
        await db.execute(
            text("""UPDATE stat_daily SET total_segments=total_segments*2
                WHERE stat_date=:d AND dim_type='app' AND dim_value=CAST(:id AS text)
                  AND category='verify' AND test_scope='normal'"""),
            dict(d=day, id=str(lab.aid)),
        )
        assert (await _read_day(db, day)).counts["daily_mismatch"] == 1
        await db.execute(
            text("""DELETE FROM stat_daily WHERE stat_date=:d
                           AND category='verify' AND dim_type='all'"""),
            args,
        )
        assert (await _read_day(db, day)).counts["daily_mismatch"] > 1
        await db.execute(
            text("""UPDATE sms_message m SET status='delivered'
            FROM sms_batch b WHERE m.batch_id=b.id AND b.app_id=:a"""),
            args,
        )
        assert (await _read_day(db, day)).counts["receipt_mismatch"] == check.counts[
            "receipt_mismatch"
        ] + 1
        await db.execute(
            text("""UPDATE sms_message m SET status='unknown'
            FROM sms_batch b WHERE m.batch_id=b.id AND b.app_id=:a"""),
            args,
        )
        await db.execute(
            text("""UPDATE usage_reservation SET state='released',
            usage_date=usage_date+1 WHERE app_id=:a"""),
            args,
        )
        bad = await _read_day(db, day)
        for k in ["unknown_refund", "ledger_mismatch", "day_mismatch"]:
            assert bad.counts[k] == clean.counts[k] + 1, k
        assert not bad.comparable
        await db.rollback()
    assert (await reconcile_day(day)).counts == check.counts


async def test_monitor_is_independent_and_deduplicated(lab: Lab) -> None:
    day = datetime.now(SHANGHAI).date() + timedelta(days=150)
    assert not (await reconcile_day(day)).comparable
    async with lab.db.connect() as db:
        event = "notify_reconcile:" + day.isoformat()
        prior = await db.scalar(text("SELECT count(*) FROM outbox_event"))
    for _ in range(2):
        await _record("notify_reconcile", day, {"unmatched": 1})
    async with lab.db.connect() as db:
        rows = (
            await db.execute(
                text("""SELECT level,channels FROM alert_log
               WHERE dedup_key=:k"""),
                dict(k=event),
            )
        ).all()
        assert rows == [("crit", "log-sink")]
        assert await db.scalar(text("SELECT count(*) FROM outbox_event")) == prior
    observer = Watch(check_heartbeats=True)
    await observer.scan()
    assert observer.offset == 1


@pytest.mark.usefixtures("channel_keys")
async def test_reverse_link_and_terminal_contract(lab: Lab, monkeypatch) -> None:
    """反向从腿核实桥接存在，拒绝用撤销类父单掩盖已下发的短信。"""
    fake = await sms_lab(lab, monkeypatch)
    receipt = await fake.send()
    day = datetime.now(SHANGHAI).date()
    async with lab.db.connect() as db:
        keys = dict(no=receipt.order_no)
        before = await _read_day(db, day)
        leg = await db.scalar(
            text("""SELECT l.leg_id FROM notify_leg l JOIN notify_order o USING(order_id)
              WHERE o.order_no=:no AND l.bridged_at IS NOT NULL AND l.channel='sms'"""),
            keys,
        )
        assert leg is not None
        await db.execute(text("DELETE FROM notify_sms_bridge_map WHERE leg_id=:leg"), dict(leg=leg))
        lost = await _read_day(db, day)
        await db.execute(
            text("UPDATE notify_leg SET status='delivered' WHERE leg_id=:leg"), dict(leg=leg)
        )
        for state in ("rejected", "expired", "cancelled"):
            await db.execute(
                text("""UPDATE notify_order SET overall_status=:state, terminal_at=now(),
                    payload_expires_at=otp_expires_at WHERE order_no=:no"""),
                dict(**keys, state=state),
            )
            bad = await _read_day(db, day)
            assert bad.counts["parent_mismatch"] == before.counts["parent_mismatch"] + 1
        assert lost.counts["mapping_mismatch"] == before.counts["mapping_mismatch"] + 1
        await db.rollback()
    assert (await reconcile_day(day)).counts == before.counts
