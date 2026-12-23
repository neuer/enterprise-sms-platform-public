"""仅持有 beat 单例租约的父进程在本地调度，不向 Broker 投递维护命令。"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.jobtrack import JOB_SPECS, JobSpec, tracked_job
from app.core.runtime_resources import (
    ASYNCPG_ERRORS,
    ManagedAsyncEngine,
    close_runtime_resources,
    database_engine,
)
from app.notify.release import HEAD_QUERY, NEW, unique_revision
from app.notify.results import aggregate
from app.settings import get_settings

_LOG = logging.getLogger(__name__)
NAME = "notify_maintenance"
_ERASE = text("SELECT notify_erase_payload(:oid,1)")
_CONVERGE = text("SELECT notify_converge_unknown(:oid)")
_CORRECTED = text(
    "SELECT overall_status <> 'completed_unknown' FROM notify_order WHERE order_id=:oid"
)
_ELIGIBLE = """o.terminal_at IS NOT NULL AND o.payload_erased_at IS NULL
         AND o.payload_expires_at<=statement_timestamp()
         AND (o.legal_hold_until IS NULL OR o.legal_hold_until<=statement_timestamp())"""
_LIMITS = {"unknown": 32, "result": 64, "late": 16, "verify": 128, "notice": 128}
_DUE = {
    "unknown": """EXISTS(SELECT FROM notify_leg l WHERE l.order_id=o.order_id
       AND l.status IN ('unknown_pending','bridge_commit_unknown')
       AND l.reconcile_until<=statement_timestamp())""",
    "result": """o.terminal_at IS NULL AND (
       o.overall_status IN ('rejected','expired','cancelled') OR
       (o.overall_status IN ('queued','dispatching') AND EXISTS(SELECT FROM notify_leg l
        WHERE l.order_id=o.order_id AND l.status IN ('dispatched_sms','awaiting_report',
          'balance_blocked','unknown_pending','delivered','failed','expired','cancelled',
          'accepted_by_provider','unknown_terminal','rejected_policy','rejected_safe'))))""",
    # 关闭短信桥接后，已移交 v1 的批次仍可能收到迟到回执。跳过有通道尝试的腿，
    # 仅由既有受限函数复核桥接映射和消息复合键，不给调度身份额外的短信读权。
    "late": """o.overall_status='completed_unknown' AND o.terminal_at IS NOT NULL
       AND EXISTS(SELECT FROM notify_leg l WHERE l.order_id=o.order_id
         AND l.status='unknown_terminal' AND NOT EXISTS (
           SELECT FROM notify_leg_attempt a WHERE a.leg_id=l.leg_id))""",
    # 受限角色没有正文、OTP 或类别读取权。库表约束区分通知的 168 小时
    # 与更早到期的 verify。分类只影响扫描顺序，删除函数仍复核全部条件。
    "verify": _ELIGIBLE + " AND o.payload_expires_at < o.terminal_at + interval '168 hours'",
    "notice": _ELIGIBLE + " AND o.payload_expires_at >= o.terminal_at + interval '168 hours'",
}
_QUERIES = {
    key: text(f"""SELECT o.order_id FROM notify_order o
  WHERE ({condition}) AND (CAST(:after AS uuid) IS NULL OR o.order_id>:after)
  ORDER BY o.order_id LIMIT :limit""")
    for key, condition in _DUE.items()
}


@dataclass
class Sweep:
    """按主键翻页，单张锁冲突、未决回调或超长寿命的订单均不阻塞后续订单。"""

    after: dict[str, UUID | None] = field(default_factory=dict)

    async def tick(
        self, engine: ManagedAsyncEngine, callbacks: bool, stop: threading.Event
    ) -> dict[str, int]:
        counts = dict.fromkeys(_DUE, 0)
        deferred = 0
        async with engine.connect() as db:
            head = (await db.execute(text(HEAD_QUERY))).one()
            if unique_revision(head.cnt, head.rev) != NEW:
                raise RuntimeError("notification maintenance requires foundation")
        for key, query in _QUERIES.items():
            if stop.is_set():
                break
            async with engine.connect() as db:
                ids = (
                    (await db.execute(query, {"after": self.after.get(key), "limit": _LIMITS[key]}))
                    .scalars()
                    .all()
                )
            for oid in ids:
                if stop.is_set():
                    return counts
                self.after[key] = oid
                try:
                    async with engine.begin() as db:
                        await db.execute(text("SET LOCAL lock_timeout='100ms'"))
                        await db.execute(text("SET LOCAL statement_timeout='1500ms'"))
                        if key in ("verify", "notice"):
                            changed = int(bool(await db.scalar(_ERASE, {"oid": oid})))
                        elif key == "unknown":
                            # 事务独立结案。释放父单、腿和预占锁后再从正常锁序投影。
                            changed = int(await db.scalar(_CONVERGE, {"oid": oid}) or 0)
                        elif key == "late":
                            # 未变化时 notify_result 返回已有版本号，不能误计为本轮修正。
                            await aggregate(db, oid, callbacks=callbacks)
                            changed = int(bool(await db.scalar(_CORRECTED, {"oid": oid})))
                        else:
                            changed = int(await aggregate(db, oid, callbacks=callbacks) > 0)
                    counts[key] += changed
                except SQLAlchemyError:
                    deferred += 1
            if len(ids) < _LIMITS[key]:
                self.after[key] = None
        if deferred:
            raise RuntimeError(f"notification maintenance deferred {deferred} orders")
        return counts


@tracked_job("notify_maintenance", expect_interval_s=60)
async def maintain(sweep: Sweep, stop: threading.Event) -> int:
    """先处理 72 小时收敛与结果，再调用数据库保留策略，禁止读取任何密文。"""
    settings = get_settings()
    if settings.sms_component != "beat" or settings.db_runtime_role != "scheduler":
        raise RuntimeError("notification maintenance requires scheduler")
    async with asyncio.timeout(min(JOB_SPECS[NAME].expect_interval_s, 20)):
        counts = await sweep.tick(
            database_engine(settings.database_url), settings.notify_flags["callback_v2"], stop
        )
    if any(counts.values()):
        _LOG.info("notification maintenance completed", extra={"counts": counts})
    return sum(counts.values())


def configure(interval: int) -> None:
    if type(interval) is not int or interval < 1:
        raise ValueError("invalid maintenance interval")
    JOB_SPECS[NAME] = JobSpec(NAME, interval)


async def _serve(interval: int, stop: threading.Event) -> None:
    sweep = Sweep()
    try:
        while not stop.is_set():
            wake = time.monotonic() + interval
            try:
                await maintain(sweep, stop)
            except (OSError, RuntimeError, SQLAlchemyError, *ASYNCPG_ERRORS) as exc:
                _LOG.error(
                    "notification maintenance deferred", extra={"error_type": type(exc).__name__}
                )
            await asyncio.to_thread(stop.wait, max(0.0, wake - time.monotonic()))
    finally:
        await close_runtime_resources()


def start() -> tuple[threading.Event, threading.Thread]:
    """在 beat 子进程创建后启动，I/O 不占用父进程的锁续期循环。"""
    interval = JOB_SPECS[NAME].expect_interval_s
    stop = threading.Event()

    def run() -> None:
        asyncio.run(_serve(interval, stop))

    thread = threading.Thread(target=run, name=NAME, daemon=True)
    thread.start()
    return stop, thread
