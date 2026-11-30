"""厂商状态报告轮询任务。"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

from sqlalchemy.exc import SQLAlchemyError

from app.core.jobtrack import tracked_job
from app.core.redis_lock import HeartbeatLock
from app.core.runtime_resources import redis_client
from app.core.worker_runtime import run_worker_async
from app.services.alert import emit_alert_best_effort
from app.services.alert_repository import SqlAlertService
from app.services.crypto import CryptoService
from app.services.poll_lease_events import SqlPollLeaseEvents
from app.services.raw_spill import RawSpillStore
from app.services.report_ingest import ReportIngestService
from app.services.report_repository import SqlReportRepository
from app.settings import get_settings
from app.tasks import celery_app
from app.vendor.zhihui import ZhihuiClient

LOGGER = logging.getLogger(__name__)


async def _alert_lease_lost(alerts: SqlAlertService, source: str) -> None:
    await emit_alert_best_effort(
        alerts,
        logger=LOGGER,
        log_message="poll lock alert unavailable",
        log_extra={"source": source},
        alert_type="poll_lock_expired",
        level="warn",
        title="轮询租约无法确认，已在安全点停止新拉取",
        detail={"source": source},
        dedup_key=f"poll_lock_expired:{source}",
    )


async def _watch_lease(
    lock: HeartbeatLock, alerts: SqlAlertService, source: str, events: SqlPollLeaseEvents
) -> None:
    """立即报告续租不确定，不取消正在持久化的轮询响应。"""
    await lock.wait_uncertain()
    try:
        async with asyncio.timeout(2):
            await events.record(source, lock.uncertain_reason or "renewal_unavailable")
    except (SQLAlchemyError, OSError, TimeoutError, RuntimeError, ValueError) as exc:
        LOGGER.error(
            "poll lease counter unavailable",
            extra={"source": source, "error_type": type(exc).__name__},
        )
    await _alert_lease_lost(alerts, source)


async def _finish_lease(
    lock: HeartbeatLock, watcher: asyncio.Task[None], alerts: SqlAlertService, source: str
) -> None:
    """先释放 owner，再收拢通知任务，每次持有最多发出一次主告警。"""
    released = await lock.release()
    if lock.lease_uncertain:
        await watcher
    else:
        watcher.cancel()
        with suppress(asyncio.CancelledError):
            await watcher
        if not released:
            await _alert_lease_lost(alerts, source)


async def _poll() -> int:
    settings = get_settings()
    redis = redis_client(settings.redis_control_url)
    lock = HeartbeatLock(
        redis.lock("lock:poll:report", timeout=90, blocking_timeout=0),
        ttl_s=90,
        beat_s=30,
    )
    if not await lock.acquire():
        return 0
    gateway = None
    alerts = SqlAlertService(settings)
    watcher = asyncio.create_task(
        _watch_lease(lock, alerts, "report", SqlPollLeaseEvents(settings))
    )
    try:
        gateway = ZhihuiClient.from_settings(settings)
        repository = SqlReportRepository(settings)
        count = await ReportIngestService(
            gateway,
            repository,
            CryptoService.from_settings(settings),
            alerts=alerts,
            spill=RawSpillStore.from_settings(settings),
        ).poll_once(check_lease=lock.ensure_lease)
        return count
    finally:
        try:
            if gateway is not None:
                await gateway.aclose()
        finally:
            await _finish_lease(lock, watcher, alerts, "report")


@celery_app.task(name="app.tasks.poll_report")  # type: ignore[untyped-decorator]
@tracked_job("poll_report", expect_interval_s=60)
def poll_report() -> int:
    return run_worker_async(_poll())
