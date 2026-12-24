"""D132 影子核账。无投递、无扣款、无展示正文，只输出聚合量和闭集问题编号。"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.auth.notify import notify_pool
from app.notify.source import has_bridge_schema
from app.services.alert_repository import TransactionalAlertRepository
from app.services.anomaly import GatewaySample
from app.services.notify.shadow_sql import BRIDGES, DAY, FINANCE, HEALTH
from app.services.stats import SHANGHAI, notification_business_total, success_rate

LOGGER = logging.getLogger(__name__)
_DIFFERENCES = (
    "parent_mismatch",
    "attempt_mismatch",
    "mapping_mismatch",
    "ledger_mismatch",
    "receipt_mismatch",
    "day_mismatch",
    "daily_mismatch",
    "orphan_source",
    "orphan_charge",
    "orphan_receipt",
    "unmatched",
    "unknown_refund",
)


@dataclass(frozen=True, slots=True)
class Snapshot:
    day: date
    counts: dict[str, int]

    @property
    def differences(self) -> dict[str, int]:
        out = {k: self.counts[k] for k in _DIFFERENCES if self.counts[k]}
        if self.counts["billed"] != self.counts["ledger_segments"]:
            out["usage_total"] = abs(self.counts["billed"] - self.counts["ledger_segments"])
        if self.counts["physical_segments"] != self.counts["snapshot_segments"]:
            out["daily_total"] = abs(
                self.counts["physical_segments"] - self.counts["snapshot_segments"]
            )
        return out

    @property
    def comparable(self) -> bool:
        return (
            self.counts["orders"] > 0
            and self.counts["legs"] > 0
            and self.counts["pending"] == 0
            and not self.differences
        )

    def public(self) -> dict[str, object]:
        c = self.counts
        return dict(
            day=self.day.isoformat(),
            facts=dict(c),
            issues=self.differences,
            comparable=self.comparable,
            business=notification_business_total(c["orders"], c["batches"], c["bridges"]),
            order_success_rate=success_rate(c["delivered_orders"], c["failed_orders"]),
            sms_success_rate=success_rate(c["delivered_sms"], c["failed_sms"]),
        )


async def _read_day(db: AsyncConnection, day: date) -> Snapshot:
    lo = datetime.combine(day, time.min, SHANGHAI)
    params = {"lo": lo, "hi": lo + timedelta(days=1), "day": day}
    counts: dict[str, int] = {}
    for query in (DAY, BRIDGES, FINANCE):
        row = (await db.execute(query, params)).mappings().one()
        for key, value in row.items():
            if not isinstance(key, str) or key in counts or type(value) is not int or value < 0:
                raise ValueError("invalid shadow result")
            counts[key] = value
    return Snapshot(day, counts)


async def reconcile_day(day: date) -> Snapshot:
    """先锁定一致的只读视图。空日和未决日可观测但不能签发通过。"""
    if type(day) is not date or day == date.max:
        raise ValueError("invalid shadow day")
    async with notify_pool("accept").connect() as connection:
        db = await connection.execution_options(
            isolation_level="SERIALIZABLE", postgresql_readonly=True
        )
        async with db.begin():
            await db.execute(text("SET LOCAL lock_timeout='150ms'"))
            if await db.scalar(
                text("SHOW transaction_read_only")
            ) != "on" or not await has_bridge_schema(db):
                raise ValueError("unavailable notification foundation")
            return await _read_day(db, day)


async def _record(problem: str, day: date, fields: dict[str, object]) -> None:
    """独立直接写 log-sink，记录失败也通过本地日志暴露，绝不走通知网关。"""
    LOGGER.error("notify_monitor_failure", extra={"condition": problem, "day": day.isoformat()})
    async with notify_pool("accept").begin() as db:
        await db.execute(text("SET LOCAL lock_timeout='150ms'"))
        await TransactionalAlertRepository(db).claim(
            alert_type=problem,
            level="crit",
            title="通知巡检异常，请暂停扩大投递范围并核实原始记录",
            detail=dict(day=day.isoformat(), **fields),
            channels="log-sink",
            dedup_key=problem + ":" + day.isoformat(),
            dedup_hours=24,
        )


class Watch:
    """使用现有 API 心跳领导租约。每轮检查在途工作，每天复核上一日和迟到修正。"""

    def __init__(self, *, check_heartbeats: bool) -> None:
        self.check_heartbeats = check_heartbeats
        self.next_day: date | None = None
        self.offset = 0

    async def scan(self) -> None:
        async with notify_pool("accept").connect() as db:
            await db.execute(text("SET LOCAL lock_timeout='150ms'"))
            if not await has_bridge_schema(db):
                return
            row = (await db.execute(HEALTH)).mappings().one()
            sample = GatewaySample(
                row["total"],
                row["unknown"],
                row["queue_age"],
                row["scan_seconds"],
                row["stale_heartbeats"] if self.check_heartbeats else 0,
            )
            today = row["today"]
        failed = False
        for problem in sample.problems():
            try:
                await _record(problem, today, {**asdict(sample), "unknown_bps": sample.unknown_bps})
            except (SQLAlchemyError, OSError, ValueError, RuntimeError):
                # 每条告警各自提交。单次落库失败不能阻断其他信号，也不能把本轮记为成功。
                LOGGER.error("notify_monitor_record_failed", extra={"condition": problem})
                failed = True
        if self.next_day != today:
            self.next_day = today
            self.offset = 0
        day = today - timedelta(days=self.offset + 1)
        # 先推进再查询，异常日下轮循环重试，避免其余日期永远得不到检查。
        self.offset = (self.offset + 1) % 7
        result = await reconcile_day(day)
        if result.differences:
            await _record("notify_reconcile", result.day, dict(issues=result.differences))
        if failed:
            raise RuntimeError("notification alert recording failed")
