"""非审计业务数据的保留期清理编排。"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime
from time import monotonic
from typing import Protocol

# 子表在父表前进入轮转；页内提交的进度就是续作事实，无需另建任务状态表。
CLEANUP_TABLES = (
    "raw",
    "unmatched",
    "idempotency",
    "idempotency_claims",
    "jobs",
    "outbox",
    "worker_lease_events",
    "callbacks",
    "callback_events",
    "usage_chunk_allocations",
    "usage_frequency",
    "usage_quota",
    "usage",
    "usage_projection",
    "usage_alias",
    "usage_subject",
)
CleanupCursor = tuple[object, ...]


@dataclass(frozen=True, slots=True)
class LifecyclePolicy:
    raw_days: int
    unmatched_days: int
    job_days: int
    usage_days: int = 90
    runtime_event_days: int = 30


@dataclass(frozen=True, slots=True)
class CleanupCounts:
    raw: int = 0
    unmatched: int = 0
    idempotency: int = 0
    jobs: int = 0
    usage: int = 0
    runtime_events: int = 0
    has_more: bool = False

    @property
    def total(self) -> int:
        return sum(getattr(self, field.name) for field in fields(self) if field.name != "has_more")

    def plus(self, other: CleanupCounts) -> CleanupCounts:
        return CleanupCounts(
            **{
                field.name: (
                    self.has_more or other.has_more
                    if field.name == "has_more"
                    else getattr(self, field.name) + getattr(other, field.name)
                )
                for field in fields(self)
            }
        )


@dataclass(frozen=True, slots=True)
class CleanupPage:
    affected: int
    cursor: CleanupCursor | None
    counts: CleanupCounts = CleanupCounts()


class HousekeepingRepository(Protocol):
    async def policy(self) -> LifecyclePolicy: ...

    async def cleanup_page(
        self,
        table: str,
        policy: LifecyclePolicy,
        *,
        cutoff: datetime,
        cursor: CleanupCursor | None,
        limit: int,
    ) -> CleanupPage: ...


class HousekeepingService:
    """固定 cutoff、表间轮转和主键游标；有界短事务失败后从剩余事实续作。"""

    def __init__(
        self,
        repository: HousekeepingRepository,
        *,
        batch_size: int = 500,
        max_pages: int = 64,
        max_seconds: float = 30,
    ) -> None:
        if not 1 <= batch_size <= 1000 or not 1 <= max_pages <= 256:
            raise ValueError("invalid housekeeping page budget")
        if not 0 < max_seconds <= 120:
            raise ValueError("invalid housekeeping run budget")
        self.repository = repository
        self.batch_size = batch_size
        self.max_pages = max_pages
        self.max_seconds = max_seconds

    async def run(self, *, cutoff: datetime | None = None) -> CleanupCounts:
        cutoff = cutoff or datetime.now(UTC)
        if cutoff.tzinfo is None or cutoff.utcoffset() is None:
            raise ValueError("housekeeping cutoff must include timezone")
        deadline = monotonic() + self.max_seconds
        policy = await self.repository.policy()
        pending = deque(CLEANUP_TABLES)
        cursors: dict[str, CleanupCursor | None] = dict.fromkeys(CLEANUP_TABLES)
        counts = CleanupCounts()
        for _ in range(self.max_pages):
            if not pending or monotonic() >= deadline:
                break
            table = pending.popleft()
            page = await self.repository.cleanup_page(
                table,
                policy,
                cutoff=cutoff,
                cursor=cursors[table],
                limit=self.batch_size,
            )
            counts = counts.plus(page.counts)
            cursors[table] = page.cursor
            if page.affected:
                pending.append(table)
                parents = {
                    "callbacks": ("callback_events",),
                    "idempotency": ("idempotency_claims",),
                    "usage_chunk_allocations": ("usage_frequency", "usage_quota", "usage"),
                    "usage_frequency": ("usage", "usage_alias", "usage_subject"),
                    "usage_quota": ("usage",),
                    "usage_alias": ("usage_subject",),
                }.get(table, ())
                for parent in parents:
                    cursors[parent] = None
                    if parent not in pending:
                        pending.append(parent)
        return replace(counts, has_more=bool(pending))
