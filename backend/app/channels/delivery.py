"""隔离进程内领取单腿并经 PG 决策执行。任何一次不可确认提交都不会触发补投。"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from time import monotonic
from typing import cast
from uuid import UUID

from sqlalchemy import text

from app.channels import bot, mail_supervisor, pacer, targets, webhook, wecom
from app.channels.invocation import (
    UNKNOWN,
    ChannelName,
    Invocation,
    OutcomeRecord,
    PolicyError,
    open_target,
)
from app.channels.reference import Reference
from app.channels.transport import MockWire as MockWire
from app.core.correlation import correlation_scope
from app.core.runtime_resources import ManagedAsyncEngine, database_engine, redis_client
from app.settings import Settings

_CLAIM = text("""
SELECT q.*,clock_timestamp() AS at_db
 FROM public.claim_channel_task(:id,:resource_id,:generation,:worker) q
""")
_RENEW = text("SELECT public.renew_channel_lease(:leg_id,:lease_id,:lease_epoch)")
_BEGIN = text("""
SELECT * FROM public.begin_channel_invoke(:leg_id,:lease_id,:lease_epoch,:attempt_id)
""")
_FINISH = text("""
SELECT * FROM public.finish_channel_attempt(:leg_id,:lease_id,:lease_epoch,:attempt_id,
            :outcome,:reason,:reference,:detail)
""")


@dataclass(frozen=True, slots=True, repr=False)
class Ticket:
    attempt: UUID
    channel: ChannelName
    bucket: str
    lease_until: datetime
    hard_deadline: datetime
    first_read: float
    at_db: datetime
    raw: Mapping[str, object] = field(repr=False)

    def identity(self) -> dict[str, object]:
        return {k: self.raw[k] for k in ("leg_id", "lease_id", "lease_epoch", "attempt_id")}


class Delivery:
    def __init__(
        self,
        engine: ManagedAsyncEngine,
        control: pacer.Connection,
        settings: Settings,
        wire: MockWire | None,
    ) -> None:
        self.engine = engine
        self.control = control
        self.settings = settings
        self.wire = wire

    async def claim(self, ref: Reference) -> Ticket | None:
        """只有特定角色的函数返回已绑定的单腿信封。"""
        start = monotonic()
        async with self.engine.begin() as db:
            row = (
                await db.execute(_CLAIM, {**ref.wire(), "worker": f"channel-{os.getpid()}"})
            ).one_or_none()
        if row is None:
            return None
        if (
            row.leg_id != ref.resource_id
            or row.lease_epoch <= 0
            or row.lease_until > row.hard_deadline
            or row.channel == "sms"
        ):
            raise PolicyError("invalid claim")
        return Ticket(
            row.attempt_id,
            row.channel,
            row.provider_bucket_id,
            row.lease_until,
            row.hard_deadline,
            start,
            row.at_db,
            dict(row._mapping),
        )

    async def renew(self, ticket: Ticket) -> datetime:
        """续期前由数据库复核所有者、策略、有效时间和剩余次数。"""
        async with self.engine.begin() as db:
            deadline = (await db.execute(_RENEW, ticket.identity())).scalar_one()
        if not isinstance(deadline, datetime) or deadline > ticket.hard_deadline:
            raise PolicyError("invalid renewal")
        return deadline

    async def begin(self, ticket: Ticket) -> Invocation | None:
        """以 __aexit__ 确认提交为唯一的网络准许点。"""
        started = monotonic()
        async with self.engine.begin() as db:
            row = (await db.execute(_BEGIN, ticket.identity())).one()
        if row.decision in ("deferred", "expired"):
            return None
        return Invocation.after_commit(
            confirmed=True,
            decision=row.decision,
            attempt_id=ticket.attempt,
            channel=ticket.channel,
            bucket=ticket.bucket,
            started=row.invoke_started_at,
            deadline=row.hard_deadline,
            before_begin=started,
        )

    async def finish(self, ticket: Ticket, result: OutcomeRecord) -> str:
        """真实结果与工作行完成、释放槽位、不可逆证据同一提交。"""
        data = {
            **ticket.identity(),
            "outcome": result.outcome,
            "reason": result.reason,
            "reference": result.reference,
            "detail": result.detail,
        }
        async with self.engine.begin() as db:
            row = (await db.execute(_FINISH, data)).one()
        return str(row.final_leg_status)

    async def invoke(self, ticket: Ticket, permit: Invocation) -> OutcomeRecord:
        """只在已确认调用的有界区间内打开目标材料。对无法证明的响应一律保留未知。"""
        try:
            material = open_target(ticket.raw)
        except PolicyError:
            return wecom.POST_CHECK
        try:
            if permit.channel == "email":
                return mail_supervisor.deliver(self.settings, permit, material, self.wire)
            async with asyncio.timeout(permit.remaining()):
                if permit.channel == "webhook":
                    return await webhook.deliver(
                        self.settings, permit, material, self.wire, int(str(ticket.raw["app_id"]))
                    )
                if permit.channel == "wecom_bot":
                    if len(material.target) == 64:
                        record = targets.match(
                            self.settings,
                            int(str(ticket.raw["app_id"])),
                            "wecom_bot",
                            binding=material.target,
                        )
                        material = type(material)(record.account, material.rendered)
                    return await bot.deliver(self.settings, permit, material, self.wire)
                if permit.channel == "wecom_app":
                    return await wecom.deliver(self.settings, permit, material, self.wire)
                return wecom.POST_CHECK
        except (PolicyError, TimeoutError, RuntimeError, OSError, ValueError):
            return UNKNOWN

    async def run(self, ref: Reference) -> str:
        """单次执行。控制域故障、中途撤权和提交不明均交给数据库巡检。"""
        ticket = await self.claim(ref)
        if ticket is None:
            return "skip"
        due = ticket.lease_until
        for _ in range(2):
            remaining = (due - ticket.at_db).total_seconds() - (monotonic() - ticket.first_read)
            if remaining > 12 or due >= ticket.hard_deadline:
                break
            due = await self.renew(ticket)
        if not await pacer.reserve(
            self.control, pacer.scoped_bucket(ticket.bucket), ticket.attempt
        ):
            return "pacing"
        permit = await self.begin(ticket)
        if permit is None:
            return "deferred"
        outcome = await self.invoke(ticket, permit)
        return await self.finish(ticket, outcome)


async def deliver(settings: Settings, ref: Reference) -> None:
    """不得在任务外传递或记录解封后的数据。数据库与 Redis 资源随子进程复用。"""
    if (
        settings.sms_component != "channel"
        or not settings.notify_flags["channel"]
        or settings.db_runtime_role != "channel"
        or settings.redis_broker_role != "channel"
    ):
        raise PolicyError("channel role")
    with correlation_scope(ref.id):
        job = Delivery(
            database_engine(settings.database_url_for("channel"), component="notify-channel"),
            cast(pacer.Connection, redis_client(settings.redis_control_url)),
            settings,
            MockWire() if settings.channel_mock else None,
        )
        await job.run(ref)
