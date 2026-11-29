"""Prometheus 聚合指标的标签契约、事实数据类与有界单飞采集服务。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from time import monotonic
from typing import Protocol

from app.core.redis_lock import LEASE_FAILURE_REASONS
from app.core.runtime_telemetry import (
    RuntimeTelemetrySnapshot,
    runtime_telemetry_snapshot,
)
from app.vendor.codes import ERROR_POLICIES

CATEGORIES = ("verify", "notice", "market")
QUEUES = ("realtime", "bulk")
RAW_REPLAY_ELIGIBILITIES = ("automatic", "manual", "never")
UNCERTAIN_LIFECYCLE_STATES = (
    "active",
    "overdue",
    "unknown_terminal",
    "manual_resolved",
    "late_evidence",
)
SEND_ADMISSION_STATES = ("open", "degraded", "closed")
SEND_SUBMIT_OUTCOMES = (
    "submitted",
    "retry_scheduled",
    "delayed",
    "paused",
    "rejected",
    "stale",
    "failed",
    "uncertain",
    "split",
)
VENDOR_ERROR_LABELS = frozenset(str(code) for code in ERROR_POLICIES)
LEASE_EVENT_LABELS = LEASE_FAILURE_REASONS | frozenset(
    {
        "acquired",
        "takeover",
        "heartbeat_lost",
        "fencing_miss",
        "manual_retry",
        "dead",
    }
)
UNCERTAIN_EFFECT_CHANNELS = ("api", "web", "other")
UNCERTAIN_EFFECT_ACTIONS = (
    "confirm_accepted",
    "confirm_not_accepted",
    "keep_unknown",
    "resend_new_batch",
)
UNCERTAIN_EFFECT_RESULTS = ("applied", "retryable", "manual", "pending", "other")
UNCERTAIN_EFFECT_ERROR_KINDS = (
    "source_context_invalid",
    "usage_subject_invalid",
    "source_app_invalid",
    "source_category_invalid",
    "generation_mismatch",
    "actor_invalid",
    "other",
)


@dataclass(frozen=True, slots=True)
class MetricsFacts:
    """PostgreSQL 提供的无 PII 平台级聚合事实。"""

    send_rates: tuple[tuple[str, float], ...]
    vendor_errors: tuple[tuple[str, int], ...]
    uncertain: int
    callback_failures: tuple[tuple[str, int], ...]
    frequency_filtered: tuple[tuple[str, int], ...]
    poll_lags: tuple[tuple[str, float], ...]
    uncertain_lifecycle: tuple[tuple[str, int], ...] = ()
    usage_projection_mismatches: tuple[tuple[str, int], ...] = ()
    usage_projection_absolute_delta: tuple[tuple[str, int], ...] = ()
    worker_stalled_leases: tuple[tuple[str, int], ...] = ()
    worker_lease_events: tuple[tuple[str, str, int], ...] = ()
    send_db_failures: tuple[tuple[str, str, int], ...] = ()
    queue_depths: tuple[tuple[str, int], ...] = ()
    raw_replay_eligibility: tuple[tuple[str, int], ...] = ()
    system_replay_audit_pending: int = 0
    send_admission_state: str = "open"
    outbox_oldest_age_seconds: float = 0.0
    send_submit_outcomes: tuple[tuple[str, int], ...] = ()
    uncertain_effects: tuple[tuple[str, str, str, int], ...] = ()
    uncertain_effect_usage_subject_errors: tuple[tuple[str, int], ...] = ()
    uncertain_effect_oldest_pending_seconds: float = 0.0
    uncertain_effect_child_recovered: int = 0


@dataclass(frozen=True, slots=True)
class MetricsSnapshot:
    """一次 scrape 使用的 Redis 与 PostgreSQL 一致视图。"""

    queue_depths: tuple[tuple[str, int], ...]
    facts: MetricsFacts
    runtime: RuntimeTelemetrySnapshot | None = None
    snapshot_age_seconds: float = 0.0


class MetricsRepository(Protocol):
    async def load(self) -> MetricsFacts: ...


class MetricsService:
    """从 PostgreSQL 权威事实生成指标，API 不持有 broker 凭据。"""

    def __init__(
        self,
        repository: MetricsRepository,
        *,
        runtime: Callable[[], RuntimeTelemetrySnapshot] = runtime_telemetry_snapshot,
        clock: Callable[[], float] = monotonic,
        collection_timeout_s: float = 2.0,
        snapshot_ttl_s: float = 15.0,
    ) -> None:
        self.repository = repository
        self.runtime = runtime
        self.clock = clock
        self.collection_timeout_s = collection_timeout_s
        self.snapshot_ttl_s = snapshot_ttl_s
        self._refresh_lock = asyncio.Lock()
        self._cached: MetricsSnapshot | None = None
        self._cached_at: float | None = None

    async def collect(self) -> MetricsSnapshot:
        """以有界超时和 single-flight 刷新快照；失败时绝不返回旧值。"""

        now = self.clock()
        if (
            self._cached is not None
            and self._cached_at is not None
            and now - self._cached_at < self.snapshot_ttl_s
        ):
            return replace(
                self._cached,
                snapshot_age_seconds=max(0.0, now - self._cached_at),
                runtime=self.runtime(),
            )
        async with self._refresh_lock:
            now = self.clock()
            if (
                self._cached is not None
                and self._cached_at is not None
                and now - self._cached_at < self.snapshot_ttl_s
            ):
                return replace(
                    self._cached,
                    snapshot_age_seconds=max(0.0, now - self._cached_at),
                    runtime=self.runtime(),
                )
            async with asyncio.timeout(self.collection_timeout_s):
                facts = await self.repository.load()
            snapshot = MetricsSnapshot(
                queue_depths=facts.queue_depths,
                facts=facts,
                runtime=self.runtime(),
            )
            self._cached = snapshot
            self._cached_at = self.clock()
            return snapshot


def _values(items: tuple[tuple[str, float | int], ...]) -> dict[str, float]:
    return {label: float(value) for label, value in items}
