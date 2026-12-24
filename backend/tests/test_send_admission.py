from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.services.send_admission import (
    AppCallbackFacts,
    CapacityEvaluation,
    SendAdmissionFacts,
    SendAdmissionGuard,
    SendAdmissionLimits,
    SendAdmissionRejected,
    SendAdmissionSnapshot,
    SendAdmissionUnavailable,
    authorize_from_snapshot,
    decide,
    evaluate_capacity,
    transition_admission_state,
)
from app.services.send_admission_repository import SqlSendAdmissionRepository
from tests.support.fake_db import FakeConnection, FakeEngine, FakeResult


def facts(**overrides: Any) -> SendAdmissionFacts:
    values: dict[str, Any] = {
        "outbox_active": 0,
        "outbox_shared_active": None,
        "outbox_oldest_age_s": 0,
        "outbox_dead": 0,
        "uncertain_overdue": 0,
        "callback_dead": 0,
        "realtime_paused": False,
        "bulk_paused": False,
        "vendor_failures": 0,
    }
    values.update(overrides)
    return SendAdmissionFacts(**values)


def test_capacity_bands_use_outbox_not_broker() -> None:
    assert evaluate_capacity(facts()) == CapacityEvaluation("open", "ok", False)
    assert evaluate_capacity(facts(outbox_active=200)) == CapacityEvaluation(
        "degraded", "outbox_backlog", False
    )
    assert evaluate_capacity(facts(outbox_active=2000)) == CapacityEvaluation(
        "closed", "outbox_backlog", False
    )
    assert evaluate_capacity(facts(outbox_oldest_age_s=300)) == CapacityEvaluation(
        "degraded", "outbox_oldest", False
    )
    assert evaluate_capacity(facts(outbox_oldest_age_s=600)) == CapacityEvaluation(
        "closed", "outbox_oldest", False
    )
    assert evaluate_capacity(facts(outbox_dead=10)) == CapacityEvaluation(
        "degraded", "outbox_dead", False
    )
    assert evaluate_capacity(facts(outbox_dead=50)) == CapacityEvaluation(
        "closed", "outbox_dead", False
    )
    assert evaluate_capacity(facts(uncertain_overdue=20)) == CapacityEvaluation(
        "degraded", "uncertain_overdue", False
    )
    assert evaluate_capacity(facts(callback_dead=20)) == CapacityEvaluation("open", "ok", False)
    assert evaluate_capacity(facts(callback_dead=200)) == CapacityEvaluation(
        "closed", "callback_backlog", False
    )
    assert evaluate_capacity(facts(vendor_failures=3)) == CapacityEvaluation(
        "degraded", "vendor_failures", False
    )
    assert evaluate_capacity(facts(realtime_paused=True)) == CapacityEvaluation(
        "degraded", "queue_paused", False
    )
    assert evaluate_capacity(facts(realtime_paused=True, bulk_paused=True)) == CapacityEvaluation(
        "closed", "queues_paused", False
    )
    assert evaluate_capacity(facts(dispatcher_heartbeat_stale=True)) == CapacityEvaluation(
        "closed", "dispatcher_heartbeat_stale", False
    )
    assert evaluate_capacity(facts(realtime_heartbeat_stale=True)) == CapacityEvaluation(
        "open", "ok", False
    )
    assert evaluate_capacity(facts(bulk_heartbeat_stale=True)) == CapacityEvaluation(
        "open", "ok", False
    )
    assert evaluate_capacity(
        facts(realtime_heartbeat_stale=True, bulk_heartbeat_stale=True)
    ) == CapacityEvaluation("closed", "send_lanes_heartbeat_stale", False)


def test_closed_recovery_creates_hold_and_returns_degraded() -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 9, 5, 16, 0, tzinfo=UTC)
    state, reason, hold = transition_admission_state(
        previous="closed",
        raw_state="open",
        raw_reason="ok",
        db_now=now,
        hold_until=None,
    )
    assert (state, reason) == ("degraded", "recovery_hold")
    assert hold == now + timedelta(seconds=60)

    kept, kept_reason, still = transition_admission_state(
        previous="degraded",
        raw_state="open",
        raw_reason="ok",
        db_now=now,
        hold_until=now + timedelta(seconds=30),
    )
    assert (kept, kept_reason, still) == (
        "degraded",
        "recovery_hold",
        now + timedelta(seconds=30),
    )

    opened, opened_reason, cleared = transition_admission_state(
        previous="degraded",
        raw_state="open",
        raw_reason="ok",
        db_now=now,
        hold_until=now - timedelta(seconds=1),
    )
    assert (opened, opened_reason, cleared) == ("open", "ok", None)

    closed, closed_reason, closed_hold = transition_admission_state(
        previous="degraded",
        raw_state="closed",
        raw_reason="outbox_backlog",
        db_now=now,
        hold_until=now + timedelta(seconds=30),
    )
    assert (closed, closed_reason, closed_hold) == ("closed", "outbox_backlog", None)

    leftover, leftover_reason, leftover_hold = transition_admission_state(
        previous="open",
        raw_state="open",
        raw_reason="ok",
        db_now=now,
        hold_until=now + timedelta(seconds=40),
    )
    assert (leftover, leftover_reason) == ("degraded", "recovery_hold")
    assert leftover_hold == now + timedelta(seconds=40)

    bootstrapped, boot_reason, boot_hold = transition_admission_state(
        previous=None,
        raw_state="open",
        raw_reason="ok",
        db_now=now,
        hold_until=None,
    )
    assert (bootstrapped, boot_reason) == ("degraded", "recovery_hold")
    assert boot_hold == now + timedelta(seconds=60)

    degraded_raw, degraded_reason, degraded_hold = transition_admission_state(
        previous="closed",
        raw_state="degraded",
        raw_reason="vendor_failures",
        db_now=now,
        hold_until=None,
    )
    assert (degraded_raw, degraded_reason) == ("degraded", "recovery_hold")
    assert degraded_hold == now + timedelta(seconds=60)

    marked, marked_reason, marked_hold = transition_admission_state(
        previous="closed",
        raw_state="open",
        raw_reason="ok",
        db_now=now,
        hold_until=None,
        previous_reason="bootstrap",
    )
    assert (marked, marked_reason) == ("degraded", "recovery_hold")
    assert marked_hold == now + timedelta(seconds=60)


def test_recovery_hysteresis_holds_closed_then_degraded() -> None:
    recovering = facts(outbox_active=1200)
    assert evaluate_capacity(recovering) == CapacityEvaluation("degraded", "outbox_backlog", False)
    assert evaluate_capacity(recovering, previous_state="closed") == CapacityEvaluation(
        "closed", "capacity_hysteresis", True
    )
    ramp = facts(outbox_active=120)
    assert evaluate_capacity(ramp, previous_state="closed") == CapacityEvaluation(
        "degraded", "capacity_hysteresis", True
    )
    assert evaluate_capacity(
        facts(outbox_active=50), previous_state="degraded"
    ) == CapacityEvaluation("open", "ok", False)


def test_degraded_allows_small_notice_but_rejects_market_and_bulk() -> None:
    backlog = facts(outbox_active=200)
    allowed = decide(backlog, category="notice", recipient_count=20)
    assert allowed.allowed is True
    assert allowed.state == "degraded"
    market = decide(backlog, category="market", recipient_count=1)
    assert market.allowed is False
    assert market.reason == "degraded_bulk"
    assert market.retry_after_s == 30
    large = decide(backlog, category="verify", recipient_count=21)
    assert large.allowed is False
    assert large.reason == "degraded_volume"


@pytest.mark.parametrize("category", ["verify", "notice"])
@pytest.mark.parametrize(
    ("recipient_count", "allowed", "reason"),
    [
        (1, True, "capacity_hysteresis"),
        (20, True, "capacity_hysteresis"),
        (21, False, "recovery_volume"),
        (500, False, "recovery_volume"),
        (10_000, False, "recovery_volume"),
    ],
)
def test_recovery_hold_recipient_boundaries(
    category: str,
    recipient_count: int,
    allowed: bool,
    reason: str,
) -> None:
    recovering = facts(outbox_active=120)
    decision = decide(
        recovering,
        category=category,
        recipient_count=recipient_count,
        previous_state="closed",
    )
    assert decision.allowed is allowed
    assert decision.reason == reason
    if not allowed:
        assert decision.retry_after_s == 30
        assert decision.state == "degraded"


def test_recovery_hold_rejects_market_and_long_sms_cost() -> None:
    recovering = facts(outbox_active=120)
    market = decide(
        recovering,
        category="market",
        recipient_count=1,
        previous_state="closed",
    )
    assert market.allowed is False
    assert market.reason == "degraded_bulk"
    long_sms = decide(
        recovering,
        category="notice",
        recipient_count=10,
        previous_state="closed",
        estimated_segments=80,
    )
    assert long_sms.allowed is False
    assert long_sms.reason == "recovery_segment_cost"
    short = decide(
        recovering,
        category="notice",
        recipient_count=10,
        previous_state="closed",
        estimated_segments=10,
        estimated_chunks=1,
    )
    assert short.allowed is True
    multi_chunk = decide(
        recovering,
        category="verify",
        recipient_count=20,
        previous_state="closed",
        estimated_segments=20,
        estimated_chunks=2,
    )
    assert multi_chunk.allowed is False
    assert multi_chunk.reason == "recovery_segment_cost"
    ordinary = decide(
        facts(outbox_active=200),
        category="notice",
        recipient_count=20,
        estimated_segments=80,
    )
    assert ordinary.allowed is True
    real_degraded = decide(facts(outbox_active=200), category="verify", recipient_count=500)
    assert real_degraded.allowed is False
    assert real_degraded.reason == "degraded_volume"


def test_recovery_limits_cannot_exceed_degraded_cap() -> None:
    with pytest.raises(ValueError, match="cannot exceed degraded_max_recipients"):
        SendAdmissionLimits(degraded_max_recipients=20, recovery_max_recipients=21)


def test_lane_pause_closes_only_that_category() -> None:
    realtime = facts(realtime_paused=True)
    notice = decide(realtime, category="notice", recipient_count=1)
    assert notice.allowed is False
    assert notice.reason == "realtime_paused"
    market = decide(realtime, category="market", recipient_count=1)
    assert market.allowed is False
    assert market.reason == "degraded_bulk"
    bulk_only = facts(bulk_paused=True)
    assert decide(bulk_only, category="verify", recipient_count=1).allowed is True
    assert decide(bulk_only, category="market", recipient_count=1).reason == "bulk_paused"
    both = decide(
        facts(realtime_paused=True, bulk_paused=True),
        category="verify",
        recipient_count=1,
    )
    assert both.allowed is False
    assert both.reason == "queues_paused"


def test_lane_heartbeat_closes_only_that_category() -> None:
    bulk_only = facts(bulk_heartbeat_stale=True)
    assert evaluate_capacity(bulk_only) == CapacityEvaluation("open", "ok", False)
    notice = decide(bulk_only, category="notice", recipient_count=1)
    assert notice.allowed is True
    assert notice.reason == "ok"
    market = decide(bulk_only, category="market", recipient_count=1)
    assert market.allowed is False
    assert market.reason == "bulk_heartbeat_stale"
    realtime_only = facts(realtime_heartbeat_stale=True)
    assert decide(realtime_only, category="verify", recipient_count=1).reason == (
        "realtime_heartbeat_stale"
    )
    assert decide(realtime_only, category="market", recipient_count=1).allowed is True
    dispatcher = facts(dispatcher_heartbeat_stale=True)
    assert decide(dispatcher, category="notice", recipient_count=1).reason == (
        "dispatcher_heartbeat_stale"
    )
    assert decide(dispatcher, category="market", recipient_count=1).reason == (
        "dispatcher_heartbeat_stale"
    )
    both_lanes = facts(realtime_heartbeat_stale=True, bulk_heartbeat_stale=True)
    assert decide(both_lanes, category="notice", recipient_count=1).reason == (
        "send_lanes_heartbeat_stale"
    )


def test_snapshot_lane_heartbeat_does_not_close_the_other_lane() -> None:
    snap = SendAdmissionSnapshot(1, 0.0, facts(bulk_heartbeat_stale=True), "open", "ok", "normal")
    notice = authorize_from_snapshot(snap, category="notice", recipient_count=1)
    assert notice.allowed is True
    market = authorize_from_snapshot(snap, category="market", recipient_count=1)
    assert market.allowed is False
    assert market.reason == "bulk_heartbeat_stale"
    hold = SendAdmissionSnapshot(
        1,
        0.0,
        facts(realtime_heartbeat_stale=True),
        "degraded",
        "recovery_hold",
        "recovery",
    )
    verify = authorize_from_snapshot(hold, category="verify", recipient_count=1)
    assert verify.allowed is False
    assert verify.reason == "realtime_heartbeat_stale"
    market_hold = authorize_from_snapshot(hold, category="market", recipient_count=1)
    assert market_hold.allowed is False
    assert market_hold.reason == "degraded_bulk"


class FakeFacts:
    def __init__(
        self,
        payload: SendAdmissionFacts | None = None,
        error: Exception | None = None,
    ) -> None:
        self.payload = payload
        self.error = error
        self.loads = 0
        self.transitions: list[dict[str, object]] = []

    async def load(self) -> SendAdmissionFacts:
        self.loads += 1
        if self.error is not None:
            raise self.error
        assert self.payload is not None
        return self.payload

    async def load_app_callbacks(self, app_id: int) -> AppCallbackFacts:
        return AppCallbackFacts(0, 0)

    async def record_transition(self, **values: object) -> None:
        self.transitions.append(values)


class SequenceClock:
    def __init__(self, values: list[float]) -> None:
        self.values = values

    def __call__(self) -> float:
        return self.values.pop(0)


def _control_row(
    *,
    now: datetime,
    state: str,
    reason: str,
    epoch: int = 1,
    hold_until: datetime | None = None,
    valid_until: datetime | None = None,
) -> dict[str, object]:
    return {
        "state": state,
        "reason_code": reason,
        "state_epoch": epoch,
        "hold_until": hold_until,
        "valid_until": now + timedelta(seconds=10) if valid_until is None else valid_until,
        "db_now": now,
    }


class ControlRepo(FakeFacts):
    """真实 Guard 读 / CAS / 保存路径；row=None 表示缺行。"""

    def __init__(
        self,
        payload: SendAdmissionFacts | None = None,
        *,
        row: dict[str, object] | None = None,
    ) -> None:
        super().__init__(payload)
        self.row = row
        self.saved: list[dict[str, object]] = []

    async def load_control_state(self) -> dict[str, object] | None:
        if self.row is None:
            return None
        return dict(self.row)

    async def save_control_state(self, **values: object) -> dict[str, object]:
        self.saved.append(values)
        epoch = 1
        if self.row is not None:
            raw_epoch = self.row.get("state_epoch", 1)
            if isinstance(raw_epoch, int) and not isinstance(raw_epoch, bool):
                epoch = raw_epoch
        return {
            "state": values["state"],
            "reason_code": values["reason"],
            "state_epoch": epoch,
            "hold_until": values["hold_until"],
            "outcome": "saved",
        }


@pytest.mark.asyncio
async def test_capacity_hysteresis_has_no_fictitious_deadline() -> None:
    now = datetime.now(UTC)
    repo = ControlRepo(
        facts(outbox_active=120),
        row=_control_row(
            now=now,
            state="degraded",
            reason="outbox_backlog",
        ),
    )
    snap = await SendAdmissionGuard(repo).snapshot()
    assert snap.reason == "capacity_hysteresis"
    assert repo.saved[0]["hold_until"] is None


@pytest.mark.asyncio
async def test_active_hold_cost_survives_capacity_reason_change() -> None:
    now = datetime.now(UTC)
    repo = ControlRepo(
        facts(outbox_active=220),
        row=_control_row(
            now=now,
            state="degraded",
            reason="recovery_hold",
            hold_until=now + timedelta(seconds=45),
        ),
    )
    guard = SendAdmissionGuard(repo)
    with pytest.raises(SendAdmissionRejected) as error:
        await guard.authorize(
            app_id=1,
            category="notice",
            channel="api",
            recipient_count=1,
            estimated_segments=21,
            estimated_chunks=1,
        )
    assert error.value.reason == "recovery_segment_cost"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["capacity_hysteresis", "recovery_hold"])
@pytest.mark.parametrize("count", [50, 120])
async def test_stale_hysteresis_or_legacy_row_does_not_restart_timed_hold(reason, count) -> None:
    now = datetime.now(UTC)
    repo = ControlRepo(
        facts(outbox_active=count),
        row=_control_row(
            now=now,
            state="degraded",
            reason=reason,
            valid_until=now - timedelta(seconds=1),
        ),
    )
    snap = await SendAdmissionGuard(repo).snapshot()
    assert snap.hold_until is None
    assert snap.budget_mode == ("normal" if count == 50 else "recovery")
    assert snap.reason == ("ok" if count == 50 else "capacity_hysteresis")


@pytest.mark.asyncio
@pytest.mark.parametrize("winner_hold", [True, False])
async def test_cas_winner_budget_is_rebuilt_and_cannot_weaken_hysteresis(winner_hold) -> None:
    from app.services.send_admission_repository import AdmissionControlConflict

    now = datetime.now(UTC)
    winner = _control_row(
        now=now,
        state="degraded",
        reason="outbox_backlog",
        epoch=2,
        hold_until=now + timedelta(seconds=30) if winner_hold else None,
    )

    class Loser(ControlRepo):
        async def save_control_state(self, **values):
            raise AdmissionControlConflict(winner)

    repo = Loser(
        facts(outbox_active=120),
        row=_control_row(
            now=now,
            state="degraded",
            reason="capacity_hysteresis",
        ),
    )
    guard = SendAdmissionGuard(repo)
    if winner_hold:
        snap = await guard.snapshot()
        assert snap.reason == "outbox_backlog" and snap.budget_mode == "recovery"
        assert snap.hold_until == winner["hold_until"]
        with pytest.raises(SendAdmissionRejected) as error:
            await guard.authorize(
                app_id=1, category="notice", channel="api", recipient_count=1, estimated_segments=21
            )
        assert error.value.reason == "recovery_segment_cost"
    else:
        with pytest.raises(SendAdmissionUnavailable):
            await guard.snapshot()


def test_invalid_snapshot_budget_mode_fails_closed() -> None:
    from dataclasses import replace

    snap = SendAdmissionSnapshot(1, 0.0, facts(), "degraded", "capacity_hysteresis", "recovery")
    for mode in ("normal", "unknown"):
        with pytest.raises(SendAdmissionUnavailable):
            authorize_from_snapshot(
                replace(snap, budget_mode=mode),
                category="notice",
                recipient_count=1,
            )


@pytest.mark.asyncio
async def test_guard_reuses_fresh_snapshot_and_versions_on_refresh() -> None:
    repo = FakeFacts(facts(outbox_active=10))
    clock = SequenceClock([0.0, 0.0, 1.0, 6.0, 6.0])
    guard = SendAdmissionGuard(repo, clock=clock)
    first = await guard.snapshot()
    second = await guard.snapshot()
    assert first.version == second.version == 1
    assert repo.loads == 1
    repo.payload = facts(outbox_active=2000)
    third = await guard.snapshot()
    assert third.version == 2
    assert third.state == "closed"
    assert repo.loads == 2
    assert repo.transitions[-1]["state"] == "closed"


@pytest.mark.asyncio
async def test_expired_snapshot_does_not_fail_open() -> None:
    repo = FakeFacts(facts())
    clock = SequenceClock([0.0, 0.0, 6.0, 6.0])
    guard = SendAdmissionGuard(repo, clock=clock)
    await guard.authorize(app_id=1, category="notice", channel="api", recipient_count=1)
    repo.error = RuntimeError("control plane down")
    with pytest.raises(SendAdmissionUnavailable) as error:
        await guard.authorize(app_id=1, category="notice", channel="api", recipient_count=1)
    assert error.value.reason == "snapshot_unavailable"
    assert error.value.retry_after_s == 5


@pytest.mark.asyncio
async def test_transition_alert_failure_does_not_block_authorize() -> None:
    class AlertBoom(FakeFacts):
        async def record_transition(self, **values: object) -> None:
            raise RuntimeError("alert_log unavailable")

    guard = SendAdmissionGuard(AlertBoom(facts(outbox_active=2000)))
    with pytest.raises(SendAdmissionRejected) as error:
        await guard.authorize(app_id=1, category="verify", channel="api", recipient_count=1)
    assert error.value.reason == "outbox_backlog"
    assert error.value.retry_after_s == 60


def _row_connection(row: dict[str, object]) -> FakeConnection:
    return FakeConnection(handler=lambda _sql, _params: FakeResult(row))


class FakeRedis:
    def __init__(self, values: list[object]) -> None:
        self.values = values
        self.keys: list[tuple[str, ...]] = []

    async def mget(self, *keys: str) -> list[object]:
        self.keys.append(keys)
        return list(self.values)


@pytest.mark.asyncio
async def test_repository_loads_same_keys_as_current_alerts() -> None:
    connection = _row_connection(
        {
            "outbox_active": 12,
            "outbox_shared_active": 12,
            "outbox_oldest_age_s": 45.2,
            "outbox_dead": 1,
            "uncertain_overdue": 2,
            "callback_dead": 3,
            "realtime_heartbeat_stale": 0,
            "bulk_heartbeat_stale": 0,
            "dispatcher_heartbeat_stale": 0,
        }
    )
    redis = FakeRedis(["999", None, "4"])
    repository = SqlSendAdmissionRepository(
        settings=type(
            "S", (), {"database_url": "postgresql+asyncpg://x", "redis_control_url": "redis://x"}
        )(),
        redis=redis,
    )
    repository._engine = lambda: FakeEngine(connection)  # type: ignore[method-assign]

    loaded = await repository.load()

    assert loaded == facts(
        outbox_active=12,
        outbox_shared_active=12,
        outbox_oldest_age_s=45,
        outbox_dead=1,
        uncertain_overdue=2,
        callback_dead=3,
        realtime_paused=True,
        vendor_failures=4,
    )
    sql = connection.calls[0][0].casefold()
    assert "outbox_event" in sql and "created_at" in sql
    assert "pending" in sql and "dead" in sql
    assert "interval '24 hours'" in sql
    assert "callback_task" in sql
    assert "last_error is distinct from 'callbackconfigrevoked'" in sql
    assert "send_runtime_heartbeat" in sql
    assert "send-realtime" in sql
    assert "send-bulk" in sql
    assert "outbox-dispatcher" in sql
    assert "required(component)" not in sql
    for forbidden in ("phone_enc", "phone_hmac", "phone_mask", "secret", "broker"):
        assert forbidden not in sql
    assert redis.keys == [
        ("queue:paused:realtime", "queue:paused:bulk", "alert:vendor:consecutive_failures")
    ]


@pytest.mark.asyncio
async def test_repository_only_fail_closes_stale_heartbeats_in_production() -> None:
    row = {
        "outbox_active": 0,
        "outbox_shared_active": 0,
        "outbox_oldest_age_s": 0,
        "outbox_dead": 0,
        "uncertain_overdue": 0,
        "callback_dead": 0,
        "realtime_heartbeat_stale": 0,
        "bulk_heartbeat_stale": 1,
        "dispatcher_heartbeat_stale": 0,
    }

    async def load_with(*, production: bool) -> SendAdmissionFacts:
        connection = _row_connection(row)
        repository = SqlSendAdmissionRepository(
            settings=type(
                "S",
                (),
                {
                    "database_url": "postgresql+asyncpg://x",
                    "redis_control_url": "redis://x",
                    "is_production": production,
                },
            )(),
            redis=FakeRedis([None, None, "0"]),
        )
        repository._engine = lambda: FakeEngine(connection)  # type: ignore[method-assign]
        return await repository.load()

    development = await load_with(production=False)
    assert development.bulk_heartbeat_stale is False
    assert development.realtime_heartbeat_stale is False
    production = await load_with(production=True)
    assert production.bulk_heartbeat_stale is True
    assert production.realtime_heartbeat_stale is False
    assert production.dispatcher_heartbeat_stale is False


@pytest.mark.asyncio
async def test_repository_fail_closes_on_invalid_vendor_counter() -> None:
    connection = _row_connection(
        {
            "outbox_active": 0,
            "outbox_shared_active": 0,
            "outbox_oldest_age_s": 0,
            "outbox_dead": 0,
            "uncertain_overdue": 0,
            "callback_dead": 0,
            "realtime_heartbeat_stale": 0,
            "bulk_heartbeat_stale": 0,
            "dispatcher_heartbeat_stale": 0,
        }
    )
    repository = SqlSendAdmissionRepository(
        settings=type(
            "S", (), {"database_url": "postgresql+asyncpg://x", "redis_control_url": "redis://x"}
        )(),
        redis=FakeRedis([None, None, "bad"]),
    )
    repository._engine = lambda: FakeEngine(connection)  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="vendor failure counter is invalid"):
        await repository.load()


@pytest.mark.asyncio
async def test_repository_records_transition_without_pii() -> None:
    connection = _row_connection({})
    repository = SqlSendAdmissionRepository(
        settings=type(
            "S", (), {"database_url": "postgresql+asyncpg://x", "redis_control_url": "redis://x"}
        )(),
        redis=FakeRedis([]),
    )
    repository._engine = lambda: FakeEngine(connection)  # type: ignore[method-assign]
    await repository.record_transition(
        previous="open",
        state="closed",
        reason="outbox_backlog",
        version=3,
        facts=facts(outbox_active=2000),
    )
    sql, params = connection.calls[0]
    assert "alert_log" in sql.casefold()
    assert params["dedup_key"] == "send_admission:closed:outbox_backlog"
    assert params["level"] == "crit"
    assert "phone" not in params["detail"]
    assert "138" not in params["detail"]
    assert "outbox_active" in params["detail"]


@pytest.mark.asyncio
async def test_first_closed_recovery_saves_degraded_hold_not_open() -> None:
    from datetime import UTC, datetime, timedelta

    class PersistingFacts(FakeFacts):
        def __init__(self) -> None:
            super().__init__(facts())
            self.saved: list[dict[str, object]] = []

        async def load_control_state(self) -> dict[str, object]:
            now = datetime.now(UTC)
            return {
                "state": "closed",
                "reason_code": "outbox_backlog",
                "state_epoch": 1,
                "hold_until": None,
                "valid_until": now + timedelta(seconds=10),
                "db_now": now,
            }

        async def save_control_state(self, **values: object) -> None:
            self.saved.append(values)

    repo = PersistingFacts()
    guard = SendAdmissionGuard(repo)
    snap = await guard.snapshot()
    assert snap.state == "degraded"
    assert snap.reason == "recovery_hold"
    assert repo.saved[0]["state"] == "degraded"
    assert repo.saved[0]["reason"] == "recovery_hold"
    assert repo.saved[0]["hold_until"] is not None


@pytest.mark.asyncio
async def test_open_plus_future_hold_is_reread_as_recovery_hold() -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)

    class LeftoverOpenHold(FakeFacts):
        def __init__(self) -> None:
            super().__init__(facts())
            self.saved: list[dict[str, object]] = []

        async def load_control_state(self) -> dict[str, object]:
            return {
                "state": "open",
                "reason_code": "ok",
                "state_epoch": 2,
                "hold_until": now + timedelta(seconds=45),
                "valid_until": now + timedelta(seconds=10),
                "db_now": now,
            }

        async def save_control_state(self, **values: object) -> None:
            self.saved.append(values)

    repo = LeftoverOpenHold()
    snap = await SendAdmissionGuard(repo).snapshot()
    assert snap.state == "degraded"
    assert snap.reason == "recovery_hold"
    assert repo.saved[0]["state"] == "degraded"
    assert repo.saved[0]["reason"] == "recovery_hold"


@pytest.mark.asyncio
async def test_bootstrap_and_expired_state_enter_recovery_hold() -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)

    class MissingRow(FakeFacts):
        def __init__(self) -> None:
            super().__init__(facts())
            self.saved: list[dict[str, object]] = []

        async def load_control_state(self) -> None:
            return None

        async def save_control_state(self, **values: object) -> None:
            self.saved.append(values)

    missing = MissingRow()
    snap = await SendAdmissionGuard(missing).snapshot()
    assert snap.state == "degraded"
    assert snap.reason == "recovery_hold"
    assert missing.saved[0]["hold_until"] is not None

    class ExpiredRow(FakeFacts):
        def __init__(self) -> None:
            super().__init__(facts())
            self.saved: list[dict[str, object]] = []

        async def load_control_state(self) -> dict[str, object]:
            return {
                "state": "open",
                "reason_code": "ok",
                "state_epoch": 5,
                "hold_until": None,
                "valid_until": now - timedelta(seconds=1),
                "db_now": now,
            }

        async def save_control_state(self, **values: object) -> None:
            self.saved.append(values)

    expired = ExpiredRow()
    expired_snap = await SendAdmissionGuard(expired).snapshot()
    assert expired_snap.state == "degraded"
    assert expired_snap.reason == "recovery_hold"


@pytest.mark.asyncio
async def test_expired_recovery_hold_row_opens_instead_of_restarting_hold() -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)

    class ExpiredHold(FakeFacts):
        def __init__(self) -> None:
            super().__init__(facts())
            self.saved: list[dict[str, object]] = []

        async def load_control_state(self) -> dict[str, object]:
            return {
                "state": "degraded",
                "reason_code": "recovery_hold",
                "state_epoch": 6,
                "hold_until": now - timedelta(seconds=1),
                "valid_until": now - timedelta(seconds=1),
                "db_now": now,
            }

        async def save_control_state(self, **values: object) -> None:
            self.saved.append(values)

    repo = ExpiredHold()
    snap = await SendAdmissionGuard(repo).snapshot()
    assert snap.state == "open"
    assert snap.reason == "ok"
    assert repo.saved[0]["state"] == "open"
    assert repo.saved[0]["hold_until"] is None


@pytest.mark.asyncio
async def test_expired_snapshot_keeps_active_recovery_hold() -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    hold = now + timedelta(seconds=40)

    class ActiveHold(FakeFacts):
        def __init__(self) -> None:
            super().__init__(facts())
            self.saved: list[dict[str, object]] = []

        async def load_control_state(self) -> dict[str, object]:
            return {
                "state": "degraded",
                "reason_code": "recovery_hold",
                "state_epoch": 4,
                "hold_until": hold,
                "valid_until": now - timedelta(seconds=1),
                "db_now": now,
            }

        async def save_control_state(self, **values: object) -> None:
            self.saved.append(values)

    repo = ActiveHold()
    snap = await SendAdmissionGuard(repo).snapshot()
    assert snap.state == "degraded"
    assert snap.reason == "recovery_hold"
    assert repo.saved[0]["hold_until"] == hold


@pytest.mark.asyncio
async def test_bootstrap_closed_to_healthy_enters_hold_immediately() -> None:
    now = datetime(2026, 9, 6, 4, 0, tzinfo=UTC)
    repo = ControlRepo(
        facts(),
        row=_control_row(now=now, state="closed", reason="bootstrap"),
    )
    snap = await SendAdmissionGuard(repo).snapshot()
    assert snap.state == "degraded"
    assert snap.reason == "recovery_hold"
    assert repo.saved[0]["state"] == "degraded"
    assert repo.saved[0]["reason"] == "recovery_hold"
    assert repo.saved[0]["hold_until"] == now + timedelta(seconds=60)


@pytest.mark.asyncio
async def test_bootstrap_with_existing_business_never_bypasses_hold() -> None:
    now = datetime(2026, 9, 6, 4, 0, tzinfo=UTC)
    repo = ControlRepo(
        facts(outbox_active=50),
        row=_control_row(now=now, state="closed", reason="bootstrap"),
    )
    snap = await SendAdmissionGuard(repo).snapshot()
    assert snap.state == "degraded"
    assert snap.reason == "recovery_hold"
    assert repo.saved[0]["state"] == "degraded"
    assert repo.saved[0]["reason"] == "recovery_hold"
    assert repo.saved[0]["hold_until"] == now + timedelta(seconds=60)
    with pytest.raises(SendAdmissionRejected) as rejected:
        await SendAdmissionGuard(repo).authorize(
            app_id=1,
            category="market",
            channel="api",
            recipient_count=1,
        )
    assert rejected.value.state == "degraded"
    assert rejected.value.reason == "degraded_bulk"


@pytest.mark.asyncio
async def test_missing_or_expired_bootstrap_state_is_conservative() -> None:
    now = datetime(2026, 9, 6, 4, 0, tzinfo=UTC)
    missing = ControlRepo(facts(), row=None)
    missing_snap = await SendAdmissionGuard(missing).snapshot()
    assert missing_snap.state == "degraded"
    assert missing_snap.reason == "recovery_hold"
    assert missing.saved[0]["state"] == "degraded"
    assert missing.saved[0]["reason"] == "recovery_hold"
    assert missing.saved[0]["hold_until"] is not None

    stale = ControlRepo(
        facts(),
        row=_control_row(
            now=now,
            state="closed",
            reason="bootstrap",
            valid_until=now - timedelta(seconds=1),
        ),
    )
    stale_snap = await SendAdmissionGuard(stale).snapshot()
    assert stale_snap.state == "degraded"
    assert stale_snap.reason == "recovery_hold"
    assert stale.saved[0]["state"] == "degraded"
    assert stale.saved[0]["hold_until"] is not None

    expired_open = ControlRepo(
        facts(),
        row=_control_row(
            now=now,
            state="open",
            reason="bootstrap",
            valid_until=now - timedelta(seconds=5),
        ),
    )
    expired_snap = await SendAdmissionGuard(expired_open).snapshot()
    assert expired_snap.state == "degraded"
    assert expired_snap.reason == "recovery_hold"
    assert expired_open.saved[0]["state"] != "open"


@pytest.mark.asyncio
async def test_bootstrap_hold_persists_until_database_deadline() -> None:
    now = datetime(2026, 9, 6, 4, 0, tzinfo=UTC)
    hold = now + timedelta(seconds=60)

    class HoldRepo(ControlRepo):
        async def load_control_state(self) -> dict[str, object]:
            if not self.saved:
                return _control_row(now=now, state="closed", reason="bootstrap")
            later = now + timedelta(seconds=15)
            return {
                "state": "degraded",
                "reason_code": "recovery_hold",
                "state_epoch": 2,
                "hold_until": hold,
                "valid_until": later - timedelta(seconds=1),
                "db_now": later,
            }

    repo = HoldRepo(facts())
    clock = SequenceClock([0.0, 0.0, 6.0, 6.0])
    guard = SendAdmissionGuard(repo, clock=clock)
    first = await guard.snapshot()
    assert first.state == "degraded"
    assert first.reason == "recovery_hold"
    assert repo.saved[0]["hold_until"] == hold
    second = await guard.snapshot()
    assert second.state == "degraded"
    assert second.reason == "recovery_hold"
    assert repo.saved[-1]["hold_until"] == hold


@pytest.mark.asyncio
async def test_bootstrap_hold_expires_without_restarting_forever() -> None:
    now = datetime(2026, 9, 6, 4, 0, tzinfo=UTC)

    class ExpiredHoldRepo(ControlRepo):
        async def load_control_state(self) -> dict[str, object]:
            return {
                "state": "degraded",
                "reason_code": "recovery_hold",
                "state_epoch": 3,
                "hold_until": now - timedelta(seconds=1),
                "valid_until": now - timedelta(seconds=1),
                "db_now": now,
            }

    repo = ExpiredHoldRepo(facts())
    clock = SequenceClock([0.0, 0.0, 6.0, 6.0])
    guard = SendAdmissionGuard(repo, clock=clock)
    first = await guard.snapshot()
    assert first.state == "open"
    assert first.reason == "ok"
    assert repo.saved[0]["state"] == "open"
    assert repo.saved[0]["hold_until"] is None
    second = await guard.snapshot()
    assert second.state == "open"
    assert second.reason == "ok"
    assert repo.saved[-1]["state"] == "open"
    assert repo.saved[-1]["hold_until"] is None


@pytest.mark.asyncio
async def test_raw_closed_overrides_any_bootstrap_marker() -> None:
    now = datetime(2026, 9, 6, 4, 0, tzinfo=UTC)
    repo = ControlRepo(
        facts(outbox_active=2000),
        row=_control_row(now=now, state="closed", reason="bootstrap"),
    )
    guard = SendAdmissionGuard(repo)
    snap = await guard.snapshot()
    assert snap.state == "closed"
    assert snap.reason == "outbox_backlog"
    assert repo.saved[0]["state"] == "closed"
    assert repo.saved[0]["hold_until"] is None
    with pytest.raises(SendAdmissionRejected) as rejected:
        await guard.authorize(app_id=1, category="verify", channel="api", recipient_count=1)
    assert rejected.value.state == "closed"
    assert rejected.value.reason == "outbox_backlog"


@pytest.mark.asyncio
async def test_bootstrap_snapshot_cas_adopts_stricter_winner() -> None:
    from app.services.send_admission_repository import AdmissionControlConflict

    now = datetime(2026, 9, 6, 4, 0, tzinfo=UTC)
    closed_winner = {
        "state": "closed",
        "reason_code": "dispatcher_heartbeat_stale",
        "state_epoch": 8,
        "hold_until": None,
        "valid_until": now + timedelta(seconds=10),
        "db_now": now,
        "outcome": "adopted",
    }

    class RacingBootstrap(ControlRepo):
        async def save_control_state(self, **values: object) -> dict[str, object]:
            self.saved.append(values)
            assert values["state"] == "degraded"
            assert values["reason"] == "recovery_hold"
            raise AdmissionControlConflict(closed_winner)

    repo = RacingBootstrap(
        facts(),
        row=_control_row(now=now, state="closed", reason="bootstrap"),
    )
    snap = await SendAdmissionGuard(repo).snapshot()
    assert snap.state == "closed"
    assert snap.reason == "dispatcher_heartbeat_stale"
    assert repo.saved[0]["state"] == "degraded"
    assert repo.saved[0]["reason"] == "recovery_hold"


@pytest.mark.asyncio
async def test_open_state_has_no_active_hold() -> None:
    now = datetime(2026, 9, 6, 4, 0, tzinfo=UTC)
    opened, opened_reason, opened_hold = transition_admission_state(
        previous="degraded",
        raw_state="open",
        raw_reason="ok",
        db_now=now,
        hold_until=now - timedelta(seconds=1),
        previous_reason="bootstrap",
    )
    assert (opened, opened_reason, opened_hold) == ("open", "ok", None)

    repo = ControlRepo(
        facts(),
        row={
            "state": "degraded",
            "reason_code": "recovery_hold",
            "state_epoch": 6,
            "hold_until": now - timedelta(seconds=1),
            "valid_until": now - timedelta(seconds=1),
            "db_now": now,
        },
    )
    snap = await SendAdmissionGuard(repo).snapshot()
    assert snap.state == "open"
    assert snap.reason == "ok"
    assert repo.saved[0]["state"] == "open"
    assert repo.saved[0]["hold_until"] is None

    repository = SqlSendAdmissionRepository(
        settings=type(
            "S",
            (),
            {"database_url": "postgresql+asyncpg://x", "redis_control_url": "redis://x"},
        )(),
        redis=FakeRedis([]),
    )
    with pytest.raises(ValueError, match="open admission state cannot carry"):
        await repository.save_control_state(
            state="open",
            reason="ok",
            hold_until=now + timedelta(seconds=60),
            epoch=1,
        )


@pytest.mark.asyncio
async def test_repository_rejects_open_with_hold() -> None:
    from datetime import UTC, datetime, timedelta

    repository = SqlSendAdmissionRepository(
        settings=type(
            "S",
            (),
            {"database_url": "postgresql+asyncpg://x", "redis_control_url": "redis://x"},
        )(),
        redis=FakeRedis([]),
    )
    with pytest.raises(ValueError, match="open admission state cannot carry"):
        await repository.save_control_state(
            state="open",
            reason="ok",
            hold_until=datetime.now(UTC) + timedelta(seconds=60),
            epoch=1,
        )
    with pytest.raises(ValueError, match="recovery_hold must be a degraded"):
        await repository.save_control_state(
            state="closed",
            reason="recovery_hold",
            hold_until=None,
            epoch=1,
        )


@pytest.mark.asyncio
async def test_guard_uses_persisted_state_and_fails_closed_on_persist_error() -> None:
    from datetime import UTC, datetime, timedelta

    class PersistingFacts(FakeFacts):
        def __init__(self) -> None:
            super().__init__(facts())
            self.saved: list[dict[str, object]] = []
            self.fail = False

        async def load_control_state(self) -> dict[str, object]:
            return {
                "state": "closed",
                "reason_code": "outbox_backlog",
                "state_epoch": 4,
                "hold_until": datetime.now(UTC) + timedelta(seconds=30),
                "valid_until": datetime.now(UTC) + timedelta(seconds=10),
            }

        async def save_control_state(self, **values: object) -> None:
            if self.fail:
                raise RuntimeError("persist failed")
            self.saved.append(values)

    repo = PersistingFacts()
    guard = SendAdmissionGuard(repo)
    snap = await guard.snapshot()
    assert snap.state in {"closed", "degraded"}
    assert repo.saved
    repo.fail = True
    guard._snapshot = None
    with pytest.raises(SendAdmissionUnavailable):
        await guard.snapshot()


def test_send_worker_heartbeat_components_follow_queue_flags() -> None:
    from app.services.runtime_heartbeat import send_worker_heartbeat_components

    empty = {"ENVIRONMENT": "test"}
    assert send_worker_heartbeat_components(
        ("celery", "-A", "app.tasks", "worker", "-Q", "realtime"),
        environ=empty,
    ) == ("send-realtime",)
    assert send_worker_heartbeat_components(
        ("celery", "-A", "app.tasks", "worker", "-Q", "bulk"),
        environ=empty,
    ) == ("send-bulk",)
    assert (
        send_worker_heartbeat_components(
            ("celery", "-A", "app.tasks", "worker", "-Q", "callback"),
            environ=empty,
        )
        == ()
    )
    assert (
        send_worker_heartbeat_components(
            ("celery", "-A", "app.tasks", "worker", "-Q", "realtime-report"),
            environ=empty,
        )
        == ()
    )
    assert send_worker_heartbeat_components(
        ("celery", "-A", "app.tasks", "worker", "--queues=realtime,callback"),
        environ=empty,
    ) == ("send-realtime",)
    assert (
        send_worker_heartbeat_components(
            ("celery", "-A", "app.tasks", "worker", "--queues", "bulk-report"),
            environ=empty,
        )
        == ()
    )
    assert send_worker_heartbeat_components(("pytest",), environ=empty) == (
        "send-realtime",
        "send-bulk",
    )
    assert (
        send_worker_heartbeat_components(
            ("pytest",),
            environ={"ENVIRONMENT": "production"},
        )
        == ()
    )
    assert (
        send_worker_heartbeat_components(
            ("celery", "-A", "app.tasks", "worker", "-Q", "realtime-report"),
            environ={"SMS_RUNTIME_HEARTBEAT_COMPONENTS": "none"},
        )
        == ()
    )
    assert send_worker_heartbeat_components(
        ("celery", "-A", "app.tasks", "worker", "-Q", "realtime-report"),
        environ={"SMS_RUNTIME_HEARTBEAT_COMPONENTS": "send-realtime"},
    ) == ("send-realtime",)


@pytest.mark.asyncio
async def test_authorize_keeps_recovery_hold_from_snapshot() -> None:
    healthy = facts()
    snap = SendAdmissionSnapshot(1, 0.0, healthy, "degraded", "recovery_hold", "recovery")
    notice = authorize_from_snapshot(snap, category="notice", recipient_count=20)
    assert notice.allowed is True
    assert notice.state == "degraded"
    assert notice.reason == "recovery_hold"
    oversized = authorize_from_snapshot(snap, category="notice", recipient_count=21)
    assert oversized.allowed is False
    assert oversized.reason == "recovery_volume"
    huge = authorize_from_snapshot(snap, category="notice", recipient_count=500)
    assert huge.allowed is False
    assert huge.reason == "recovery_volume"
    market = authorize_from_snapshot(snap, category="market", recipient_count=1)
    assert market.allowed is False
    assert market.reason == "degraded_bulk"

    class RecoveryFacts:
        async def load(self) -> SendAdmissionFacts:
            return healthy

        async def load_control_state(self) -> dict[str, object]:
            from datetime import UTC, datetime, timedelta

            return {
                "state": "closed",
                "reason_code": "outbox_backlog",
                "state_epoch": 3,
                "hold_until": datetime.now(UTC) + timedelta(seconds=60),
                "valid_until": datetime.now(UTC) + timedelta(seconds=30),
            }

        async def save_control_state(self, **values: object) -> None:
            self.saved = values

    guard = SendAdmissionGuard(RecoveryFacts())
    with pytest.raises(SendAdmissionRejected) as rejected:
        await guard.authorize(app_id=1, category="market", channel="api", recipient_count=1)
    assert rejected.value.state == "degraded"
    assert rejected.value.reason == "degraded_bulk"


@pytest.mark.asyncio
async def test_cas_loser_adopts_fresh_equivalent_winner() -> None:
    from datetime import UTC, datetime, timedelta

    from app.services.send_admission_repository import AdmissionControlConflict

    now = datetime.now(UTC)
    winner = {
        "state": "open",
        "reason_code": "ok",
        "state_epoch": 8,
        "hold_until": None,
        "valid_until": now + timedelta(seconds=10),
        "db_now": now,
        "outcome": "adopted",
    }

    class RacingFacts(FakeFacts):
        def __init__(self) -> None:
            super().__init__(facts())
            self.saves = 0

        async def load_control_state(self) -> dict[str, object]:
            return {
                "state": "open",
                "reason_code": "ok",
                "state_epoch": 7,
                "hold_until": None,
                "valid_until": now + timedelta(seconds=10),
                "db_now": now,
            }

        async def save_control_state(self, **values: object) -> dict[str, object]:
            self.saves += 1
            raise AdmissionControlConflict(winner)

    guard = SendAdmissionGuard(RacingFacts())
    snap = await guard.snapshot()
    assert snap.state == "open"
    assert snap.reason == "ok"


@pytest.mark.asyncio
async def test_cas_loser_retries_when_local_candidate_is_stricter() -> None:
    from datetime import UTC, datetime, timedelta

    from app.services.send_admission_repository import AdmissionControlConflict

    now = datetime.now(UTC)
    open_winner = {
        "state": "open",
        "reason_code": "ok",
        "state_epoch": 8,
        "hold_until": None,
        "valid_until": now + timedelta(seconds=10),
        "db_now": now,
        "outcome": "adopted",
    }

    class ClosedThenAdopt(FakeFacts):
        def __init__(self) -> None:
            super().__init__(facts(dispatcher_heartbeat_stale=True))
            self.saves = 0

        async def load_control_state(self) -> dict[str, object]:
            if self.saves == 0:
                return {
                    "state": "open",
                    "reason_code": "ok",
                    "state_epoch": 7,
                    "hold_until": None,
                    "valid_until": now + timedelta(seconds=10),
                    "db_now": now,
                }
            return {
                "state": "closed",
                "reason_code": "dispatcher_heartbeat_stale",
                "state_epoch": 9,
                "hold_until": None,
                "valid_until": now + timedelta(seconds=10),
                "db_now": now,
            }

        async def save_control_state(self, **values: object) -> dict[str, object]:
            self.saves += 1
            if self.saves == 1:
                raise AdmissionControlConflict(open_winner)
            return {
                "state": values["state"],
                "reason_code": values["reason"],
                "state_epoch": 9,
                "outcome": "saved",
            }

    repo = ClosedThenAdopt()
    guard = SendAdmissionGuard(repo)
    snap = await guard.snapshot()
    assert snap.state == "closed"
    assert snap.reason == "dispatcher_heartbeat_stale"
    assert repo.saves == 2


class RecoveryBudgetFacts(FakeFacts):
    def __init__(
        self,
        *,
        epoch: int = 3,
        allow: bool = True,
        error: Exception | None = None,
    ) -> None:
        super().__init__(facts())
        self.epoch = epoch
        self.allow = allow
        self.budget_error = error
        self.consumed: list[dict[str, object]] = []

    async def load_control_state(self) -> dict[str, object]:
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)
        return {
            "state": "degraded",
            "reason_code": "recovery_hold",
            "state_epoch": self.epoch,
            "hold_until": now + timedelta(seconds=60),
            "valid_until": now + timedelta(seconds=10),
            "db_now": now,
        }

    async def save_control_state(self, **values: object) -> dict[str, object]:
        return {
            "state": values["state"],
            "reason_code": values["reason"],
            "state_epoch": self.epoch,
            "outcome": "saved",
        }

    async def consume_recovery_budget(self, **values: object) -> bool:
        self.consumed.append(values)
        if self.budget_error is not None:
            raise self.budget_error
        return self.allow


@pytest.mark.asyncio
async def test_recovery_budget_is_shared_and_bound_to_epoch() -> None:
    shared: dict[str, int] = {}

    class SharedBudget(RecoveryBudgetFacts):
        async def consume_recovery_budget(self, **values: object) -> bool:
            self.consumed.append(values)
            epoch = int(values["epoch"])
            assert epoch == self.epoch
            recipients = int(values["recipients"])
            used = shared.get("used", 0)
            if used + recipients > 20:
                return False
            shared["used"] = used + recipients
            return True

    first = SharedBudget(epoch=7)
    second = SharedBudget(epoch=7)
    await SendAdmissionGuard(first).authorize(
        app_id=1,
        category="notice",
        channel="api",
        recipient_count=20,
        estimated_segments=20,
    )
    with pytest.raises(SendAdmissionRejected) as rejected:
        await SendAdmissionGuard(second).authorize(
            app_id=1,
            category="verify",
            channel="api",
            recipient_count=1,
            estimated_segments=1,
        )
    assert rejected.value.reason == "recovery_rate"
    assert rejected.value.retry_after_s == 1
    next_epoch = SharedBudget(epoch=8)
    with pytest.raises(SendAdmissionRejected, match="发送通道暂时不可用"):
        await SendAdmissionGuard(next_epoch).authorize(
            app_id=1,
            category="notice",
            channel="api",
            recipient_count=20,
            estimated_segments=20,
        )
    assert next_epoch.consumed[0]["epoch"] == 8


@pytest.mark.asyncio
async def test_recovery_budget_fail_closes_when_control_plane_down() -> None:
    repo = RecoveryBudgetFacts(error=RuntimeError("control redis down"))
    with pytest.raises(SendAdmissionRejected) as error:
        await SendAdmissionGuard(repo).authorize(
            app_id=1,
            category="notice",
            channel="api",
            recipient_count=1,
            estimated_segments=1,
        )
    assert error.value.reason == "recovery_rate"

    class PersistOnly(FakeFacts):
        def __init__(self) -> None:
            super().__init__(facts())

        async def load_control_state(self) -> dict[str, object]:
            from datetime import UTC, datetime, timedelta

            now = datetime.now(UTC)
            return {
                "state": "degraded",
                "reason_code": "recovery_hold",
                "state_epoch": 3,
                "hold_until": now + timedelta(seconds=60),
                "valid_until": now + timedelta(seconds=10),
                "db_now": now,
            }

        async def save_control_state(self, **values: object) -> dict[str, object]:
            return {
                "state": values["state"],
                "reason_code": values["reason"],
                "state_epoch": 3,
                "outcome": "saved",
            }

    with pytest.raises(SendAdmissionUnavailable):
        await SendAdmissionGuard(PersistOnly()).authorize(
            app_id=1,
            category="notice",
            channel="api",
            recipient_count=1,
            estimated_segments=1,
        )


@pytest.mark.asyncio
async def test_repository_recovery_budget_uses_shared_window_and_epoch_fence() -> None:
    from app.services.send_admission_repository import RECOVERY_BUDGET_LUA

    class EvalRedis:
        def __init__(self, allowed: int) -> None:
            self.allowed = allowed
            self.calls: list[tuple[object, ...]] = []

        async def eval(self, *args: object) -> int:
            self.calls.append(args)
            return self.allowed

    redis = EvalRedis(1)
    repository = SqlSendAdmissionRepository(
        settings=type(
            "S",
            (),
            {"database_url": "postgresql+asyncpg://x", "redis_control_url": "redis://x"},
        )(),
        redis=redis,
    )
    allowed = await repository.consume_recovery_budget(
        epoch=4,
        batches=1,
        recipients=20,
        segments=20,
        limits=SendAdmissionLimits(),
    )
    assert allowed is True
    script, key_count, key, *argv = redis.calls[0]
    assert script == RECOVERY_BUDGET_LUA
    assert "INCRBY" not in script
    assert "HSET" in script
    assert key_count == 1
    assert key == "admission:recovery:window"
    assert argv[6] == "4"
    assert argv[:3] == ["1", "20", "20"]
    redis.allowed = 0
    denied = await repository.consume_recovery_budget(
        epoch=4,
        batches=1,
        recipients=1,
        segments=1,
        limits=SendAdmissionLimits(),
    )
    assert denied is False

    class BoomRedis:
        async def eval(self, *_args: object) -> object:
            raise RuntimeError("down")

    boom = SqlSendAdmissionRepository(
        settings=type(
            "S",
            (),
            {"database_url": "postgresql+asyncpg://x", "redis_control_url": "redis://x"},
        )(),
        redis=BoomRedis(),
    )
    with pytest.raises(RuntimeError, match="recovery budget control plane"):
        await boom.consume_recovery_budget(
            epoch=4,
            batches=1,
            recipients=1,
            segments=1,
            limits=SendAdmissionLimits(),
        )


def test_send_admission_repository_selects_worker_or_api_pool_by_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.services.send_admission_repository as repo_module

    observed: list[tuple[object, str | None]] = []

    def fake_engine(url: object, *, component: str | None = None) -> object:
        observed.append((url, component))
        return ("engine", component)

    monkeypatch.setattr(repo_module, "database_engine", fake_engine)
    assert SqlSendAdmissionRepository._db_component == "api"

    api_settings = type(
        "ApiSettings",
        (),
        {
            "database_url": "postgresql+asyncpg://api",
            "redis_control_url": "redis://control",
            "sms_component": "api",
        },
    )()
    worker_settings = type(
        "WorkerSettings",
        (),
        {
            "database_url": "postgresql+asyncpg://worker",
            "redis_control_url": "redis://control",
            "sms_component": "worker",
        },
    )()

    api_repo = SqlSendAdmissionRepository(settings=api_settings, redis=FakeRedis([]))  # type: ignore[arg-type]
    worker_repo = SqlSendAdmissionRepository(settings=worker_settings, redis=FakeRedis([]))  # type: ignore[arg-type]

    assert api_repo._engine() == ("engine", "api")
    assert worker_repo._engine() == ("engine", "worker")
    assert observed == [
        ("postgresql+asyncpg://api", "api"),
        ("postgresql+asyncpg://worker", "worker"),
    ]


@pytest.mark.asyncio
async def test_build_send_pipeline_respects_injected_and_worker_settings_for_admission_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 队列模块首次导入会初始化 Celery。先用完整测试配置加载，避免依赖其他测试的导入顺序。
    import base64

    from app.services import send_admission as admission_module
    from app.services.pipeline import factory as factory_module
    from app.services.queue import CeleryQueuePublisher

    key = base64.b64encode(b"k" * 32).decode()
    default_api = type(
        "DefaultApiSettings",
        (),
        {
            "database_url": "postgresql+asyncpg://default-api",
            "redis_control_url": "redis://default-control",
            "sms_component": "api",
            "credential": lambda _self, _name: key,
            "optional_credential": lambda _self, _name: None,
        },
    )()
    custom_worker = type(
        "CustomWorkerSettings",
        (),
        {
            "database_url": "postgresql+asyncpg://custom-worker",
            "redis_control_url": "redis://custom-control",
            "sms_component": "worker",
            "credential": lambda _self, _name: key,
            "optional_credential": lambda _self, _name: None,
        },
    )()

    class DummyStore:
        def __init__(self, settings: object) -> None:
            self.settings = settings

        async def load_config(self, _dept: str) -> dict[str, str]:
            return {}

    monkeypatch.setattr("app.settings.get_settings", lambda: default_api)
    monkeypatch.setattr(factory_module, "get_settings", lambda: default_api)
    monkeypatch.setattr(factory_module, "redis_client", lambda _url: FakeRedis([]))
    monkeypatch.setattr(
        "app.services.send_admission_repository.redis_client",
        lambda _url: FakeRedis([]),
    )
    monkeypatch.setattr("app.services.pipeline_repository.SqlPipelineStore", DummyStore)
    admission_module.get_send_admission_guard.cache_clear()
    admission_module._get_worker_send_admission_guard.cache_clear()

    singleton = admission_module.get_send_admission_guard()
    api_pipeline = await factory_module.build_send_pipeline(dept="平台部")
    worker_pipeline = await factory_module.build_send_pipeline(
        dept="平台部",
        settings=custom_worker,  # type: ignore[arg-type]
    )

    assert isinstance(api_pipeline.publisher, CeleryQueuePublisher)
    assert isinstance(worker_pipeline.publisher, CeleryQueuePublisher)
    assert api_pipeline.admission_guard is singleton
    assert worker_pipeline.admission_guard is not singleton
    assert worker_pipeline.admission_guard.repository.settings is custom_worker  # type: ignore[attr-defined]
    admission_module.get_send_admission_guard.cache_clear()
    admission_module._get_worker_send_admission_guard.cache_clear()


def test_get_send_admission_guard_snapshot_across_event_loops_and_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from app.services import send_admission as admission_module

    class SlowRepo(FakeFacts):
        async def load(self) -> SendAdmissionFacts:
            await asyncio.sleep(0.01)
            return await super().load()

        async def load_app_callbacks(self, app_id: int) -> AppCallbackFacts:
            await asyncio.sleep(0.01)
            return AppCallbackFacts(0, 0)

    repo = SlowRepo(facts())
    settings_stub = type(
        "LoopSettings",
        (),
        {
            "database_url": "postgresql+asyncpg://loop-test",
            "redis_control_url": "redis://loop-test",
            "sms_component": "api",
        },
    )()
    monkeypatch.setattr("app.settings.get_settings", lambda: settings_stub)
    monkeypatch.setattr(
        "app.services.send_admission_repository.SqlSendAdmissionRepository",
        lambda _settings=None: repo,
    )
    admission_module.get_send_admission_guard.cache_clear()

    async def exercise_guard() -> tuple[int, int]:
        guard = admission_module.get_send_admission_guard()
        first, second, _, _ = await asyncio.gather(
            guard.snapshot(),
            guard.snapshot(),
            guard._authorize_app_callbacks(1),
            guard._authorize_app_callbacks(1),
        )
        return first.version, second.version

    try:
        v1_a, v1_b = asyncio.run(exercise_guard())
        v2_a, v2_b = asyncio.run(exercise_guard())
        assert v1_a == v1_b == 1
        # 切换事件循环后旧快照失效，并发调用在新循环上重建锁且不抛 RuntimeError。
        assert v2_a == v2_b == 2

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(lambda: asyncio.run(exercise_guard())) for _ in range(6)]
            for item in futures:
                left, right = item.result(timeout=5)
                assert left >= 2 and right >= 2
    finally:
        admission_module.get_send_admission_guard.cache_clear()


@pytest.mark.asyncio
async def test_send_admission_guard_and_repository_follow_settings_and_runtime_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.core.runtime_resources as resources
    import app.services.send_admission_repository as repo_module
    from app.services import send_admission as admission_module

    redis_instances: dict[str, list[FakeRedis]] = {}

    def fake_redis_client(url: str) -> FakeRedis:
        bucket = redis_instances.setdefault(url, [])
        if not bucket or url not in resources._REDIS_CLIENTS:
            created = FakeRedis([None, None, "0"])
            resources._REDIS_CLIENTS[url] = type(
                "Closable", (), {"aclose": lambda self=None: _noop_close()}
            )()  # type: ignore[assignment]
            bucket.append(created)
        return bucket[-1]

    async def _noop_close() -> None:
        return None

    settings_a = type(
        "SettingsA",
        (),
        {
            "database_url": "postgresql+asyncpg://db-a",
            "redis_control_url": "redis://control-a",
            "sms_component": "api",
        },
    )()
    settings_b = type(
        "SettingsB",
        (),
        {
            "database_url": "postgresql+asyncpg://db-b",
            "redis_control_url": "redis://control-b",
            "sms_component": "api",
        },
    )()
    current = {"value": settings_a}
    monkeypatch.setattr("app.settings.get_settings", lambda: current["value"])
    monkeypatch.setattr(repo_module, "redis_client", fake_redis_client)
    admission_module.get_send_admission_guard.cache_clear()

    guard_a1 = admission_module.get_send_admission_guard()
    guard_a2 = admission_module.get_send_admission_guard()
    assert guard_a1 is guard_a2

    current["value"] = settings_b
    guard_b = admission_module.get_send_admission_guard()
    assert guard_b is not guard_a1
    assert guard_b.repository.settings is settings_b  # type: ignore[attr-defined]

    repo = SqlSendAdmissionRepository(settings_a)  # type: ignore[arg-type]
    first_redis = repo.redis
    assert repo.redis is first_redis

    await resources.close_runtime_resources()
    rebuilt_guard = admission_module.get_send_admission_guard()
    assert rebuilt_guard is not guard_b
    second_redis = repo.redis
    assert second_redis is not first_redis
    admission_module.get_send_admission_guard.cache_clear()
