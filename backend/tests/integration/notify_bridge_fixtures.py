"""仅供隔离 PostgreSQL 夹具使用的已授权单腿订单。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from uuid import UUID, uuid4

from sqlalchemy import text

from app.core.auth.notify import notify_pool
from app.notify.bridge import Bridge, acquire
from app.services.usage_ledger import UsageLedgerService, UsageReservation
from tests.integration.notify_fixtures import Lab


class Marker:
    def __init__(self) -> None:
        self.rebuilding = False

    async def mget(self, keys: list[str]) -> list[str | None]:
        return ["busy" if self.rebuilding else None, "1"]


class Projection(Marker):
    def __init__(self) -> None:
        super().__init__()
        self.values: dict[str, tuple[int, int]] = {}

    async def eval(self, script: str, n: int, *data: str) -> int:
        assert n % 2 == 0 and len(data) == n + n // 2 * 3
        for i in range(n // 2):
            v, rev, exp = map(int, data[n + 3 * i : n + 3 * i + 3])
            assert exp > 0 and v >= 0 and rev > 0
            self.values[data[2 * i]] = (v, rev)
        return n // 2


@dataclass
class Budget:
    lab: Lab
    order: UUID
    leg: UUID
    day: date
    marker: Marker
    ledger: UsageLedgerService
    digest: str = "b" * 64
    version: int = 1

    async def lease(self) -> Bridge:
        async with notify_pool("accept").begin() as db:
            bridge = await acquire(db, self.leg)
            assert bridge
            return bridge

    async def hold(self, bridge: Bridge) -> str:
        async with notify_pool("accept").begin() as db:
            return await bridge.prepare(db, self.digest, self.version)

    async def reserve(self, bridge: Bridge) -> UsageReservation:
        return await self.ledger.start_reservation(
            request_key=bridge.usage_key(self.lab.aid, self.day),
            app_id=self.lab.aid,
            dept="测试部",
            category="notice",
            bridge=bridge,
        )

    async def counts(self) -> tuple[int, ...]:
        async with self.lab.db.begin() as db:
            return tuple(
                (
                    await db.execute(
                        text("""SELECT
               coalesce((SELECT sum(held) FROM notify_auto_app_day WHERE app_id=:a),0),
               coalesce((SELECT sum(held) FROM notify_auto_principal_day WHERE app_id=:a),0),
               coalesce((SELECT sum(committed) FROM notify_auto_app_day WHERE app_id=:a),0),
               coalesce((SELECT sum(committed) FROM notify_auto_principal_day WHERE app_id=:a),0),
               (SELECT count(*) FROM notify_auto_hold WHERE app_id=:a),
               (SELECT count(*) FROM notify_auto_hold_day_shift s JOIN notify_auto_hold h
                 USING(hold_id) WHERE h.app_id=:a)"""),
                        {"a": self.lab.aid},
                    )
                ).one()
            )


async def paid(
    lab: Lab,
    *,
    auto: bool = True,
    cost: int = 1,
    cap: int = 20,
    tid: int | None = None,
    sid: int | None = None,
) -> Budget:
    await lab.write(
        "policy.advance",
        **lab.proposal(
            version=2, owner_generation=1, channels=["sms"], auto_sms=auto, daily_segments=cap
        ),
    )
    oid = uuid4()
    lid = uuid4()
    args = {
        "aid": lab.aid,
        "tid": tid,
        "sid": sid,
        "oid": oid,
        "lid": lid,
        "name": oid.hex,
        "cost": cost,
        "pid": lab.pid,
        "cid": lab.cid,
        "policy": lab.policy,
    }
    async with lab.db.begin() as db:
        if tid is None:
            args["tid"] = await db.scalar(
                text("""INSERT INTO sms_template(name_enc,content_enc,dept,vendor_state,created_by)
                    VALUES(decode(repeat('af',48),'hex'),decode(repeat('bc',48),'hex'),
                    '测试部','approved','local') RETURNING id""")
            )
        if sid is None:
            args["sid"] = await db.scalar(
                text("""INSERT INTO sms_sign(name,vendor_state,created_by)
                     VALUES(:n,'approved','local') RETURNING id"""),
                {"n": "q-" + uuid4().hex[:16]},
            )
        today = await db.scalar(
            text("SELECT (clock_timestamp() AT TIME ZONE 'Asia/Shanghai')::date")
        )
        await db.execute(
            text("""
            INSERT INTO notify_app_template_grant(app_id,template_kind,template_id,version,channel,
                category,content_digest,sign_id,variable_schema,template_source_enc,source_version,created_by)
            VALUES(:aid,'sms_v1',:tid,1,'sms','notice',repeat('d',64),:sid,
               '{}',decode(repeat('ac',48),'hex'),1,1)"""),
            args,
        )
        await db.execute(
            text("""
            INSERT INTO notify_order(order_id,order_no,app_id,principal_id,credential_id,
                owner_auth_generation,policy_id,policy_version,category,lane,strategy_mode,
                overall_status,plan_digest,request_fingerprint,intent_id,issuer,payload_bytes,
                recipient_cost,allow_sms,max_sms_segments,quota_cost_expected,
                auth_expires_at,expires_at,reconcile_until,payload_expires_at,retention_until)
            VALUES(:oid,:name,:aid,:pid,:cid,1,:policy,2,'notice','bulk','single','queued',
                repeat('a',64),repeat('b',64),:name,'service_direct',10,1,true,:cost,:cost,
                now()+interval '15 minutes',now()+interval '1 hour',now()+interval '72 hours',
                now()+interval '7 days',now()+interval '90 days')"""),
            args,
        )
        await db.execute(
            text("""
            INSERT INTO notify_leg(leg_id,order_id,leg_ordinal,channel,provider_bucket_id,
                recipient_ref,template_id,template_kind,template_version,template_digest,
                status,hard_expires_at,reconcile_until)
            VALUES(:lid,:oid,1,'sms','native','r1',:tid,'sms_v1',1,repeat('d',64),
                'ready',now()+interval '1 hour',now()+interval '72 hours')"""),
            args,
        )
    marker = Marker()
    return Budget(lab, oid, lid, today, marker, UsageLedgerService(marker, lab.settings))
