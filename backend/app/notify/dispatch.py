"""短事务领取单个工作单元，在事务外发布，按全部租约字段确认。"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from time import monotonic
from typing import Literal, Protocol
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.channels.reference import CALLBACK_TASK, CHANNEL_TASK, Reference
from app.core.bounded_executor import run_bounded
from app.core.broker_authorization import check_producer
from app.core.runtime_resources import ManagedAsyncEngine
from app.notify import pressure, reap, results
from app.notify.dispatch_sql import CALLBACK_PICK, CHANNEL_PICK
from app.settings import Settings

type Stream = Literal["channel", "callback"]
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Lease:
    queue: Stream
    ref: Reference
    seq: int
    token: UUID
    epoch: int

    def identity(self) -> dict[str, object]:
        return {
            "id": self.ref.id,
            "resource": self.ref.resource_id,
            "generation": self.ref.generation,
            "kind": "channel_attempt" if self.queue == "channel" else "notify_callback",
            "seq": self.seq,
            "token": self.token,
            "epoch": self.epoch,
        }


async def claim(engine: ManagedAsyncEngine, stream: Stream) -> Lease | None:
    """游标与工作行同事务。缺游标、容量漂移和二级熔断时绝不发布。"""
    if stream not in ("channel", "callback"):
        raise ValueError("invalid notification stream")
    async with engine.begin() as db:
        await db.execute(text("SET LOCAL lock_timeout='200ms'"))
        await db.execute(text("SET LOCAL statement_timeout='250ms'"))
        cursor = (
            await db.execute(
                text("""
             SELECT max_inflight FROM notify_dispatch_cursor
             WHERE queue_name=:queue FOR UPDATE SKIP LOCKED
        """),
                {"queue": stream},
            )
        ).scalar_one_or_none()
        if cursor is None and await db.scalar(
            text("SELECT true FROM notify_dispatch_cursor WHERE queue_name=:queue"),
            {"queue": stream},
        ):
            return None
        if cursor != (1 if stream == "channel" else 200):
            raise RuntimeError("missing or incorrect dispatch cursor")
        if not await pressure.available(db, "publish"):
            return None
        row = (
            await db.execute(CHANNEL_PICK if stream == "channel" else CALLBACK_PICK)
        ).one_or_none()
        if row is None:
            return None
        return Lease(
            stream,
            Reference(row.id, row.resource_id, row.generation),
            row.task_seq,
            row.lease_id,
            row.lease_epoch,
        )


async def acknowledge(engine: ManagedAsyncEngine, lease: Lease) -> bool:
    """慢 ACK 不得覆盖抢先完成、跨代重排或新租约。"""
    async with engine.begin() as db:
        updated = await db.scalar(
            text("""
            UPDATE notify_outbox SET status='published',lease_id=NULL,
                   next_check_at=clock_timestamp()+interval '60 seconds'
             WHERE id=:id AND kind=:kind AND resource_id=:resource
               AND generation=:generation AND task_seq=:seq AND status='leased'
               AND lease_id=:token AND lease_epoch=:epoch
               AND next_check_at>clock_timestamp()
             RETURNING true
        """),
            lease.identity(),
        )
        return updated is True


class Publisher(Protocol):
    async def publish(self, lease: Lease, budget: float) -> None: ...


class Broker:
    def __init__(self, settings: Settings):
        self.settings = settings

    async def publish(self, lease: Lease, budget: float) -> None:
        """队列只含三项标识，禁用 Celery 自动重试。慢发布由租约回收判断结果。"""
        from app.tasks import celery_app

        task = CHANNEL_TASK if lease.queue == "channel" else CALLBACK_TASK
        check_producer(self.settings.redis_broker_role, lease.queue, task)
        if self.settings.redis_broker_role != "dispatcher":
            raise PermissionError("dispatcher required")
        await run_bounded(
            celery_app.send_task,
            task,
            args=[],
            kwargs=lease.ref.wire(),
            queue=lease.queue,
            task_id=str(lease.ref.id),
            ignore_result=True,
            retry=False,
            timeout_s=budget,
        )


@dataclass(slots=True)
class _Round:
    rows: int = 0


class Slice:
    def __init__(
        self, engine: ManagedAsyncEngine, settings: Settings, publisher: Publisher | None = None
    ):
        self.engine = engine
        self.settings = settings
        self.publisher = publisher or Broker(settings)
        self.monitor = pressure.Sampler("broker", engine, settings)
        self.callback_first = False
        self.allowed = False
        self.next_step = 0
        self.channel_cursor = reap.Cursor()
        self.result_cursor = results.ResultCursor()
        self.reap_at = self.close_at = self.alert_at = 0.0

    async def _publish(self, stop: asyncio.Event, end: float, progress: _Round) -> None:
        """只信有效采样。领取时再由数据库核两个域的租约。"""
        if not self.allowed:
            return
        streams: list[Stream] = []
        if self.settings.notify_flags["channel"]:
            streams.append("channel")
        if self.settings.notify_flags["callback_v2"]:
            streams.append("callback")
        if self.callback_first:
            streams.reverse()
        self.callback_first = not self.callback_first
        while streams and progress.rows < 32 and not stop.is_set() and monotonic() < end:
            queue = streams.pop(0)
            lease = await claim(self.engine, queue)
            if lease is None:
                continue
            progress.rows += 1
            left = end - monotonic()
            if left <= 0 or stop.is_set():
                break
            await self.publisher.publish(lease, left)
            if monotonic() >= end:
                break
            await acknowledge(self.engine, lease)
            streams.append(queue)

    async def turn(self, stop: asyncio.Event) -> int:
        """原生心跳后最多 32 行或 300ms。超时从下一项继续，避免慢扫描饿死采样。"""
        end = monotonic() + 0.300
        progress = _Round()
        step = -1
        try:
            async with asyncio.timeout(0.300):
                for _ in range(5):
                    if stop.is_set() or progress.rows >= 32 or monotonic() >= end:
                        break
                    if self.next_step in (1, 2) and not reap.has_budget(end):
                        break
                    step = self.next_step
                    self.next_step = (step + 1) % 5
                    if step == 0:
                        self.allowed = False
                        self.allowed = await self.monitor.poll()
                    elif step == 1:
                        if (
                            self.settings.notify_flags["channel"]
                            and monotonic() >= self.reap_at
                            and progress.rows <= 24
                        ):
                            self.reap_at = monotonic() + 1
                            progress.rows += await reap.scan(
                                self.engine, stop, self.channel_cursor, end
                            )
                    elif step == 2:
                        if monotonic() >= self.close_at and progress.rows <= 16:
                            self.close_at = monotonic() + 1
                            progress.rows += await results.scan(
                                self.engine,
                                stop,
                                callbacks=self.settings.notify_flags["callback_v2"],
                                cursor=self.result_cursor,
                                deadline=end,
                            )
                    elif step == 3:
                        if monotonic() >= self.alert_at:
                            await results.dead_alert(self.engine, self.settings)
                            self.alert_at = monotonic() + 30
                    else:
                        await self._publish(stop, end, progress)
        except (TimeoutError, SQLAlchemyError, OSError, RuntimeError, ValueError) as exc:
            LOGGER.warning(
                "notification dispatch deferred step=%d type=%s", step, type(exc).__name__
            )
        return progress.rows
