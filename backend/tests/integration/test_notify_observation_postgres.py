"""MOCK。只在一次性 PostgreSQL 内加速七个业务日，虚拟时钟修改全部回滚。"""

from __future__ import annotations

import json
import os
import secrets
from datetime import datetime, time, timedelta

import pytest
from sqlalchemy import text

from app.services.crypto import get_crypto_service
from app.services.notify import coordinator
from app.services.notify.observation import MockObservation, simulate
from app.services.notify.shadow import _read_day, _record
from app.services.stats import SHANGHAI
from app.services.stats_repository import AGGREGATE_SQL
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_fixtures import Lab
from tests.integration.notify_fixtures import lab as lab
from tests.integration.notify_sms_fixtures import sms_lab
from tests.integration.test_notify_orders_postgres import channel_keys as channel_keys
from tests.test_notify_observation import START

pytestmark = [
    SECURITY_SESSION_POSTGRES_MARK,
    pytest.mark.asyncio,
    pytest.mark.usefixtures("channel_keys"),
]


async def seed(lab, monkeypatch):
    fx = await sms_lab(lab, monkeypatch, category="notice", length=24)
    booked = []
    for offset in range(7):
        receipt = await fx.send()
        assert receipt.legs[0].status == "dispatched_sms"
        async with lab.db.begin() as db:
            row = (
                await db.execute(
                    text("""SELECT o.order_id,o.app_id,m.sms_batch_id,
             m.sms_message_id,b.usage_reservation_id,h.hold_id,m.quota_cost,
             notify_usage_key(o.app_id,h.bridge_biz_id,:day) AS book_key
             FROM notify_order o JOIN notify_auto_hold h USING(order_id)
             JOIN notify_sms_bridge_map m USING(leg_id)
             JOIN sms_batch b ON b.id=m.sms_batch_id WHERE o.order_no=:n"""),
                    {"n": receipt.order_no, "day": START + timedelta(days=offset)},
                )
            ).one()
            await db.execute(
                text("UPDATE sms_message SET status='delivered' WHERE batch_id=:bid"),
                {"bid": row.sms_batch_id},
            )
        await coordinator._aggregate(row.order_id, lab.settings)
        booked.append(row)
    return booked, fx.phone


async def shift(db, row, day, phone):
    # 所有源记录均来自上述七次正常桥接。只在同一回滚事务中平移，并构造次日回执。
    moment = datetime.combine(day, time(23, 59, 51), SHANGHAI)
    report = moment + timedelta(seconds=17)
    p = get_crypto_service().protect_phone(phone, table="report_event")
    args = dict(
        t=moment,
        day=day,
        arr=report,
        oid=row.order_id,
        bid=row.sms_batch_id,
        mid=row.sms_message_id,
        uid=row.usage_reservation_id,
        hid=row.hold_id,
        req=row.book_key,
        key=secrets.token_hex(32),
        vendor=secrets.token_hex(32),
        custom=secrets.token_hex(32),
        enc=p.phone_enc,
        ph=p.phone_hmac,
        mask=p.phone_mask,
        ver=p.key_version,
    )
    for sql in [
        """UPDATE notify_order SET created_at=:t,terminal_at=:arr,
          payload_expires_at=CAST(:arr AS timestamptz)+interval '168 hours'
          WHERE order_id=:oid""",
        "UPDATE notify_leg SET created_at=:t WHERE order_id=:oid",
        "UPDATE sms_batch SET created_at=:t,status='completed' WHERE id=:bid",
        """INSERT INTO report_event(event_key,vendor_task_id,custom_id,phone_enc,phone_hmac,
                  phone_mask,key_version,report_status,message_status,report_desc,
                  report_time,created_at)
         VALUES(:key,:vendor,:custom,:enc,:ph,:mask,:ver,1,'delivered','mock',:arr,:arr)""",
        """UPDATE sms_message SET created_at=:t,report_event_key=:key,report_status=1,
                                report_time=:arr WHERE id=:mid AND batch_id=:bid""",
        "UPDATE notify_sms_bridge_map SET sms_message_created_at=:t WHERE sms_batch_id=:bid",
        "UPDATE notify_auto_hold SET shanghai_date=:day,bridge_usage_key=:req WHERE hold_id=:hid",
        "UPDATE usage_reservation SET usage_date=:day,request_key=:req WHERE id=:uid",
        """UPDATE usage_quota_entry SET usage_date=:day,
           projection_key=left(projection_key,-8)||to_char(CAST(:day AS date),'YYYYMMDD')
           WHERE reservation_id=:uid""",
        """INSERT INTO report_event_projection(event_key,batch_id,message_id,message_created_at,
                 projection_changed,projected_at)
         VALUES(:key,:bid,:mid,:t,true,:arr)""",
    ]:
        await db.execute(text(sql), args)
    lo = datetime.combine(day, time.min, SHANGHAI)
    await db.execute(AGGREGATE_SQL, dict(start_at=lo, end_at=lo + timedelta(days=1), stat_date=day))


async def footprint(db):
    return (
        await db.execute(
            text("""SELECT (SELECT count(*) FROM notify_outbox),
         (SELECT count(*) FROM outbox_event),(SELECT count(*) FROM usage_reservation),
         (SELECT count(*) FROM sms_batch),(SELECT sum(committed) FROM notify_auto_app_day),
         (SELECT sum(committed) FROM notify_auto_principal_day)""")
        )
    ).one()


async def test_mock_seven_days_never_issue_real_authorization(lab: Lab, monkeypatch, request):
    assert os.environ["SMS_ISOLATED_TEST_DATABASE"]
    entries, phone = await seed(lab, monkeypatch)
    dates = [START + timedelta(days=i) for i in range(7)]
    for day in dates:
        await _record("notify_mock_watch", day, {"mode": "MOCK"})
    cap = dict(approved_app=lab.aid, active_apps=(lab.aid,), budget=1, approved_limit=1)
    async with lab.db.connect() as db:
        before = await footprint(db)
        await db.execute(
            text("""CREATE TABLE sms_message_2006_10 PARTITION OF sms_message
          FOR VALUES FROM ('2006-10-01 00:00:00+08') TO ('2006-11-01 00:00:00+08')""")
        )
        for day, row in zip(dates, entries, strict=True):
            await shift(db, row, day, phone)
        for name, dimension in (
            ("notify_auto_app_day", "app_id"),
            ("notify_auto_principal_day", "app_id,principal_id"),
        ):
            await db.execute(text(f"DELETE FROM {name} WHERE app_id=:a"), {"a": lab.aid})
            await db.execute(
                text(f"""INSERT INTO {name} ({dimension},shanghai_date,committed)
                   SELECT {dimension},shanghai_date,sum(cost_segments) FROM notify_auto_hold
                   WHERE app_id=:a AND state='committed' GROUP BY {dimension},shanghai_date"""),
                {"a": lab.aid},
            )
        week = []
        for day in dates:
            observed = await _read_day(db, day)
            assert observed.comparable, observed.differences
            c = observed.counts
            assert c["orders"] == c["legs"] == c["batches"] == c["bridges"] == 1
            assert c["delivered_sms"] == c["delivered_orders"] == 1
            assert c["unmatched"] == 0 and c["billed"] == c["snapshot_segments"] == 1
            ack = await db.scalar(
                text("""SELECT count(*)=1 FROM alert_log
                WHERE dedup_key=:k AND channels='log-sink' AND level='crit'"""),
                {"k": "notify_mock_watch:" + day.isoformat()},
            )
            week.append(MockObservation(day, observed, ack))
        path = [
            simulate(START, week, **cap, separate_approval=True, shutdown=True),
            simulate(START, week),
            simulate(START, week, **cap),
            simulate(START, week, **cap, separate_approval=True),
        ]
        assert [item.stage for item in path] == ["frozen", "shadow", "pilot", "backup"]
        fault = []
        for n, day in enumerate(dates):
            incomplete = week[:n] + week[n + 1 :]
            async with db.begin_nested() as trial:
                await db.execute(
                    text("""UPDATE stat_daily SET total_segments=total_segments+1
                   WHERE stat_date=:d AND dim_type='all' AND test_scope='normal'
                   AND category='all'"""),
                    {"d": day},
                )
                changed = await _read_day(db, day)
                assert changed.differences["daily_mismatch"] == 1
                mismatched = week[:n] + [MockObservation(day, changed, True)] + week[n + 1 :]
                await trial.rollback()
            for group in (incomplete, mismatched):
                decision = simulate(START, group, **cap, separate_approval=True)
                assert decision.checked == n and decision.stage == "frozen"
                fault.append(decision.public())
        assert await footprint(db) == before
        assert all([(await _read_day(db, r.day)).public() == r.sample.public() for r in week])
        report = dict(
            mode="MOCK",
            external_deliveries=0,
            real_observation=False,
            days=[{**r.sample.public(), "mock_log_sink": r.acknowledged} for r in week],
            decisions=[x.public() for x in path],
            stop=fault,
        )
        await db.rollback()
    request.node.user_properties.append(
        ("notification_mock_week", json.dumps(report, sort_keys=True))
    )
