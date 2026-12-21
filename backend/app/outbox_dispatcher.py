"""独立 PostgreSQL Outbox dispatcher；不依赖 Celery beat 触发自身。"""

from __future__ import annotations

import asyncio
import logging
import signal
from time import monotonic

from app.core.runtime_resources import (
    close_runtime_resources,
    configure_runtime_resources,
)
from app.core.sql_repository import SqlRepositoryBase
from app.services.alert_repository import SqlAlertService
from app.services.outbox import OUTBOX_BACKLOG_ALERT_SECONDS, OutboxDispatcher
from app.services.outbox_queue import CeleryOutboxPublisher
from app.services.outbox_repository import SqlOutboxRepository
from app.services.outbox_wakeup import idle, wakeup
from app.settings import get_settings

LOGGER = logging.getLogger(__name__)


async def dispatch_forever(*, stop: asyncio.Event, idle_seconds: float = 1.0) -> None:
    """持续领取 due 事件；broker 故障只推进持久化重试，不退出或丢事件。"""

    if not 0.1 <= idle_seconds <= 30:
        raise ValueError("invalid outbox idle interval")
    dispatcher = OutboxDispatcher(
        SqlOutboxRepository(),
        CeleryOutboxPublisher(),
    )
    if isinstance(dispatcher.repository, SqlRepositoryBase):
        async with wakeup(dispatcher.repository._engine()) as wake:
            await _poll(dispatcher, stop, idle_seconds, wake)
    else:
        await _poll(dispatcher, stop, idle_seconds, None)


async def _poll(
    dispatcher: OutboxDispatcher,
    stop: asyncio.Event,
    idle_seconds: float,
    wake: asyncio.Event | None,
) -> None:
    """每轮按原有租约领取，提示本身不包含事件标识也不能触发发布。"""
    repository = dispatcher.repository
    # 批次任务会异步生成分片任务。成功派发后短暂加快空轮询，避免两次整秒等待。
    # 连续空闲或数据库错误均退回原有周期，不对故障循环加压。
    followups = 0
    extra = None
    if isinstance(repository, SqlRepositoryBase) and repository.settings.notify_flags["publisher"]:
        from app.notify.dispatch import Slice

        extra = Slice(repository._engine(), repository.settings)
    next_monitor_at = monotonic()
    while not stop.is_set():
        failed = False
        try:
            published = await dispatcher.dispatch_once(stop=stop)
        except Exception as exc:
            LOGGER.error(
                "outbox dispatch iteration failed",
                extra={"error_type": type(exc).__name__},
            )
            published = 0
            failed = True
            followups = 0
        if stop.is_set():
            break
        now = monotonic()
        if now >= next_monitor_at and isinstance(repository, SqlOutboxRepository):
            next_monitor_at = now + 60
            try:
                stats = await repository.stats()
                if stats.dead or stats.oldest_age_seconds >= OUTBOX_BACKLOG_ALERT_SECONDS:
                    await SqlAlertService().emit(
                        alert_type="outbox_backlog",
                        level="crit" if stats.dead else "warn",
                        title="事务性 Outbox 存在积压或死信",
                        detail={
                            "pending": stats.pending,
                            "published": stats.published,
                            "processing": stats.processing,
                            "dead": stats.dead,
                            "oldest_age_seconds": stats.oldest_age_seconds,
                        },
                        dedup_key="outbox_backlog",
                        dedup_hours=1,
                    )
            except Exception as exc:
                LOGGER.error(
                    "outbox monitor iteration failed",
                    extra={"error_type": type(exc).__name__},
                )
        if extra and not failed and not stop.is_set():
            try:
                await extra.turn(stop)
            except Exception as exc:
                LOGGER.error(
                    "notification dispatch unavailable", extra={"error_type": type(exc).__name__}
                )
        if published:
            followups = 2
            continue
        interval = idle_seconds
        if followups:
            interval = min(idle_seconds, 0.15 if followups == 2 else 0.3)
            followups -= 1
        await idle(stop, None if failed else wake, interval)


async def _run() -> None:
    """作为容器 PID 1 显式接收 SIGTERM，完成在途回写后关闭连接。"""
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    configure_runtime_resources(get_settings(), component="background")
    try:
        await dispatch_forever(stop=stop)
    finally:
        await close_runtime_resources()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
