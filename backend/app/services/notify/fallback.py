"""一对一短信备用。仅消费已提交的明确拒绝，禁止把排队、超时和本地错误当作拒收。"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.audit import AuditEvent, audited, insert_audit
from app.core.auth.accounts import ApplicationPrincipal
from app.notify.bridge import Bridge, lease_locked
from app.notify.release import NEW, access_mode
from app.services.notify.sms_material import remaining
from app.settings import Settings

# 先取得与审批相同的授权锁，再依次取得父单及腿。错误配置和重复扫描不能制造新代次。
_LOCKS = text("""
 SELECT leg_id FROM notify_leg WHERE order_id=:oid
 ORDER BY (channel='sms') DESC,template_kind COLLATE "C",template_id,template_version,
          channel COLLATE "C",leg_id
""")
_PAIR = text("""
 SELECT o.app_id,o.principal_id,o.quota_cost_expected AS segments,o.order_no,a.name,a.dept,
        least(p.principal_auto_sms_daily_segments,c.credential_daily_sms_cap) AS cap,
        l.status AS state,m.status AS primary_state,m.leg_id AS primary_id,
        m.lease_epoch AS last_epoch,m.activation_generation AS gen,
        (o.category='notice' AND o.strategy_mode='fallback' AND o.allow_sms
          AND o.quota_cost_expected BETWEEN 1 AND o.max_sms_segments
          AND o.recipient_cost=1 AND o.payload_erased_at IS NULL
          AND m.channel='wecom_app' AND l.channel='sms' AND m.fallback_from IS NULL
          AND m.leg_ordinal=1 AND l.leg_ordinal=2 AND m.recipient_ref=l.recipient_ref
          AND m.activation_generation=1 AND l.activation_generation=1
          AND m.payload_erased_at IS NULL AND l.payload_erased_at IS NULL
          AND l.template_id IS NOT NULL AND m.template_id IS NOT NULL
          AND p.allowed_channels @> ARRAY['wecom_app','sms']::text[]
          AND (o.issuer<>'service_direct' OR p.allow_service_auto_sms)
          AND (o.issuer='service_direct' AND p.auto_approval_free_limit>=1 OR EXISTS(
             SELECT FROM notify_approval a WHERE a.order_id=o.order_id
               AND a.status='approved' AND a.plan_digest=o.plan_digest AND a.quota_released
               AND a.approver_account_id IS NOT NULL AND a.decided_at IS NOT NULL
               AND a.generation=(SELECT max(x.generation) FROM notify_approval x
                                   WHERE x.order_id=o.order_id)))
          AND NOT EXISTS (SELECT FROM notify_sms_bridge_map b WHERE b.leg_id=l.leg_id)
          AND EXISTS (SELECT FROM notify_sms_slot s WHERE s.leg_id=l.leg_id
                         AND s.order_id=o.order_id AND s.recipient_ref=l.recipient_ref)
          AND EXISTS(SELECT FROM notify_app_template_grant g
            JOIN sms_template t ON t.id=g.template_id JOIN sms_sign s ON s.id=g.sign_id
            WHERE (g.app_id,g.template_kind,g.template_id,g.version,g.channel)=
                  (o.app_id,l.template_kind,l.template_id,l.template_version,l.channel)
              AND t.vendor_state='approved' AND s.vendor_state='approved' AND t.dept=a.dept)
          AND NOT EXISTS(SELECT FROM notify_leg x WHERE x.order_id=o.order_id AND
                NOT EXISTS (SELECT FROM notify_app_template_grant g
                  WHERE (g.app_id,g.template_kind,g.template_id,g.version,g.channel,
                         g.content_digest,g.category)=(o.app_id,x.template_kind,
                         x.template_id,x.template_version,x.channel,x.template_digest,o.category)
                    AND g.is_active))
          AND clock_timestamp()<least(m.hard_expires_at,l.hard_expires_at,o.auth_expires_at,
                                      o.expires_at,c.expires_at)
        ) AS authorized
 FROM notify_order o JOIN notify_leg l USING(order_id) JOIN app a ON a.id=o.app_id
 JOIN notify_leg m ON m.order_id=o.order_id AND m.leg_id=l.fallback_from
 JOIN notify_credential_policy p ON (p.app_id,p.policy_id,p.version)=
                (o.app_id,o.policy_id,o.policy_version)
 JOIN notify_credential c ON c.credential_id=o.credential_id
 WHERE o.order_id=:oid AND l.leg_id=:leg AND o.overall_status IN ('queued','dispatching')
   AND (l.status='blocked_dependency' OR l.status='bridging' AND l.lease_until<=clock_timestamp())
""")
_PROOF = text("""
 SELECT count(*) FILTER(WHERE invoke_started_at IS NOT NULL) AS started,
        count(*) FILTER(WHERE finished_at IS NULL) AS open_count,
        count(*) FILTER(WHERE generation=:gen AND lease_epoch=:epoch
                      AND invoke_started_at IS NOT NULL AND current_phase='finished'
                      AND finished_at>=invoke_started_at AND outcome='rejected_safe'
                      AND reason_code='PROVIDER_NOT_ACCEPTED') AS refused
 FROM notify_leg_attempt WHERE leg_id=:primary
""")
_SET = text("""
 UPDATE notify_leg SET status=:state,updated_at=clock_timestamp()
 WHERE order_id=:oid AND leg_id=:leg AND status='blocked_dependency'
   AND fallback_from IS NOT NULL AND channel='sms'
""")


def enabled(settings: Settings, app_id: int) -> bool:
    """单独放行的模拟应用才可预授权。生产、权限不匹配和非模拟配置一律关闭。"""
    if settings.notify_flags.get("paid_fallback") is not True:
        return False
    try:
        return (
            not settings.is_production
            and settings.channel_mock is True
            and settings.vendor_mock is True
            and type(settings.notify_fallback_app_id) is int
            and settings.notify_fallback_app_id == app_id
            and access_mode(
                NEW, settings.notify_flags, settings.notify_approved_flags, settings.is_production
            )
            == "active"
        )
    except (AttributeError, ValueError):
        return False


@dataclass(frozen=True, slots=True)
class Decision:
    ref: Bridge | None
    permitted: bool


def proven(primary: str, *, started: int, open_count: int, refused: int) -> bool:
    """全历史只接受一次有开始记录、已明确结束且命中当前代次与租约的拒绝。"""
    return primary == "rejected_safe" and started == refused == 1 and open_count == 0


@audited("notify.fallback")
async def decide(db: AsyncConnection, settings: Settings, oid: UUID, leg: UUID) -> Decision | None:
    """一次事务内选择退休备用腿或提交唯一桥接租约。过期的原租约仍按原占用清理。"""
    args = {"oid": oid, "leg": leg}
    await db.execute(text("SET LOCAL lock_timeout='300ms'"))
    ids = (await db.execute(_LOCKS, args)).scalars().all()
    for lid in ids:
        await db.execute(text("SELECT lock_notify_authority(:lid)"), {"lid": lid})
    await db.execute(text("SELECT order_id FROM notify_order WHERE order_id=:oid FOR UPDATE"), args)
    await db.execute(
        text("""SELECT leg_id FROM notify_leg WHERE order_id=:oid
                    ORDER BY leg_id FOR UPDATE"""),
        args,
    )
    pair = (await db.execute(_PAIR, args)).one_or_none()
    if pair is None:
        return None
    proof = (
        await db.execute(
            _PROOF, {"primary": pair.primary_id, "gen": pair.gen, "epoch": pair.last_epoch}
        )
    ).one()
    ok = (
        len(ids) == 2
        and pair.authorized is True
        and enabled(settings, pair.app_id)
        and proven(
            pair.primary_state,
            started=proof.started,
            open_count=proof.open_count,
            refused=proof.refused,
        )
    )
    fresh = pair.state == "blocked_dependency"
    ref: Bridge | None = None
    if fresh:
        if ok:
            ok = pair.segments <= await remaining(db, pair.app_id, pair.principal_id, pair.cap)
        if ok:
            # 临时取得不可见租约，复用桥接的权威复核，撤权时回退到原依赖态再结案。
            async with db.begin_nested() as checkpoint:
                await db.execute(_SET, dict(args, state="ready"))
                ref = await lease_locked(db, leg, activated=True)
                if ref is None or not await ref.inspect(db):
                    await checkpoint.rollback()
                    ref = None
                    ok = False
        if not ok:
            await db.execute(_SET, dict(args, state="cancelled"))
    else:
        # 只重取过期的同代租约。操作不可继续时，持租约执行原有未绑定预留释放。
        ref = await lease_locked(db, leg, activated=True)
        if ref is None:
            raise RuntimeError("unclaimable backup")
        ok = ok and await ref.inspect(db)
    principal = ApplicationPrincipal(pair.app_id, pair.name, pair.dept)
    await insert_audit(
        db,
        AuditEvent(
            principal,
            "notify.fallback",
            "notify_order",
            pair.order_no,
            after={"permitted": ok, "recovery": not fresh},
        ),
    )
    return Decision(ref, ok)
