"""以独立就绪租约交换控制域和队列域健康度，不跨角色挂载凭据。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from time import monotonic
from typing import Literal, Protocol, cast

from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.auth.notify import notify_pool
from app.core.errors import ApiError
from app.core.runtime_resources import ManagedAsyncEngine, redis_client
from app.notify import release
from app.settings import Settings

type Domain = Literal["broker", "control"]
type Use = Literal["accept", "publish"]
LOGGER = logging.getLogger(__name__)
_LEASE = timedelta(seconds=4)


class Monitor(Protocol):
    async def execute_command(self, *args: str) -> object: ...


def utilization(info: object) -> int:
    """按基点比较，不以整数百分比向下取整。无上限或无法核实时视为故障。"""
    if not isinstance(info, Mapping):
        raise ValueError("missing redis memory info")
    used, limit = info.get("used_memory"), info.get("maxmemory")
    if type(used) is not int or type(limit) is not int or limit <= 0 or used <= 0:
        raise ValueError("invalid memory bounds")
    return min(10000, used * 10000 // limit)


@dataclass(slots=True)
class Levels:
    paused: bool = True
    lows: int = 0

    def observe(self, bps: int) -> tuple[bool, bool]:
        """恢复高水位闸门必须连续三次低于 60%。一级阈值只限制新增。"""
        if type(bps) is not int or not 0 <= bps <= 10000:
            bps = 10000
        if bps >= 8000:
            self.paused = True
        self.lows = min(self.lows + 1, 3) if bps < 6000 else 0
        if self.lows == 3:
            self.paused = False
        return (not self.paused and bps < 6500, not self.paused)


def busy() -> ApiError:
    return ApiError(503, "NOTIFY_BACKPRESSURE", "通知容量暂不可用", None, {"Retry-After": "3"})


async def record(db: AsyncConnection, domain: Domain, readiness: tuple[bool, bool]) -> None:
    """以短租约表示是否允许新增及发布。停机、断连或漏采会自动关闭。"""
    await db.execute(
        text("""
        INSERT INTO send_runtime_heartbeat(component,generation,last_heartbeat_at,
                                             last_success_at,lease_until)
        SELECT name,1,statement_timestamp(),
               CASE WHEN live THEN statement_timestamp() END,
               statement_timestamp()+CASE WHEN live THEN CAST(:ttl AS interval)
                                          ELSE interval '0 s' END
        FROM (VALUES (CAST(:a AS varchar),CAST(:allow AS boolean)),
                     (CAST(:p AS varchar),CAST(:publish AS boolean))) x(name,live)
        ORDER BY name
        ON CONFLICT(component) DO UPDATE SET
          generation=send_runtime_heartbeat.generation+1,
          last_heartbeat_at=EXCLUDED.last_heartbeat_at,
          last_success_at=EXCLUDED.last_success_at,
          lease_until=EXCLUDED.lease_until
        WHERE send_runtime_heartbeat.last_heartbeat_at <= EXCLUDED.last_heartbeat_at
    """),
        {
            "a": "notify-" + domain + "-accept",
            "p": "notify-" + domain + "-publish",
            "allow": readiness[0],
            "publish": readiness[1],
            "ttl": _LEASE,
        },
    )


async def available(db: AsyncConnection, use: Use) -> bool:
    return bool(
        await db.scalar(
            text("""
        SELECT count(*)=2 FROM send_runtime_heartbeat
        WHERE component IN (:broker,:control) AND last_success_at IS NOT NULL
          AND statement_timestamp() >= last_heartbeat_at
          AND statement_timestamp()<lease_until
    """),
            {"broker": "notify-broker-" + use, "control": "notify-control-" + use},
        )
    )


async def require_capacity(db: AsyncConnection) -> None:
    """仅供发单和预览。诊断、核账与已开始的结案不使用入口闸门。"""
    if not await available(db, "accept") or not await db.scalar(
        text("""
        SELECT (SELECT count(*) FROM (SELECT 1 FROM notify_outbox
          WHERE status IN ('ready','leased','published') LIMIT 5000) w)<5000
        AND (SELECT count(*) FROM (SELECT 1 FROM notify_callback_task
          WHERE status NOT IN ('delivered','dead') LIMIT 200) c)<200
    """)
    ):
        raise busy()


class Sampler:
    def __init__(self, domain: Domain, engine: ManagedAsyncEngine, settings: Settings) -> None:
        self.domain = domain
        self.engine = engine
        self.settings = settings
        self.levels = Levels()
        self.next = 0.0
        self.valid_until = 0.0
        self.live = False

    async def poll(self) -> bool:
        """每进程每秒至多采一次。故障时必须重新建立三次正常样本。"""
        now = monotonic()
        if now < self.next:
            return self.live
        if now >= self.valid_until:
            self.levels = Levels()
        # 不在采样开始时续期。任一 await 被派发时间片取消，下一轮均从零恢复。
        self.valid_until = 0.0
        self.live = False
        self.next = now + 1.0
        deadline = now + _LEASE.total_seconds()
        try:
            url = (
                self.settings.redis_control_url
                if self.domain == "control"
                else self.settings.redis_broker_url
            )
            client = cast(Monitor, redis_client(url))
            async with asyncio.timeout(0.15):
                bps = utilization(await client.execute_command("INFO", "memory"))
        except (OSError, TimeoutError, RedisError, ValueError, RuntimeError):
            bps = 10000
        state = self.levels.observe(bps)
        try:
            async with asyncio.timeout(_LEASE.total_seconds()), self.engine.begin() as db:
                head = (await db.execute(text(release.HEAD_QUERY))).one()
                if (
                    release.unique_revision(head.cnt, head.rev) != release.NEW
                    or monotonic() >= deadline
                ):
                    return False
                await record(db, self.domain, state)
            self.valid_until = deadline
            self.live = state[1]
        except (SQLAlchemyError, OSError, TimeoutError, RuntimeError, ValueError) as exc:
            LOGGER.warning(
                "notification pressure unavailable", extra={"error_type": type(exc).__name__}
            )
        return self.live


async def control_monitor(settings: Settings) -> None:
    """API 只访问控制域。后台调度器只访问 Broker。"""
    sampler = Sampler("control", notify_pool("accept"), settings)
    from app.notify.backlog import refresh

    check_at = monotonic()
    while True:
        await sampler.poll()
        if monotonic() >= check_at:
            check_at = monotonic() + 5
            try:
                async with asyncio.timeout(0.4), sampler.engine.begin() as db:
                    head = (await db.execute(text(release.HEAD_QUERY))).one()
                    if release.unique_revision(head.cnt, head.rev) == release.NEW:
                        await refresh(db)
            except (SQLAlchemyError, RuntimeError, TimeoutError, OSError) as exc:
                LOGGER.warning(
                    "notification backlog refresh deferred",
                    extra={"error_type": type(exc).__name__},
                )
        await asyncio.sleep(1)
