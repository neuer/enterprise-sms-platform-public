from __future__ import annotations

from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from app.core.auth.accounts import SecurityPrincipal
from app.core.jobtrack import JobSpec
from app.services import ops_dispatch as ops_dispatch_module
from app.services.ops import JobNotFound, JobOpsService, JobRecord, JobRoute
from app.services.ops_dispatch import (
    OutboxBatchSender,
    OutboxJobSender,
    SignAdoptionConflict,
    SignAdoptionSender,
    SignSyncSender,
    TemplateSyncSender,
)
from app.services.ops_repository import SqlOpsRepository
from app.services.outbox import PHONE_IN_TEXT, validate_spec

NOW = datetime(2026, 7, 12, 8, 0, tzinfo=UTC)
ADMIN = SecurityPrincipal(1, 10, "admin01", "平台部", "admin")


class FakeResult:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = rows

    def mappings(self) -> FakeResult:
        return self

    def __iter__(self) -> Iterator[dict[str, object]]:
        return iter(self.rows)

    def one_or_none(self) -> dict[str, object] | None:
        assert len(self.rows) <= 1
        return self.rows[0] if self.rows else None


class FakeConnection:
    def __init__(self, result: FakeResult) -> None:
        self.result = result
        self.calls: list[tuple[str, Any]] = []

    async def execute(self, statement: object, params: Any = None) -> FakeResult:
        self.calls.append((str(statement), params))
        return self.result


class FakeContext:
    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection

    async def __aenter__(self) -> FakeConnection:
        return self.connection

    async def __aexit__(self, *_: object) -> None:
        return None


class FakeEngine:
    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection

    def connect(self) -> FakeContext:
        return FakeContext(self.connection)

    async def dispose(self) -> None:
        return None


class FakeTransactionEngine:
    def __init__(self) -> None:
        self.connection = object()
        self.disposed = False

    def begin(self) -> FakeContext:
        return FakeContext(self.connection)  # type: ignore[arg-type]

    async def dispose(self) -> None:
        self.disposed = True


@pytest.mark.asyncio
async def test_job_list_uses_specs_and_returns_health_statistics() -> None:
    connection = FakeConnection(
        FakeResult(
            [
                {
                    "job_name": "poll_report",
                    "last_run_at": NOW,
                    "last_status": "success",
                    "last_duration_ms": 120,
                    "last_items": 9,
                    "success_rate_24h": 0.75,
                    "stalled": False,
                }
            ]
        )
    )
    repo = SqlOpsRepository()
    repo._engine = lambda: FakeEngine(connection)  # type: ignore[method-assign]

    items = await repo.list_jobs((JobSpec("poll_report", 60),), now=NOW)

    assert items[0].last_items == 9 and items[0].success_rate_24h == 0.75
    sql, params = connection.calls[0]
    normalized_sql = " ".join(sql.split())
    assert "unnest( CAST(:job_names AS text[]),CAST(:intervals AS integer[]) )" in normalized_sql
    assert "status IN ('success','failed')" in sql
    assert "expect_interval_s*2" in sql
    assert params["job_names"] == ["poll_report"]


class FakeJobRepository:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    async def list_jobs(
        self, specs: Sequence[JobSpec], *, now: datetime
    ) -> tuple[JobRecord, ...]:
        return ()

    async def audit_job_trigger(
        self,
        job_name: str,
        *,
        actor: str,
        ip: str,
        principal: SecurityPrincipal,
    ) -> None:
        self.events.append(f"audit:{job_name}:{actor}:{ip}:{principal.account_id}")


class FakeSender:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    async def send(self, task_name: str, queue: str) -> None:
        self.events.append(f"send:{task_name}:{queue}")


@pytest.mark.asyncio
async def test_job_trigger_is_allowlisted_and_repeated_trigger_is_dispatched_again() -> None:
    """UAT-20 会在 17/18 之后再次触发同一任务；每次都必须受理而不是 500。"""
    events: list[str] = []
    service = JobOpsService(
        FakeJobRepository(events),
        FakeSender(events),
        {"poll_report": JobSpec("poll_report", 60)},
        {"poll_report": JobRoute("app.tasks.poll_report", "realtime-report")},
        clock=lambda: NOW,
    )

    await service.trigger("poll_report", actor="admin01", ip="10.0.0.8", principal=ADMIN)
    await service.trigger("poll_report", actor="admin01", ip="10.0.0.8", principal=ADMIN)

    assert events == [
        "audit:poll_report:admin01:10.0.0.8:1",
        "send:app.tasks.poll_report:realtime-report",
        "audit:poll_report:admin01:10.0.0.8:1",
        "send:app.tasks.poll_report:realtime-report",
    ]


@pytest.mark.asyncio
async def test_unknown_or_untracked_job_is_never_dispatched() -> None:
    events: list[str] = []
    service = JobOpsService(
        FakeJobRepository(events),
        FakeSender(events),
        {"poll_report": JobSpec("poll_report", 60)},
        {"poll_report": JobRoute("app.tasks.poll_report", "realtime")},
        clock=lambda: NOW,
    )

    with pytest.raises(JobNotFound):
        await service.trigger(
            "app.tasks.send.process_chunk",
            actor="admin01",
            ip="10.0.0.8",
            principal=ADMIN,
        )

    assert events == []


@pytest.mark.asyncio
async def test_tracked_but_not_allowlisted_job_is_404_without_audit() -> None:
    events: list[str] = []
    service = JobOpsService(
        FakeJobRepository(events),
        FakeSender(events),
        {"process_chunk": JobSpec("process_chunk", 60)},
        {"process_chunk": JobRoute("app.tasks.send.process_chunk", "realtime")},
        clock=lambda: NOW,
    )

    with pytest.raises(JobNotFound):
        await service.trigger("process_chunk", actor="admin01", ip="10.0.0.8", principal=ADMIN)

    assert events == []


@pytest.mark.asyncio
async def test_security_daily_generate_manual_trigger_is_allowlisted() -> None:
    events: list[str] = []
    service = JobOpsService(
        FakeJobRepository(events),
        FakeSender(events),
        {"security_daily_generate": JobSpec("security_daily_generate", 60)},
        {
            "security_daily_generate": JobRoute(
                "app.tasks.security_daily_generate", "bulk"
            )
        },
        clock=lambda: NOW,
    )

    await service.trigger(
        "security_daily_generate",
        actor="admin01",
        ip="10.0.0.8",
        principal=ADMIN,
    )

    assert events == [
        "audit:security_daily_generate:admin01:10.0.0.8:1",
        "send:app.tasks.security_daily_generate:bulk",
    ]


def test_every_beat_job_spec_and_route_key_pair_is_triggerable() -> None:
    """跟踪名、路由键与允许清单三方一致，杜绝手动触发死路（#345/#346）。"""

    from app.core.jobtrack import JOB_SPECS
    from app.services.outbox import MANUAL_JOB_TASK_NAMES
    from app.tasks import register_task_modules
    from app.tasks.scheduler import build_beat_schedule

    register_task_modules()
    for value in build_beat_schedule({}).values():
        task_name = str(value["task"])
        if task_name not in MANUAL_JOB_TASK_NAMES:
            continue
        route_key = task_name.rsplit(".", 1)[-1]
        assert route_key in JOB_SPECS, f"beat 任务 {task_name} 的路由键缺 JOB_SPECS 项"


@pytest.mark.asyncio
async def test_ops_senders_persist_unique_outbox_requests_without_broker_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engines: list[FakeTransactionEngine] = []
    specs: list[Any] = []
    audits: list[tuple[str, Any]] = []

    def engine(_database_url: object) -> FakeTransactionEngine:
        selected = FakeTransactionEngine()
        engines.append(selected)
        return selected

    async def enqueue(_connection: object, spec: Any) -> None:
        specs.append(spec)

    async def bind_audit(_connection: object, **values: object) -> None:
        audits.append(("bind", values))

    async def insert_audit(_connection: object, event: object) -> None:
        audits.append(("insert", event))

    async def reserve_adoption(_connection: object, _sign_id: int) -> bool:
        return False

    monkeypatch.setattr(ops_dispatch_module, "database_engine", engine)
    monkeypatch.setattr(ops_dispatch_module, "enqueue_outbox", enqueue)
    monkeypatch.setattr(
        ops_dispatch_module,
        "bind_connection_audit_subject",
        bind_audit,
    )
    monkeypatch.setattr(ops_dispatch_module, "insert_audit", insert_audit)
    monkeypatch.setattr(
        SignAdoptionSender,
        "_reserve_adoption",
        staticmethod(reserve_adoption),
    )
    settings = type("SettingsStub", (), {"database_url": "postgresql://test"})()

    await OutboxJobSender(settings).send("app.tasks.poll_report", "realtime-report")
    await OutboxJobSender(settings).send("app.tasks.poll_report", "realtime-report")
    await OutboxJobSender(settings).send("app.tasks.expire_approvals", "realtime")
    await TemplateSyncSender(settings, clock=lambda: NOW).send_template(
        7,
        principal=ADMIN,
        ip="10.0.0.8",
    )
    await TemplateSyncSender(settings, clock=lambda: NOW).send_template(
        7,
        principal=ADMIN,
        ip="10.0.0.8",
    )
    await SignSyncSender(settings, clock=lambda: NOW).send_sign(
        8,
        principal=ADMIN,
        ip="10.0.0.8",
    )
    await SignSyncSender(settings, clock=lambda: NOW).send_sign(
        8,
        principal=ADMIN,
        ip="10.0.0.8",
    )
    await SignAdoptionSender(settings).send_sign(
        9,
        112074,
        principal=ADMIN,
        ip="10.0.0.8",
    )
    await OutboxBatchSender(settings).send_batch("a" * 32, "realtime")

    (
        first_poll,
        second_poll,
        job,
        template_sync,
        repeated_template_sync,
        sign_sync,
        repeated_sign_sync,
        sign_adoption,
        batch,
    ) = specs
    assert first_poll.task_name == "app.tasks.outbox.trigger_job"
    assert first_poll.args == ("app.tasks.poll_report",)
    assert first_poll.queue == "realtime-report"
    assert first_poll.dedup_key.startswith("job.trigger:poll_report:")
    assert second_poll.dedup_key.startswith("job.trigger:poll_report:")
    assert first_poll.dedup_key != second_poll.dedup_key
    assert job.task_name == "app.tasks.outbox.trigger_job"
    assert job.args == ("app.tasks.expire_approvals",)
    assert job.dedup_key.startswith("job.trigger:expire_approvals:")
    assert template_sync.event_type == "template.sync"
    assert template_sync.aggregate_type == "sms_template"
    assert template_sync.aggregate_id == "7"
    assert template_sync.task_name == "app.tasks.sync_template"
    assert template_sync.queue == "realtime"
    assert template_sync.args == (7,)
    assert template_sync.max_attempts == 3
    assert repeated_template_sync.dedup_key == template_sync.dedup_key
    assert sign_sync.event_type == "job.trigger"
    assert sign_sync.aggregate_type == "sms_sign"
    assert sign_sync.aggregate_id == "8"
    assert sign_sync.task_name == "app.tasks.outbox.trigger_job"
    assert sign_sync.queue == "realtime"
    assert sign_sync.args == ("app.tasks.sync_signs", 8)
    assert sign_sync.max_attempts == 3
    assert sign_sync.dedup_key.startswith("job.trigger:sync_signs:8:")
    assert repeated_sign_sync.dedup_key == sign_sync.dedup_key
    assert sign_adoption.event_type == "sign.adopt"
    assert sign_adoption.aggregate_type == "sms_sign"
    assert sign_adoption.aggregate_id == "9"
    assert sign_adoption.task_name == "app.tasks.adopt_sign"
    assert sign_adoption.queue == "realtime"
    assert sign_adoption.args == (9, 112074)
    assert sign_adoption.max_attempts == 3
    assert sign_adoption.dedup_key.startswith("sign.adopt:9:")
    audit_events = [value for kind, value in audits if kind == "insert"]
    assert [event.action for event in audit_events] == [
        "template_sync",
        "template_sync",
        "sign_sync",
        "sign_sync",
        "sign_adopt",
    ]
    assert audit_events[0].after == {"status": "requested"}
    assert audit_events[2].after == {"status": "requested"}
    assert audit_events[4].after == {
        "status": "requested",
        "vendor_sign_id": 112074,
        "pending_bind_superseded": False,
    }
    assert batch.task_name == "app.tasks.send.process_batch"
    assert batch.args == ("a" * 32,)
    assert batch.dedup_key.startswith("batch.ready:")
    assert batch.dedup_key != "batch.ready:" + "a" * 32
    assert all(not selected.disposed for selected in engines)


@pytest.mark.asyncio
async def test_sign_adoption_supersedes_only_unpublished_bind() -> None:
    class SequenceConnection:
        def __init__(self) -> None:
            self.results = [
                FakeResult([{"vendor_state": "pending", "vendor_sign_id": None}]),
                FakeResult([{"event_type": "sign.bind", "state": "pending"}]),
                FakeResult([]),
            ]
            self.calls: list[tuple[str, object]] = []

        async def execute(self, statement: object, params: object = None) -> FakeResult:
            self.calls.append((str(statement), params))
            return self.results.pop(0)

    connection = SequenceConnection()

    assert await SignAdoptionSender._reserve_adoption(connection, 9) is True
    assert "FROM sms_sign" in connection.calls[0][0]
    assert "FOR UPDATE" in connection.calls[0][0]
    assert "FROM outbox_event" in connection.calls[1][0]
    assert "state='completed'" in connection.calls[2][0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "active_event",
    (
        {"event_type": "sign.bind", "state": "leased"},
        {"event_type": "sign.adopt", "state": "pending"},
    ),
)
async def test_sign_adoption_rejects_active_external_intent(
    active_event: dict[str, object],
) -> None:
    class SequenceConnection:
        def __init__(self) -> None:
            self.results = [
                FakeResult([{"vendor_state": "pending", "vendor_sign_id": None}]),
                FakeResult([active_event]),
            ]

        async def execute(self, _statement: object, _params: object = None) -> FakeResult:
            return self.results.pop(0)

    with pytest.raises(SignAdoptionConflict):
        await SignAdoptionSender._reserve_adoption(SequenceConnection(), 9)


@pytest.mark.asyncio
async def test_outbox_job_sender_skips_phone_shaped_uuid_for_db_no_pii_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """防止 uuid4 尾段偶发出现 1\\d{10} 触发 ck_outbox_refs_no_pii（UAT-16 500 根因）。"""

    specs: list[Any] = []
    candidates = iter(
        (
            UUID("00000000-0000-4000-8000-a13800138000"),
            UUID("00000000-0000-4000-8000-13800138000a"),
            UUID("00000000-0000-4000-8000-abcdefabcdef"),
        )
    )

    async def enqueue(_connection: object, spec: Any) -> None:
        specs.append(spec)

    monkeypatch.setattr(ops_dispatch_module, "uuid4", lambda: next(candidates))
    monkeypatch.setattr(
        ops_dispatch_module,
        "database_engine",
        lambda _database_url: FakeTransactionEngine(),
    )
    monkeypatch.setattr(ops_dispatch_module, "enqueue_outbox", enqueue)
    settings = type("SettingsStub", (), {"database_url": "postgresql://test"})()

    await OutboxJobSender(settings).send("app.tasks.poll_balance", "realtime")

    assert len(specs) == 1
    spec = specs[0]
    validate_spec(spec)
    assert spec.dedup_key == "job.trigger:poll_balance:00000000-0000-4000-8000-abcdefabcdef"
    assert PHONE_IN_TEXT.search(spec.dedup_key) is None
