"""同授权告警的分钟内合并。每个请求仍独立认领业务号、意图和请求指纹。"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.errors import ApiError
from app.notify.plan import digest


def _conflict() -> ApiError:
    return ApiError(409, "STATE_CONFLICT", "告警状态已变化，请按原业务号核查", None)


async def bind(db: AsyncConnection, params: dict[str, object], incident: str | None) -> UUID | None:
    """按授权等价摘要串行化首次建单。此处只读候选，认领后才锁定父单。"""
    params.update(incident=None, original_fp=None, original_intent=None)
    if not incident:
        return None
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key,0))"),
        {"key": "notify.incident." + incident},
    )
    now: datetime = (await db.execute(text("SELECT clock_timestamp()"))).scalar_one()
    window = int(now.timestamp()) // 60
    params.update(incident=digest([1, incident, window]), minute=window)
    row = (
        await db.execute(
            text("""
        SELECT o.order_id,o.order_no,o.request_fingerprint,o.intent_id,o.plan_digest,
          EXISTS(SELECT FROM notify_leg l WHERE l.order_id=o.order_id AND l.status='ready') ready
          FROM notify_order o
         WHERE o.app_id=:aid AND o.principal_id=:pid AND o.credential_id=:cid
           AND o.owner_auth_generation=:gen AND o.policy_id=:policy AND o.policy_version=:pv
           AND o.incident_key=:incident AND o.overall_status='queued' AND o.expires_at=:expires
           AND o.issuer='service_direct' AND o.strategy_mode='single' AND NOT o.allow_sms
    """),
            params,
        )
    ).one_or_none()
    if row is None:
        return None
    if not row.ready:
        # 投递已开始但父单尚未投影。独立建单，不能把它并入这一轮已发出的告警。
        params["incident"] = None
        return None
    if row.intent_id == params["intent"]:
        # 已存在的相同意图还需经过业务号和指纹认领。禁止计作一次新合并。
        params["incident"] = None
        return None
    params.update(
        oid=row.order_id,
        number=row.order_no,
        original_fp=row.request_fingerprint,
        original_intent=row.intent_id,
        digest=row.plan_digest,
    )
    return UUID(str(row.order_id))


async def increment(db: AsyncConnection, params: dict[str, object]) -> None:
    """锁定父单和腿后复核。先行的领取、跨窗、期限或撤销均使新认领整体回滚。"""
    row = await db.scalar(
        text("""
        SELECT order_id FROM notify_order WHERE order_id=:oid AND incident_key=:incident
            AND overall_status='queued' AND auth_expires_at>clock_timestamp() FOR UPDATE
    """),
        params,
    )
    if row is None:
        raise _conflict()
    legs = (
        (
            await db.execute(
                text("""
        SELECT status FROM notify_leg WHERE order_id=:oid ORDER BY leg_id FOR UPDATE
    """),
                params,
            )
        )
        .scalars()
        .all()
    )
    if list(legs) != ["ready"]:
        raise _conflict()
    if not await db.scalar(
        text("""
        UPDATE notify_order SET merge_count=merge_count+1,updated_at=clock_timestamp()
          WHERE order_id=:oid AND overall_status='queued' AND auth_expires_at>clock_timestamp()
            AND floor(extract(epoch FROM clock_timestamp())/60)=:minute
         RETURNING 1
    """),
        params,
    ):
        raise _conflict()
