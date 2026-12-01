"""Prometheus 平台聚合指标的领域快照与文本渲染。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from time import monotonic
from typing import Protocol

from prometheus_client import CollectorRegistry, Gauge, generate_latest

from app.core.auth.capacity_metrics import append_capacity_metrics
from app.core.auth.observability import AuthObservabilitySnapshot, auth_observability_snapshot
from app.core.redis_lock import LEASE_FAILURE_REASONS
from app.core.runtime_telemetry import RuntimeTelemetrySnapshot, runtime_telemetry_snapshot
from app.services.send_db_errors import SEND_DB_REASONS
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
    {"acquired", "takeover", "heartbeat_lost", "fencing_miss", "manual_retry", "dead"}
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
_LEASE_TASK_KINDS = frozenset({"callback", "export", "poll_report", "poll_reply"})
_SESSION_POLICY_SOURCES = frozenset({"postgres", "redis"})
_TOKEN_ISSUE_PROVIDERS = frozenset({"ad", "local"})
_ACCESS_ONLY_PROVIDERS = frozenset({"local", "ad", "other"})

_METRIC_DOCS: dict[str, str] = {
    "sms_metrics_snapshot_age_seconds": "Age of the successfully collected dependency snapshot.",
    "sms_queue_depth": "Celery business queue depth.",
    "sms_send_admission": (
        "Persisted send admission state; expired or missing control state is closed."
    ),
    "sms_outbox_oldest_age_seconds": "Age in seconds of the oldest active Outbox event.",
    "sms_send_submit_outcome": "Vendor submit() diagnostic counts by low-cardinality outcome.",
    "sms_send_rate_per_second": (
        "Recipient messages submitted to vendor per second over five minutes."
    ),
    "sms_vendor_error_chunks": "Current failed or retrying chunks grouped by vendor code.",
    "sms_uncertain_chunks": "Current chunks with an uncertain vendor submission result.",
    "sms_uncertain_lifecycle_chunks": (
        "Uncertain lifecycle counts by active, overdue, terminal, resolved and late evidence."
    ),
    "sms_uncertain_effect": (
        "Uncertain dual-control effect counts by source channel, action and result."
    ),
    "sms_uncertain_effect_usage_subject_error": (
        "Manual intervention counts caused by unrecoverable usage subject errors."
    ),
    "sms_uncertain_effect_oldest_pending_seconds": (
        "Age in seconds of the oldest pending uncertain effect."
    ),
    "sms_uncertain_effect_child_recovered": (
        "Uncertain resend child batches recovered by biz_id after worker crash."
    ),
    "sms_callback_failures": "Current callback tasks that are retrying or dead.",
    "sms_frequency_filtered_messages": (
        "Messages removed by frequency limits during the current Shanghai day."
    ),
    "sms_poll_lag_seconds": "Seconds since the latest successful vendor poll.",
    "sms_usage_projection_drift_dimensions": (
        "Redis usage projection dimensions that differ from PostgreSQL facts."
    ),
    "sms_usage_projection_drift_absolute_delta": (
        "Absolute Redis/PostgreSQL usage projection delta."
    ),
    "sms_worker_stalled_leases": "Expired callback/export execution leases awaiting takeover.",
    "sms_worker_lease_events": (
        "Persisted worker lease lifecycle and poll renewal failure events."
    ),
    "sms_send_db_failures": "Persisted send database failures; unavailable writes are logged.",
    "sms_raw_replay_eligibility": "raw_vendor_log rows grouped by persisted replay eligibility.",
    "sms_raw_system_replay_audit_pending": (
        "processed raw rows still waiting for a system replay audit rewrite."
    ),
    "sms_runtime_event_loop_delay_seconds": (
        "Most recently completed API event loop scheduling delay sample; process local."
    ),
    "sms_runtime_event_loop_delay_peak_seconds": (
        "API event loop scheduling delay high-water mark since monitor start; process local."
    ),
    "sms_runtime_process_resident_memory_bytes": (
        "API process resident memory high-water mark in bytes, not current RSS."
    ),
    "sms_runtime_database_connections": "API process database pool connections.",
    "sms_database_pool_connections": "Process database pool connections by bounded component.",
    "sms_database_pool_budget": "Maximum process database connections by bounded component.",
    "sms_database_pool_acquisitions_total": (
        "Database connection acquisitions observed by component."
    ),
    "sms_database_pool_wait_seconds_total": (
        "Cumulative database connection acquisition wait by component."
    ),
    "sms_database_pool_timeouts_total": "Database pool acquisition timeouts observed by component.",
    "sms_database_pool_leaked_connections_total": (
        "Connections still checked out when a component shut down."
    ),
    "sms_runtime_redis_connections": "API process Redis pool connections.",
    "auth_transition_created_total": "Auth lock/ban transitions that attempted persistent audit.",
    "auth_transition_audit_success_total": (
        "Auth lock/ban transitions whose audit insert succeeded or deduped."
    ),
    "auth_transition_audit_failure_total": (
        "Auth lock/ban transitions whose audit insert failed closed."
    ),
    "auth_transition_pending": "Auth lock/ban transitions waiting for durable audit.",
    "auth_transition_oldest_pending_seconds": "Age of the oldest pending auth transition.",
    "auth_transition_claim_total": "Writer lease claims for auth transitions.",
    "auth_transition_lease_expired_total": (
        "Auth transition writer leases that expired before ACK."
    ),
    "auth_transition_retry_total": "Auth transition writer retries after a failed audit write.",
    "auth_transition_dead_total": "Auth transitions that exhausted the documented recovery limit.",
    "auth_transition_database_duration_seconds": "Last auth transition audit write duration.",
    "auth_transition_orphan_total": "Orphan auth transitions removed from the due index.",
    "auth_transition_integrity_repair_total": "Auth transition Hash/Due integrity repairs.",
    "auth_transition_envelope_invalid_total": (
        "Auth transition envelopes rejected for a missing field class."
    ),
    "auth_transition_pending_without_due": (
        "Non-terminal auth transitions missing a due index member."
    ),
    "auth_transition_due_without_payload": (
        "Due index members whose immutable envelope is missing."
    ),
    "auth_transition_integrity_scan_cycles_completed": (
        "Completed auth transition hash-scan cycles."
    ),
    "auth_transition_integrity_scan_in_progress": (
        "Whether an auth transition hash-scan cycle is in progress."
    ),
    "auth_transition_integrity_scan_processed": (
        "Auth transition hash keys processed in the last reconcile tick."
    ),
    "auth_transition_integrity_scan_age_seconds": (
        "Seconds since the last completed auth transition hash-scan cycle."
    ),
    "auth_transition_integrity_stats_complete": (
        "Whether integrity gauges are from the last complete stats cycle."
    ),
    "auth_transition_dead_letter_total": (
        "Operational dead-letter facts for orphaned auth transitions."
    ),
    "auth_admit_total": "Login admit outcomes on the Redis-first path.",
    "auth_policy_cache_hit_total": "Auth guard policy cache hits.",
    "auth_policy_cache_miss_total": "Auth guard policy cache misses.",
    "auth_policy_load_failure_total": "Auth guard policy load failures.",
    "auth_policy_snapshot_age_seconds": "Age of the last usable auth guard policy snapshot.",
    "auth_guard_db_queries_total": "PostgreSQL queries issued by the auth guard policy loader.",
    "auth_session_policy_revision": "Authoritative AD session policy revision by source.",
    "auth_session_policy_publish_total": "AD session policy Redis CAS publish outcomes.",
    "auth_session_policy_reconcile_total": "AD session policy reconciler outcomes.",
    "auth_session_policy_conflict_total": "AD session policy version conflicts.",
    "auth_session_policy_snapshot_age_seconds": (
        "Age of the last usable AD session policy Redis snapshot."
    ),
    "auth_session_policy_publish_lag_seconds": (
        "PostgreSQL minus Redis AD session policy revision lag."
    ),
    "auth_token_issue_policy_revision": "Last AD token issue policy revision by provider.",
    "auth_token_issue_policy_load_total": "AD token issue policy load outcomes.",
    "auth_token_issue_policy_mismatch_total": "AD token issue policy field mismatches.",
    "auth_token_issue_denied_total": "AD token issue denials.",
    "auth_legacy_policy_fallback_total": (
        "Legacy AD session policy fallback count; must stay zero."
    ),
    "web_session_mode_total": "Web login session mode outcomes.",
    "web_access_only_login_total": "Access-only web logins by provider class.",
    "web_access_only_refresh_block_total": (
        "Rejected refresh or upgrade attempts against access-only sessions."
    ),
    "web_old_refresh_revoked_on_access_only_login_total": (
        "Old refresh family disposal during access-only login."
    ),
}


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

    def _fresh_cached(self, now: float) -> MetricsSnapshot | None:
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
        return None

    async def collect(self) -> MetricsSnapshot:
        """以有界超时和 single-flight 刷新快照；失败时绝不返回旧值。"""

        if (cached := self._fresh_cached(self.clock())) is not None:
            return cached
        async with self._refresh_lock:
            if (cached := self._fresh_cached(self.clock())) is not None:
                return cached
            async with asyncio.timeout(self.collection_timeout_s):
                facts = await self.repository.load()
            snapshot = MetricsSnapshot(
                queue_depths=facts.queue_depths, facts=facts, runtime=self.runtime()
            )
            self._cached = snapshot
            self._cached_at = self.clock()
            return snapshot


def _values(items: Sequence[tuple[str, float | int]]) -> dict[str, float]:
    return {label: float(value) for label, value in items}


@dataclass(frozen=True, slots=True)
class GaugeSpec:
    """统一声明式 Prometheus Gauge 渲染规格。"""

    labels: tuple[str, ...] = ()
    scalar: float | None = None
    samples: tuple[tuple[tuple[str, ...], float], ...] = ()


type GaugeEntry = GaugeSpec | float | int


def _e(label: str, choices: tuple[str, ...], items: Sequence[tuple[str, float | int]]) -> GaugeSpec:
    mapped = _values(items)
    return GaugeSpec((label,), samples=tuple(((c,), mapped.get(c, 0.0)) for c in choices))


def _p(
    label: str,
    items: Iterable[tuple[str, float | int]],
    allowed: frozenset[str] | None = None,
) -> GaugeSpec:
    samples = tuple(((k,), float(v)) for k, v in items if allowed is None or k in allowed)
    return GaugeSpec((label,), samples=samples)


def _t(labels: tuple[str, str], items: Iterable[tuple[str, str, float | int]]) -> GaugeSpec:
    return GaugeSpec(labels, samples=tuple(((k1, k2), float(v)) for k1, k2, v in items))


def _register_gauges(registry: CollectorRegistry, entries: Mapping[str, GaugeEntry]) -> None:
    for name, entry in entries.items():
        doc = _METRIC_DOCS[name]
        if isinstance(entry, (int, float)):
            Gauge(name, doc, registry=registry).set(float(entry))
            continue
        gauge = Gauge(name, doc, entry.labels, registry=registry)
        if entry.scalar is not None:
            gauge.set(entry.scalar)
        for label_values, value in entry.samples:
            gauge.labels(*label_values).set(value)


def _vendor_errors_spec(items: Sequence[tuple[str, int]]) -> GaugeSpec:
    totals: dict[str, int] = {}
    for code, count in items:
        label = code if code in VENDOR_ERROR_LABELS else "other"
        totals[label] = totals.get(label, 0) + count
    return GaugeSpec(
        ("code",), samples=tuple(((code,), float(cnt)) for code, cnt in sorted(totals.items()))
    )


def _uncertain_effects_spec(items: Sequence[tuple[str, str, str, int]]) -> GaugeSpec:
    totals: dict[tuple[str, str, str], float] = {}
    for ch, act, res, cnt in items:
        if act not in UNCERTAIN_EFFECT_ACTIONS:
            continue
        key = (
            ch if ch in UNCERTAIN_EFFECT_CHANNELS else "other",
            act,
            res if res in UNCERTAIN_EFFECT_RESULTS else "other",
        )
        totals[key] = totals.get(key, 0.0) + float(cnt)
    samples = tuple(
        ((ch, act, res), totals.get((ch, act, res), 0.0))
        for ch in UNCERTAIN_EFFECT_CHANNELS
        for act in UNCERTAIN_EFFECT_ACTIONS
        for res in UNCERTAIN_EFFECT_RESULTS
    )
    return GaugeSpec(("source_channel", "action", "result"), samples=samples)


def _lease_events_spec(items: Sequence[tuple[str, str, int]]) -> GaugeSpec:
    totals: dict[tuple[str, str], int] = {}
    for kind, event, cnt in items:
        key = (
            kind if kind in _LEASE_TASK_KINDS else "other",
            event if event in LEASE_EVENT_LABELS else "other",
        )
        totals[key] = totals.get(key, 0) + cnt
    return GaugeSpec(
        ("task_kind", "event"),
        samples=tuple(((k, e), float(c)) for (k, e), c in sorted(totals.items())),
    )


def _runtime_specs(rt: RuntimeTelemetrySnapshot) -> dict[str, GaugeEntry]:
    inst, res, comps = rt.process_instance, rt.resources, rt.resources.database_components
    pool_samples = tuple(
        s
        for c in comps
        for s in (
            ((inst, c.component, "open"), float(c.open)),
            ((inst, c.component, "checked_out"), float(c.checked_out)),
        )
    )
    cl = ("process_instance", "component")
    specs: dict[str, GaugeEntry] = {
        "sms_runtime_event_loop_delay_seconds": _p(
            "process_instance", ((inst, rt.event_loop_delay_seconds),)
        ),
        "sms_runtime_event_loop_delay_peak_seconds": _p(
            "process_instance", ((inst, rt.event_loop_delay_peak_seconds),)
        ),
        "sms_runtime_process_resident_memory_bytes": _p(
            "process_instance", ((inst, rt.resident_memory_bytes),)
        ),
        "sms_runtime_database_connections": _t(
            ("process_instance", "state"),
            ((inst, "open", res.database_open), (inst, "checked_out", res.database_checked_out)),
        ),
        "sms_database_pool_connections": GaugeSpec(
            ("process_instance", "component", "state"), samples=pool_samples
        ),
    }
    for name, values in (
        ("sms_database_pool_budget", [c.budget for c in comps]),
        ("sms_database_pool_acquisitions_total", [c.acquisitions for c in comps]),
        ("sms_database_pool_wait_seconds_total", [c.wait_seconds for c in comps]),
        ("sms_database_pool_timeouts_total", [c.timeouts for c in comps]),
        ("sms_database_pool_leaked_connections_total", [c.leaked_on_shutdown for c in comps]),
    ):
        specs[name] = _t(cl, ((inst, c.component, v) for c, v in zip(comps, values, strict=True)))
    specs["sms_runtime_redis_connections"] = _t(
        ("process_instance", "state"),
        ((inst, "open", res.redis_open), (inst, "in_use", res.redis_in_use)),
    )
    return specs


def _facts_specs(snapshot: MetricsSnapshot) -> dict[str, GaugeEntry]:
    f = snapshot.facts
    adm = f.send_admission_state if f.send_admission_state in SEND_ADMISSION_STATES else "closed"
    db_fail_samples = tuple(
        ((p, r), float(max(0, c)))
        for p, r, c in f.send_db_failures
        if p in {"claim", "finalize"} and r in SEND_DB_REASONS
    )
    return {
        "sms_metrics_snapshot_age_seconds": max(0.0, snapshot.snapshot_age_seconds),
        "sms_queue_depth": _p("queue", snapshot.queue_depths),
        "sms_send_admission": GaugeSpec(
            ("state",),
            samples=tuple(((s,), 1.0 if s == adm else 0.0) for s in SEND_ADMISSION_STATES),
        ),
        "sms_outbox_oldest_age_seconds": max(0.0, f.outbox_oldest_age_seconds),
        "sms_send_submit_outcome": _e("result", SEND_SUBMIT_OUTCOMES, f.send_submit_outcomes),
        "sms_send_rate_per_second": _e("category", CATEGORIES, f.send_rates),
        "sms_vendor_error_chunks": _vendor_errors_spec(f.vendor_errors),
        "sms_uncertain_chunks": f.uncertain,
        "sms_uncertain_lifecycle_chunks": _e(
            "state", UNCERTAIN_LIFECYCLE_STATES, f.uncertain_lifecycle
        ),
        "sms_uncertain_effect": _uncertain_effects_spec(f.uncertain_effects),
        "sms_uncertain_effect_usage_subject_error": _e(
            "kind", UNCERTAIN_EFFECT_ERROR_KINDS, f.uncertain_effect_usage_subject_errors
        ),
        "sms_uncertain_effect_oldest_pending_seconds": max(
            0.0, f.uncertain_effect_oldest_pending_seconds
        ),
        "sms_uncertain_effect_child_recovered": max(0, f.uncertain_effect_child_recovered),
        "sms_callback_failures": _e("status", ("retrying", "dead"), f.callback_failures),
        "sms_frequency_filtered_messages": _e("category", CATEGORIES, f.frequency_filtered),
        "sms_poll_lag_seconds": _p("source", f.poll_lags),
        "sms_usage_projection_drift_dimensions": _e(
            "kind", ("quota", "frequency"), f.usage_projection_mismatches
        ),
        "sms_usage_projection_drift_absolute_delta": _e(
            "kind", ("quota", "frequency"), f.usage_projection_absolute_delta
        ),
        "sms_worker_stalled_leases": _e(
            "task_kind", ("callback", "export"), f.worker_stalled_leases
        ),
        "sms_worker_lease_events": _lease_events_spec(f.worker_lease_events),
        "sms_send_db_failures": GaugeSpec(("phase", "reason"), samples=db_fail_samples),
        "sms_raw_replay_eligibility": _e(
            "eligibility", RAW_REPLAY_ELIGIBILITIES, f.raw_replay_eligibility
        ),
        "sms_raw_system_replay_audit_pending": max(0, f.system_replay_audit_pending),
    }


def _auth_specs(a: AuthObservabilitySnapshot) -> dict[str, GaugeEntry]:
    return {
        "auth_transition_created_total": _p("action", a.transition_created),
        "auth_transition_audit_success_total": _p("action", a.transition_success),
        "auth_transition_audit_failure_total": _p("action", a.transition_failure),
        "auth_transition_pending": a.transition_pending,
        "auth_transition_oldest_pending_seconds": a.transition_oldest_pending_seconds,
        "auth_transition_claim_total": _t(("action", "owner"), a.transition_claim),
        "auth_transition_lease_expired_total": _p("action", a.transition_lease_expired),
        "auth_transition_retry_total": _t(("action", "error_class"), a.transition_retry),
        "auth_transition_dead_total": _p("action", a.transition_dead),
        "auth_transition_database_duration_seconds": _p(
            "action", a.transition_database_duration_seconds
        ),
        "auth_transition_orphan_total": _p("reason", a.transition_orphan),
        "auth_transition_integrity_repair_total": _t(
            ("direction", "outcome"), a.transition_integrity_repair
        ),
        "auth_transition_envelope_invalid_total": _p("field_class", a.transition_envelope_invalid),
        "auth_transition_pending_without_due": a.transition_pending_without_due,
        "auth_transition_due_without_payload": a.transition_due_without_payload,
        "auth_transition_integrity_scan_cycles_completed": a.integrity_scan_cycles_completed,
        "auth_transition_integrity_scan_in_progress": a.integrity_scan_in_progress,
        "auth_transition_integrity_scan_processed": a.integrity_scan_processed,
        "auth_transition_integrity_scan_age_seconds": a.integrity_scan_age_seconds,
        "auth_transition_integrity_stats_complete": a.integrity_stats_complete,
        "auth_transition_dead_letter_total": _p("reason", a.transition_dead_letter),
        "auth_admit_total": _p("outcome", a.admit),
        "auth_policy_cache_hit_total": a.policy_cache_hit,
        "auth_policy_cache_miss_total": a.policy_cache_miss,
        "auth_policy_load_failure_total": a.policy_load_failure,
        "auth_policy_snapshot_age_seconds": a.policy_snapshot_age_seconds,
        "auth_guard_db_queries_total": a.guard_db_queries,
        "auth_session_policy_revision": _p(
            "source", a.session_policy_revision, _SESSION_POLICY_SOURCES
        ),
        "auth_session_policy_publish_total": _p("outcome", a.session_policy_publish),
        "auth_session_policy_reconcile_total": _p("outcome", a.session_policy_reconcile),
        "auth_session_policy_conflict_total": _p("type", a.session_policy_conflict),
        "auth_session_policy_snapshot_age_seconds": a.session_policy_snapshot_age_seconds,
        "auth_session_policy_publish_lag_seconds": a.session_policy_publish_lag_seconds,
        "auth_token_issue_policy_revision": _p(
            "provider", a.token_issue_policy_revision, _TOKEN_ISSUE_PROVIDERS
        ),
        "auth_token_issue_policy_load_total": _p("outcome", a.token_issue_policy_load),
        "auth_token_issue_policy_mismatch_total": _p("type", a.token_issue_policy_mismatch),
        "auth_token_issue_denied_total": _p("reason", a.token_issue_denied),
        "auth_legacy_policy_fallback_total": a.legacy_policy_fallback,
        "web_session_mode_total": _t(("mode", "outcome"), a.web_session_mode),
        "web_access_only_login_total": _p(
            "provider", a.web_access_only_login, _ACCESS_ONLY_PROVIDERS
        ),
        "web_access_only_refresh_block_total": _p("source", a.web_access_only_refresh_block),
        "web_old_refresh_revoked_on_access_only_login_total": _p(
            "outcome", a.web_old_refresh_revoked
        ),
    }


def render_prometheus(snapshot: MetricsSnapshot) -> bytes:
    """使用请求级 registry 渲染固定低基数指标，杜绝跨请求残值。"""

    registry = CollectorRegistry()
    _register_gauges(registry, _facts_specs(snapshot))
    if snapshot.runtime is not None:
        _register_gauges(registry, _runtime_specs(snapshot.runtime))
    auth = auth_observability_snapshot()
    append_capacity_metrics(registry)
    _register_gauges(registry, _auth_specs(auth))
    return generate_latest(registry)
