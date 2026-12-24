"""Web 通知追踪与决策。只在已验证的部门和业务授权边界内读取摘要。"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.audit import AuditEvent, audited, insert_audit
from app.core.auth.jwt import JwtClaims
from app.core.auth.notify import denied, notify_pool
from app.core.auth.principal_context import audit_principal_scope
from app.core.errors import ApiError
from app.notify.admission import checked_mode
from app.notify.backlog import Demand, admit
from app.notify.pressure import require_capacity
from app.notify.results import aggregate
from app.services.notify.config import Strict, Version
from app.services.notify.contracts import OrderNumber
from app.services.notify.orders import conflict, local_time, unavailable
from app.services.notify.planning import plan_features_enabled
from app.services.notify.sms_material import remaining
from app.settings import Settings

type Group = Literal["pending", "closed", "all"]
_LOG = logging.getLogger(__name__)


class NotifyDecision(Strict):
    action: Literal["approve", "reject", "cancel"]
    expected_generation: Version
    expected_plan_digest: str = Field(pattern="^[a-f0-9]{64}$")


class NotifyReviewLeg(Strict):
    ordinal: int
    channel: str
    template_id: str | None
    template_version: int | None
    status: str


class NotifyReviewItem(Strict):
    order_no: OrderNumber
    application: str
    principal: str
    category: str
    strategy: str
    status: str
    approval_status: str | None
    generation: int | None
    plan_digest: str
    recipient_cost: int
    sms_segments: int
    created_at: str
    expires_at: str
    auth_expires_at: str
    decision_at: str | None
    can_decide: bool
    can_cancel: bool
    excluded_self: bool
    reason_code: str | None
    legs: list[NotifyReviewLeg]


class NotifyReviewPage(Strict):
    total: int
    items: list[NotifyReviewItem]


_VISIBLE = """
 FROM notify_order o JOIN app a ON a.id=o.app_id
 JOIN notify_principal p ON p.app_id=o.app_id AND p.principal_id=o.principal_id
 LEFT JOIN notify_approval v ON v.order_id=o.order_id AND v.generation=(
      SELECT max(x.generation) FROM notify_approval x WHERE x.order_id=o.order_id)
 WHERE a.dept=:dept AND a.dept<>'' AND a.status=1
   AND (:reader OR :who IN (p.owner_account_id,o.initiator_id))
   AND (CAST(:number AS varchar) IS NULL OR o.order_no=:number)
   AND (:group='all' OR (:group='pending' AND v.status='pending')
        OR (:group='closed' AND v.status IS DISTINCT FROM 'pending'))
"""
_ROWS = text(f"""
 SELECT o.order_no,o.order_id,o.app_id,o.overall_status,o.plan_digest,o.category,o.lane,
        o.recipient_cost,o.quota_cost_expected,o.created_at,o.expires_at,o.auth_expires_at,
        o.initiator_id,o.failure_code,o.strategy_mode,o.owner_auth_generation,
        a.name AS application,p.name AS principal,p.owner_account_id,p.is_active,
        p.owner_auth_generation AS active_owner,v.owner_account_id AS applicant,v.status,
        v.decided_at,v.approval_id,v.generation,clock_timestamp() AS now_ts
 {_VISIBLE}
 ORDER BY CASE WHEN v.status='pending' THEN v.expires_at END ASC NULLS LAST,
          o.created_at DESC,o.order_id DESC OFFSET :start LIMIT :size
""")
_LEGS = text("""
 SELECT order_id,leg_ordinal,channel,status,template_id,template_version,leg_id,
        hard_expires_at,queued_bytes,provider_bucket_id
 FROM notify_leg WHERE order_id=ANY(CAST(:ids AS uuid[])) ORDER BY order_id,leg_ordinal
""")
_DECISION = text("""
 SELECT notify_draft(:oid,:approval,:generation,:action,:actor)
""")
_SMS_TERMS = text("""
 SELECT o.app_id,o.principal_id,o.quota_cost_expected AS cost,
        least(p.principal_auto_sms_daily_segments,c.credential_daily_sms_cap) AS cap
 FROM notify_leg l JOIN notify_order o USING(order_id)
 JOIN app a ON a.id=o.app_id
 JOIN notify_credential_policy p ON (p.app_id,p.policy_id,p.version)=
       (o.app_id,o.policy_id,o.policy_version)
 JOIN notify_credential c ON c.credential_id=o.credential_id
 JOIN notify_app_template_grant g ON (g.app_id,g.channel,g.template_kind,g.template_id,g.version)=
       (o.app_id,l.channel,l.template_kind,l.template_id,l.template_version)
 JOIN sms_template t ON t.id=g.template_id JOIN sms_sign s ON s.id=g.sign_id
 WHERE l.leg_id=:id AND l.channel='sms' AND t.dept=a.dept
   AND t.vendor_state='approved' AND s.vendor_state='approved'
 FOR SHARE OF t,s
""")
_DUE = text("""
 SELECT order_id,approval_id,generation,expires_at FROM notify_approval
 WHERE status='pending' AND expires_at<=statement_timestamp()
   AND (CAST(:deadline AS timestamptz) IS NULL OR
        (expires_at,approval_id) > (:deadline,CAST(:last_id AS uuid)))
 ORDER BY expires_at,approval_id LIMIT :size
""")
_EXPIRY_BATCH = 8


async def _lock(db: AsyncConnection, user: JwtClaims) -> None:
    """复用细粒度业务身份锁的部门模式，核实身份、角色、登录名和安全版本。"""
    if user.role not in ("approver", "admin", "operator") or not user.dept or not user.dept.strip():
        raise denied()
    # 现有 export 模式是校验部门与登录名的分支，只加共享锁，不授予导出权限。
    valid = await db.scalar(
        text("""
      SELECT lock_business_authorization(
         :uid,:iid,:version,:provider,'export',:role,:dept,:name)
    """),
        {
            "uid": user.account_id,
            "iid": user.identity_id,
            "version": user.security_version,
            "provider": user.provider_code,
            "role": user.role,
            "dept": user.dept,
            "name": user.principal.login_name,
        },
    )
    if valid is not True:
        raise ApiError(401, "UNAUTHORIZED", "身份状态已变化，请重新登录", None)


def _params(
    user: JwtClaims, number: str | None, group: Group, page: int, size: int
) -> dict[str, object]:
    return {
        "dept": user.dept,
        "who": user.account_id,
        "reader": user.role in ("approver", "admin"),
        "number": number,
        "group": group,
        "start": (page - 1) * size,
        "size": size,
    }


def _summary(row: RowMapping, legs: list[RowMapping], user: JwtClaims) -> NotifyReviewItem:
    involved = user.account_id in (row["owner_account_id"], row["initiator_id"])
    avoid = involved or user.account_id == row["applicant"]
    open_now = row["status"] == "pending" and row["now_ts"] < row["expires_at"]
    return NotifyReviewItem(
        order_no=row["order_no"],
        application=row["application"],
        principal=row["principal"],
        category=row["category"],
        strategy=row["strategy_mode"],
        status=row["overall_status"],
        approval_status=row["status"],
        generation=row["generation"],
        plan_digest=row["plan_digest"],
        recipient_cost=row["recipient_cost"],
        sms_segments=row["quota_cost_expected"],
        created_at=local_time(row["created_at"]),
        expires_at=local_time(row["expires_at"]),
        auth_expires_at=local_time(row["auth_expires_at"]),
        decision_at=local_time(row["decided_at"]) if row["decided_at"] else None,
        can_decide=open_now
        and not avoid
        and user.role == "approver"
        and row["is_active"]
        and row["owner_auth_generation"] == row["active_owner"],
        can_cancel=open_now and involved,
        excluded_self=avoid,
        reason_code=row["failure_code"],
        legs=[
            NotifyReviewLeg(
                ordinal=leg["leg_ordinal"],
                channel=leg["channel"],
                template_id=str(leg["template_id"]) if leg["template_id"] is not None else None,
                template_version=leg["template_version"],
                status=leg["status"],
            )
            for leg in legs
            if leg["order_id"] == row["order_id"]
        ],
    )


async def list_orders(
    user: JwtClaims,
    group: Group = "pending",
    number: str | None = None,
    page: int = 1,
    size: int = 20,
) -> NotifyReviewPage:
    """只读脱敏摘要，不触碰坐标、密文、参数和签名信封。"""
    params = _params(user, number, group, page, size)
    try:
        async with notify_pool("accept").connect() as connection:
            db = await connection.execution_options(isolation_level="REPEATABLE READ")
            async with db.begin():
                await _lock(db, user)
                total = await db.scalar(text("SELECT count(*) " + _VISIBLE), params)
                rows = (await db.execute(_ROWS, params)).mappings().all()
                if not rows:
                    return NotifyReviewPage(total=int(total or 0), items=[])
                legs = await db.execute(_LEGS, {"ids": [r["order_id"] for r in rows]})
                grouped: defaultdict[UUID, list[RowMapping]] = defaultdict(list)
                for leg in legs.mappings():
                    grouped[leg["order_id"]].append(leg)
                return NotifyReviewPage(
                    total=int(total or 0),
                    items=[_summary(r, grouped[r["order_id"]], user) for r in rows],
                )
    except (SQLAlchemyError, OSError):
        raise unavailable() from None


async def _activate(db: AsyncConnection, row: RowMapping, settings: Settings) -> None:
    """草稿已转 ready 但仍未提交，任何准入或预算失败会连同审批和工作全部撤销。"""
    legs = (await db.execute(_LEGS, {"ids": [row["order_id"]]})).mappings().all()
    if not plan_features_enabled(
        settings,
        row["app_id"],
        row["strategy_mode"],
        uses_inline=any(leg["template_id"] is None for leg in legs),
    ):
        raise ApiError(403, "FORBIDDEN", "当前投递方式已停用，通知仍待审批", None)
    entries = []
    for leg in legs:
        if leg["channel"] == "sms":
            if not settings.notify_flags["sms_bridge"]:
                raise denied()
            # notify_draft 已持有应用预算、策略和凭据锁。备用腿也需复核，
            # 审批不抢占额度，实际桥接仍按当日余额原子预占。
            terms = (await db.execute(_SMS_TERMS, {"id": leg["leg_id"]})).one_or_none()
            if terms is None or terms.cost <= 0:
                raise denied()
            if terms.cost > await remaining(db, terms.app_id, terms.principal_id, terms.cap):
                raise ApiError(403, "FORBIDDEN", "当前短信额度不足，通知仍待审批", None)
        elif leg["status"] == "ready":
            if not settings.notify_flags["channel"] or not settings.notify_flags["publisher"]:
                raise denied()
            entries.append(
                Demand(
                    leg["provider_bucket_id"],
                    leg["channel"],
                    leg["queued_bytes"],
                    min(leg["hard_expires_at"], row["auth_expires_at"]),
                )
            )
    if entries:
        await admit(db, row["app_id"], row["lane"], entries, order_id=row["order_id"])
    else:
        await require_capacity(db)
    if not await db.scalar(
        text("""
      SELECT bool_and(clock_timestamp()<least(hard_expires_at,CAST(:until AS timestamptz)))
       FROM notify_leg WHERE order_id=:o"""),
        {"o": row["order_id"], "until": row["auth_expires_at"]},
    ):
        raise conflict()


@audited("notify.decide")
async def decide(
    user: JwtClaims, number: str, change: NotifyDecision, settings: Settings, ip: str | None = None
) -> NotifyReviewItem:
    """仅接受操作者已看到的代次和计划，原子决策、激活及实名审计。"""
    params = _params(user, number, "all", 1, 1)
    if settings.is_production or not settings.notify_flags["approval"]:
        raise denied()
    try:
        with audit_principal_scope(user.principal):
            async with notify_pool("accept").begin() as db:
                await _lock(db, user)
                row = (await db.execute(_ROWS, params)).mappings().one_or_none()
                if not row:
                    raise ApiError(404, "NOT_FOUND", "未找到通知订单", None)
                if (
                    row["status"] != "pending"
                    or row["now_ts"] >= row["expires_at"]
                    or row["generation"] != change.expected_generation
                    or row["plan_digest"] != change.expected_plan_digest
                ):
                    raise conflict()
                item = _summary(row, [], user)
                action = {"approve": "approved", "reject": "rejected", "cancel": "cancelled"}[
                    change.action
                ]
                if not (item.can_cancel if action == "cancelled" else item.can_decide):
                    raise denied()
                xid = await db.scalar(
                    text("SELECT translate(pg_current_xact_id()::text,'0123456789','ghijklmnop')")
                )
                await insert_audit(
                    db,
                    AuditEvent(
                        user.principal,
                        "notify.decide",
                        "notify_order",
                        number,
                        user.role,
                        ip,
                        after={"op": action, "generation": row["generation"], "xid": xid},
                    ),
                )
                await db.execute(
                    _DECISION,
                    {
                        "oid": row["order_id"],
                        "approval": row["approval_id"],
                        "generation": row["generation"],
                        "action": action,
                        "actor": user.account_id,
                    },
                )
                if action == "approved":
                    await _activate(db, row, settings)
                final = (await db.execute(_ROWS, params)).mappings().one()
                # 取消在等待行锁时也可能跨过截止时间。以库内实际决策时刻为准，
                # 迟到则连同审计和占用变更一起回滚，留给到期巡检结案。
                if final["decided_at"] is None or final["decided_at"] >= final["expires_at"]:
                    raise conflict()
                legs = (await db.execute(_LEGS, {"ids": [row["order_id"]]})).mappings().all()
                return _summary(final, list(legs), user)
    except DBAPIError as err:
        code = getattr(err.orig, "sqlstate", None)
        if code == "42501":
            raise denied() from None
        if code in ("P0002", "22023", "23514", "40001", "P6008"):
            raise conflict() from None
        raise unavailable() from None
    except (SQLAlchemyError, OSError):
        raise unavailable() from None


@dataclass(slots=True)
class ExpiryCursor:
    """按截止时间和审批单主键继续扫描。扫到末页即回绕，重启可从头复核。"""

    deadline: datetime | None = None
    last_id: UUID | None = None


async def expire(settings: Settings, cursor: ExpiryCursor | None = None) -> int:
    """按数据库时间结案。单张草稿锁冲突只延后该单，不阻塞后续过期单。"""
    cursor = cursor or ExpiryCursor()
    async with notify_pool("accept").connect() as db:
        due = (
            await db.execute(
                _DUE,
                {"deadline": cursor.deadline, "last_id": cursor.last_id, "size": _EXPIRY_BATCH},
            )
        ).all()
    count = 0
    for row in due:
        cursor.deadline, cursor.last_id = row.expires_at, row.approval_id
        try:
            async with notify_pool("accept").begin() as db:
                await db.execute(text("SET LOCAL lock_timeout='100ms'"))
                await db.execute(
                    _DECISION,
                    {
                        "oid": row.order_id,
                        "approval": row.approval_id,
                        "generation": row.generation,
                        "action": "expired",
                        "actor": None,
                    },
                )
            count += 1
            async with notify_pool("accept").begin() as db:
                await db.execute(text("SET LOCAL lock_timeout='100ms'"))
                await aggregate(db, row.order_id, callbacks=settings.notify_flags["callback_v2"])
        except DBAPIError as err:
            code = getattr(err.orig, "sqlstate", None)
            if code == "55P03":
                _LOG.warning("notification approval expiry lock deferred")
            elif code != "P0002":
                raise
    if len(due) < _EXPIRY_BATCH:
        cursor.deadline = cursor.last_id = None
    return count


async def watch(settings: Settings) -> None:
    """关闭入口只停止接单和人工决策，已存草稿仍需到期结案并释放占用。"""
    cursor = ExpiryCursor()
    while True:
        try:
            if await checked_mode(settings) != "v1_only":
                await expire(settings, cursor)
        except (SQLAlchemyError, RuntimeError, TimeoutError, OSError) as err:
            _LOG.warning(
                "notification approval scan deferred", extra={"error_type": type(err).__name__}
            )
        await asyncio.sleep(5)
