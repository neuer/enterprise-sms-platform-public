"""API 持有的短信桥接器。进程内槽位限流，PostgreSQL 负责工作发现、租约与恢复。"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from cryptography.exceptions import InvalidTag
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from app.core.apikey import (
    APP_SEND_POLICY_COLUMNS,
    app_context_from_send_policy,
    load_app_send_policy,
)
from app.core.auth.accounts import ApplicationPrincipal
from app.core.auth.notify import notify_pool
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.core.errors import ApiError
from app.notify.admission import Slots, require_active
from app.notify.bridge import Bridge, Disposition, acquire
from app.notify.results import aggregate
from app.services.notify import fallback
from app.services.notify.sms_material import read_slot
from app.services.notify.sms_pipeline import BridgeLedger, deliver_sms
from app.settings import Settings

_LOG = logging.getLogger(__name__)
_DEFER = (OSError, RedisError, SQLAlchemyError, RuntimeError, ValueError, InvalidTag)
_APP = ", ".join("a." + x.strip() for x in APP_SEND_POLICY_COLUMNS.split(","))
_DUE = text("""
    SELECT o.order_no,l.leg_id,l.order_id,l.fallback_from,l.hard_expires_at,o.app_id,a.name,a.dept
     FROM notify_leg l JOIN notify_order o USING(order_id)
     JOIN app a ON a.id=o.app_id
     LEFT JOIN notify_leg m ON m.order_id=l.order_id AND m.leg_id=l.fallback_from
     WHERE l.channel='sms' AND o.overall_status IN ('queued','dispatching')
       AND ((l.status='blocked_dependency' AND l.fallback_from IS NOT NULL
              AND (m.status IN ('unknown_pending','unknown_terminal','failed','expired',
                    'rejected_policy','rejected_safe','cancelled','delivered','accepted_by_provider')
                 OR l.hard_expires_at<=clock_timestamp() OR NOT :paid))
          OR (l.status='ready' AND (CAST(:number AS text) IS NOT NULL
                  OR l.created_at<clock_timestamp()-interval '5 seconds'))
         OR (l.status='bridging' AND l.lease_until<=clock_timestamp()))
       AND (CAST(:number AS text) IS NULL OR o.order_no=:number)
       AND (CAST(:after AS timestamptz) IS NULL OR
            (l.hard_expires_at,l.leg_id) > (:after,CAST(:leg AS uuid)))
     ORDER BY l.hard_expires_at,l.leg_id LIMIT 1
""")
_MATERIAL = text(f"""
 SELECT {_APP},o.category,o.app_id,o.issuer,o.order_id,o.plan_digest,o.quota_cost_expected,
        l.leg_id,l.template_id,l.template_version,l.template_digest,l.recipient_ref,
        g.content_digest,g.variable_schema,g.sign_id,g.template_source_enc,g.source_version,
        s.slot_id,s.render_material_enc,s.material_version,s.phone_enc,s.phone_hmac,s.phone_mask,
        s.key_version,h.bridge_hash_key_version
   FROM notify_leg l JOIN notify_order o USING(order_id)
   JOIN app a ON a.id=o.app_id AND a.status=1
   JOIN notify_app_template_grant g ON (g.app_id,g.template_kind,g.template_id,g.version,
       g.channel,g.category)=(o.app_id,'sms_v1',l.template_id,l.template_version,'sms',o.category)
   JOIN notify_sms_slot s USING(order_id,leg_id,recipient_ref)
   LEFT JOIN notify_auto_hold h ON h.hold_id=:h
  WHERE l.leg_id=:leg AND l.status='bridging' AND l.activation_generation=:g AND l.lease_id=:lease
    AND l.lease_epoch=:epoch AND l.lease_until>clock_timestamp() AND g.is_active
    AND l.payload_erased_at IS NULL AND o.payload_erased_at IS NULL
    AND clock_timestamp()<least(l.hard_expires_at,o.expires_at,o.auth_expires_at,o.otp_expires_at)
""")
_UNLINKED = text("""
 SELECT r.id,r.state,(r.usage_date<>(clock_timestamp() AT TIME ZONE 'Asia/Shanghai')::date) old_day
   FROM notify_auto_hold h JOIN usage_reservation r ON r.request_key=h.bridge_usage_key
    AND r.app_id=h.app_id
  WHERE h.hold_id=:h AND h.state='held' AND r.state<>'released'
""")
_CLOSE = text("""
    SELECT coalesce(h.bridge_request_hash,o.request_fingerprint) fp,
           coalesce(h.bridge_hash_key_version,1) kv
      FROM notify_leg l JOIN notify_order o USING(order_id)
      LEFT JOIN notify_auto_hold h ON h.hold_id=:h
     WHERE l.leg_id=:leg AND l.status='bridging' AND l.lease_id=:lease
       AND l.lease_epoch=:epoch AND l.activation_generation=:g
""")
_PROJECT = text("""
    SELECT l.order_id FROM notify_leg l
     WHERE l.channel='sms' AND l.order_id>:last
       AND l.status IN ('dispatched_sms','balance_blocked','awaiting_report',
                        'unknown_pending','unknown_terminal')
     ORDER BY l.order_id LIMIT 8
""")


async def _drain(ledger: BridgeLedger, *, closing: bool) -> bool:
    """跨日或全剔时先确认投影释放，未明的账本行不允许释放或换日重建。"""
    ref = ledger.ref
    async with notify_pool("accept").begin() as db:
        await ref.inspect(db)
        rows = (await db.execute(_UNLINKED, ref.identity())).all()
        if any(r.state in ("committed", "uncertain") for r in rows):
            await db.execute(
                text("""
              UPDATE notify_leg SET status='bridge_commit_unknown',lease_id=NULL,lease_until=NULL,
                  updated_at=clock_timestamp()
               WHERE leg_id=:leg AND lease_id=:lease AND lease_epoch=:epoch AND status='bridging'
                 AND NOT EXISTS(SELECT FROM notify_sms_bridge_map WHERE leg_id=:leg)
            """),
                ref.identity(),
            )
            return False
    for r in rows:
        if r.state == "reserved":
            if not closing and not r.old_day:
                continue
            await ledger.request_unlinked_release(r.id, event_id=f"usage:{r.id}:acceptance-failed")
        await ledger.apply_release(r.id)
        async with notify_pool("accept").connect() as db:
            if (
                await db.scalar(
                    text("SELECT state FROM usage_reservation WHERE id=:r"), {"r": r.id}
                )
                != "released"
            ):
                return False
    return True


async def _exclude(ledger: BridgeLedger, reason: Disposition) -> None:
    ref = ledger.ref
    async with notify_pool("accept").connect() as db:
        row = (await db.execute(_CLOSE, ref.identity())).one_or_none()
    if row and await _drain(ledger, closing=True):
        async with notify_pool("accept").begin() as db:
            await ref.prepare(db, row.fp, row.kv, reason)


async def _process(settings: Settings, ref: Bridge) -> None:
    ledger = BridgeLedger(settings, ref)
    if not await _drain(ledger, closing=False):
        return
    row: RowMapping | None = None
    opened = None
    try:
        async with notify_pool("accept").begin() as db:
            if await ref.inspect(db):
                row = (await db.execute(_MATERIAL, ref.identity())).mappings().one_or_none()
                if row is not None:
                    app = app_context_from_send_policy(load_app_send_policy(row))
                    opened = (app, await read_slot(db, row))
    except (InvalidTag, ValueError, ApiError):
        await _exclude(ledger, "post_check")
        return
    if row is None or opened is None:
        await _exclude(ledger, "release")
        return
    app, (phone, rendered) = opened
    identity = ApplicationPrincipal(app.app_id, app.name, app.dept)
    with audit_principal_scope(identity), correlation_scope():
        try:
            disposition = await deliver_sms(
                settings,
                ref,
                app,
                phone,
                rendered,
                row["template_id"],
                row["category"],
                row["bridge_hash_key_version"],
                ledger,
            )
        except DBAPIError as err:
            if getattr(err.orig, "sqlstate", None) != "P6001":
                raise
            disposition = "release"
        if disposition != "save":
            await _exclude(ledger, disposition)


async def _aggregate(oid: UUID, settings: Settings) -> None:
    async with notify_pool("accept").begin() as db:
        await db.execute(text("SET LOCAL lock_timeout='150ms'"))
        await aggregate(db, oid, callbacks=settings.notify_flags["callback_v2"])


@dataclass(slots=True)
class BridgeCursor:
    """巡检避开本轮暂不可处理的首单，成功移交或到达末尾后重查最早截止单。"""

    after: datetime | None = None
    leg: UUID | None = None


async def handoff(
    settings: Settings, number: str | None = None, *, cursor: BridgeCursor | None = None
) -> bool:
    """仅在提交后调用。任何不确定结果都保留可查询原单，决不创建第二张单。"""
    if settings.is_production or not settings.notify_flags.get("sms_bridge"):
        return False
    scan = cursor if cursor is not None and number is None else BridgeCursor()
    ref: Bridge | None = None
    permitted = False
    try:
        async with notify_pool("accept").begin() as db:
            picked = (
                await db.execute(
                    _DUE,
                    {
                        "number": number,
                        "paid": settings.notify_flags.get("paid_fallback") is True,
                        "after": scan.after,
                        "leg": scan.leg,
                    },
                )
            ).one_or_none()
            if picked is None:
                scan.after = scan.leg = None
                return False
            scan.after, scan.leg = picked.hard_expires_at, picked.leg_id
            if picked.fallback_from is None:
                # 保持授权、父单、分腿的锁顺序。只限制认领等待，不能中断已开始的下发。
                await db.execute(text("SET LOCAL lock_timeout='300ms'"))
                ref = await acquire(db, picked.leg_id)
                if ref is None:
                    return False
                permitted = True
        if picked.fallback_from is not None:
            # 只使用已落库的订单主体。连接在事务开始时签入审计上下文。
            principal = ApplicationPrincipal(picked.app_id, picked.name, picked.dept)
            with audit_principal_scope(principal), correlation_scope():
                async with notify_pool("accept").begin() as db:
                    decision = await fallback.decide(db, settings, picked.order_id, picked.leg_id)
                    if decision is None:
                        return False
                    ref, permitted = decision.ref, decision.permitted
        if ref is not None:
            if permitted:
                await _process(settings, ref)
            else:
                await _exclude(BridgeLedger(settings, ref), "release")
        await _aggregate(picked.order_id, settings)
        scan.after = scan.leg = None
        return True
    except _DEFER as err:
        _LOG.warning("notification bridge deferred", extra={"error_type": type(err).__name__})
        return False


async def monitor(settings: Settings, slots: Slots) -> None:
    """扫描只读已提交的回执事实。失效租约回收和新桥接共同受进程槽位约束。"""
    cursor = UUID(int=0)
    due = BridgeCursor()
    while True:
        busy = False
        try:
            await require_active(settings, "sms_bridge")
            async with slots.hold("sms_bridge"):
                busy = await handoff(settings, cursor=due)
            async with notify_pool("accept").connect() as db:
                ids = (await db.execute(_PROJECT, {"last": cursor})).scalars().all()
            if not ids:
                cursor = UUID(int=0)
            for oid in ids:
                cursor = oid
                await _aggregate(oid, settings)
        except _DEFER as err:
            _LOG.warning(
                "notification bridge check deferred", extra={"error_type": type(err).__name__}
            )
        await asyncio.sleep(0.1 if busy else 1)
