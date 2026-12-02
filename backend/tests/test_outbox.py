from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from app.core import sql_repository as sql_repository_module
from app.core.auth.accounts import SecurityPrincipal
from app.services.outbox import (
    OutboxClaim,
    OutboxDeferred,
    OutboxDispatcher,
    OutboxEventSpec,
    OutboxExecutor,
    OutboxLease,
    OutboxLeaseLost,
    validate_spec,
)
from app.services.outbox_queue import CeleryOutboxPublisher
from app.services.outbox_repository import SqlOutboxRepository
from app.services.sign_repository import SqlSignRepository
from app.services.template_repository import SqlTemplateRepository
from app.tasks import celery_app
from app.tasks import outbox as outbox_task_module
from tests.support.fake_db import FakeConnection, FakeEngine, FakeResult

WAIT_FOR_CALLS = 0


def event_spec(**overrides: Any) -> OutboxEventSpec:
    values: dict[str, Any] = {
        "event_type": "batch.ready",
        "aggregate_type": "sms_batch",
        "aggregate_id": "BATCH-1",
        "task_name": "app.tasks.send.process_batch",
        "queue": "realtime",
        "args": ("BATCH-1",),
        "dedup_key": "batch.ready:BATCH-1",
    }
    values.update(overrides)
    return OutboxEventSpec(**values)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("aggregate_id", "13800138000"),
        ("dedup_key", "batch:13800138000"),
        ("args", ("短信正文", {"body": "hello"})),
        ("args", ("credential", {"secret": "value"})),
        ("args", (True,)),
        ("args", (None,)),
        ("queue", "arbitrary"),
        ("task_name", "os.system"),
        ("task_name", "app.tasks.housekeeping.cleanup"),
        ("correlation_id", UUID(int=0)),
    ],
)
def test_outbox_contract_rejects_pii_secret_body_and_route_injection(
    field: str,
    value: object,
) -> None:
    with pytest.raises(ValueError):
        validate_spec(event_spec(**{field: value}))


def test_outbox_contract_accepts_database_references_only() -> None:
    validate_spec(event_spec(args=(12, "BATCH-1")))


def test_outbox_contract_allows_only_fixed_manual_job_references() -> None:
    request_id = "c0a80101-0000-4000-8000-000000000139"
    spec = event_spec(
        event_type="job.trigger",
        aggregate_type="job",
        aggregate_id="expire_approvals",
        task_name="app.tasks.outbox.trigger_job",
        args=("app.tasks.expire_approvals",),
        dedup_key=f"job.trigger:expire_approvals:{request_id}",
    )

    validate_spec(spec)
    validate_spec(replace(spec, queue="realtime-report"))
    with pytest.raises(ValueError, match="manual job"):
        validate_spec(replace(spec, args=("app.tasks.send.process_chunk",)))


def test_outbox_contract_allows_only_exact_sign_sync_job_reference() -> None:
    sign_id = 1_380_013_800
    spec = event_spec(
        event_type="job.trigger",
        aggregate_type="sms_sign",
        aggregate_id=str(sign_id),
        task_name="app.tasks.outbox.trigger_job",
        queue="realtime",
        args=("app.tasks.sync_signs", sign_id),
        dedup_key=f"job.trigger:sync_signs:{sign_id}:29772480",
        max_attempts=3,
    )

    validate_spec(spec)
    for malformed in (
        replace(spec, event_type="sign.sync"),
        replace(spec, aggregate_type="job"),
        replace(spec, aggregate_id="1380013801"),
        replace(spec, args=("app.tasks.sync_signs", 1_380_013_801)),
        replace(spec, args=("app.tasks.poll_report", sign_id)),
        replace(
            spec,
            aggregate_id="2147483648",
            args=("app.tasks.sync_signs", 2_147_483_648),
            dedup_key="job.trigger:sync_signs:2147483648:29772480",
        ),
        replace(spec, queue="bulk"),
        replace(spec, max_attempts=12),
        replace(spec, dedup_key=f"job.trigger:sync_signs:{sign_id}:0"),
    ):
        with pytest.raises(ValueError, match="manual job"):
            validate_spec(malformed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sign_id", "claim_args", "expected_call"),
    [
        (None, ("app.tasks.sync_signs",), ("tracked", ())),
        (7, ("app.tasks.sync_signs", 7), ("exact", (7,))),
    ],
)
async def test_manual_job_worker_preserves_full_and_exact_sign_sync(
    sign_id: int | None,
    claim_args: tuple[str | int, ...],
    expected_call: tuple[str, tuple[int, ...]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event_id = uuid4()
    observed: list[tuple[str, tuple[int, ...]]] = []

    class FakeTask:
        def run(self, *args: int) -> int:
            observed.append(("tracked", args))
            return 1

    async def sync_exact(selected_sign_id: int) -> int:
        observed.append(("exact", (selected_sign_id,)))
        return 1

    class FakeExecutor:
        def __init__(self, _repository: object) -> None:
            pass

        async def run(
            self,
            selected_event_id: UUID,
            *,
            expected_type: str,
            effect: Any,
        ) -> int:
            assert selected_event_id == event_id
            assert expected_type == "job.trigger"
            return await effect(
                OutboxClaim(event_id, uuid4(), "job.trigger", claim_args)
            )

    fake_celery = type(
        "FakeCelery",
        (),
        {"tasks": {"app.tasks.sync_signs": FakeTask()}},
    )()
    monkeypatch.setattr(outbox_task_module, "celery_app", fake_celery)
    monkeypatch.setattr(outbox_task_module, "_sync_exact_sign", sync_exact)
    monkeypatch.setattr(outbox_task_module, "OutboxExecutor", FakeExecutor)
    monkeypatch.setattr(
        outbox_task_module,
        "SqlOutboxRepository",
        lambda _settings: object(),
    )
    monkeypatch.setattr(outbox_task_module, "get_settings", lambda: object())

    assert (
        await outbox_task_module._trigger_job(
            "app.tasks.sync_signs",
            str(event_id),
            sign_id=sign_id,
        )
        == 1
    )
    assert observed == [expected_call]


@pytest.mark.asyncio
async def test_exact_sign_sync_worker_rejects_claim_mismatch_before_task_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event_id = uuid4()
    task_run = False

    class FakeTask:
        def run(self, *_args: int) -> int:
            nonlocal task_run
            task_run = True
            return 1

    class FakeExecutor:
        def __init__(self, _repository: object) -> None:
            pass

        async def run(
            self,
            _event_id: UUID,
            *,
            expected_type: str,
            effect: Any,
        ) -> int:
            assert expected_type == "job.trigger"
            return await effect(
                OutboxClaim(
                    event_id,
                    uuid4(),
                    "job.trigger",
                    ("app.tasks.sync_signs", 8),
                )
            )

    fake_celery = type(
        "FakeCelery",
        (),
        {"tasks": {"app.tasks.sync_signs": FakeTask()}},
    )()
    monkeypatch.setattr(outbox_task_module, "celery_app", fake_celery)
    monkeypatch.setattr(outbox_task_module, "OutboxExecutor", FakeExecutor)
    monkeypatch.setattr(
        outbox_task_module,
        "SqlOutboxRepository",
        lambda _settings: object(),
    )
    monkeypatch.setattr(outbox_task_module, "get_settings", lambda: object())

    with pytest.raises(ValueError, match="args mismatch"):
        await outbox_task_module._trigger_job(
            "app.tasks.sync_signs",
            str(event_id),
            sign_id=7,
        )
    assert task_run is False


def test_trigger_job_task_decodes_legacy_and_exact_published_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, int | None]] = []

    def trigger(
        task_name: str,
        event_id: str,
        *,
        sign_id: int | None = None,
    ) -> object:
        calls.append((task_name, event_id, sign_id))
        return object()

    monkeypatch.setattr(outbox_task_module, "_trigger_job", trigger)
    monkeypatch.setattr(outbox_task_module, "run_worker_async", lambda _value: 1)
    task = cast(Any, outbox_task_module.trigger_job)

    assert task.run("app.tasks.poll_report", "legacy-event-id") == 1
    assert task.run("app.tasks.sync_signs", 7, "exact-event-id") == 1
    assert calls == [
        ("app.tasks.poll_report", "legacy-event-id", None),
        ("app.tasks.sync_signs", "exact-event-id", 7),
    ]


@pytest.mark.parametrize(
    ("task_name", "event_type", "aggregate_type"),
    [
        ("app.tasks.bind_template", "template.bind", "sms_template"),
        ("app.tasks.bind_sign", "sign.bind", "sms_sign"),
    ],
)
def test_outbox_contract_allows_only_exact_vendor_binding_references(
    task_name: str,
    event_type: str,
    aggregate_type: str,
) -> None:
    request_id = "c0a80101-0000-4000-8000-000000000139"
    spec = event_spec(
        event_type=event_type,
        aggregate_type=aggregate_type,
        aggregate_id="13800138000",
        task_name=task_name,
        args=(13800138000,),
        dedup_key=f"{event_type}:13800138000:{request_id}",
        max_attempts=1,
    )

    validate_spec(spec)
    with pytest.raises(ValueError, match="vendor binding"):
        validate_spec(replace(spec, args=(13800138001,)))
    with pytest.raises(ValueError, match="vendor binding"):
        validate_spec(replace(spec, queue="bulk"))


def test_outbox_contract_allows_only_exact_template_sync_references() -> None:
    spec = event_spec(
        event_type="template.sync",
        aggregate_type="sms_template",
        aggregate_id="13800138000",
        task_name="app.tasks.sync_template",
        queue="realtime",
        args=(13800138000,),
        dedup_key="template.sync:13800138000:29772480",
        max_attempts=3,
    )

    validate_spec(spec)
    for malformed in (
        replace(spec, event_type="job.trigger"),
        replace(spec, aggregate_id="13800138001"),
        replace(spec, args=(13800138001,)),
        replace(spec, queue="bulk"),
        replace(spec, max_attempts=12),
        replace(spec, dedup_key="template.sync:13800138000:0"),
    ):
        with pytest.raises(ValueError, match="template sync"):
            validate_spec(malformed)


def test_outbox_contract_allows_only_exact_sign_adoption_references() -> None:
    request_id = "c0a80101-0000-4000-8000-000000000139"
    spec = event_spec(
        event_type="sign.adopt",
        aggregate_type="sms_sign",
        aggregate_id="9",
        task_name="app.tasks.adopt_sign",
        queue="realtime",
        args=(9, 112074),
        dedup_key=f"sign.adopt:9:{request_id}",
        max_attempts=3,
    )

    validate_spec(spec)
    for malformed in (
        replace(spec, event_type="job.trigger"),
        replace(spec, aggregate_id="10"),
        replace(spec, args=(10, 112074)),
        replace(spec, args=(9, 0)),
        replace(spec, args=(9, 2_147_483_648)),
        replace(spec, queue="bulk"),
        replace(spec, max_attempts=12),
        replace(spec, dedup_key="sign.adopt:9:not-a-uuid"),
    ):
        with pytest.raises(ValueError, match="sign adoption"):
            validate_spec(malformed)


def test_outbox_contract_accepts_phone_shaped_digits_inside_opaque_batch_id() -> None:
    batch_no = "13800138000" + "a" * 21

    validate_spec(
        event_spec(
            aggregate_id=batch_no,
            args=(batch_no,),
            dedup_key=f"batch.ready:{batch_no}",
        )
    )
    validate_spec(
        event_spec(
            event_type="quota.compensation",
            aggregate_id=batch_no,
            task_name="app.tasks.outbox.compensate_quota",
            args=(
                7,
                "平台部",
                "notice",
                "20260726",
                1,
                f"batch:{batch_no}:cancelled",
            ),
            dedup_key=f"batch:{batch_no}:cancelled",
        )
    )


def test_outbox_contract_accepts_phone_shaped_digits_inside_usage_uuid() -> None:
    reservation_id = "fa39c47a-4a50-468f-85ca-b12345678901"

    validate_spec(
        event_spec(
            event_type="usage.release",
            aggregate_type="usage_reservation",
            aggregate_id=reservation_id,
            task_name="app.tasks.outbox.release_usage",
            args=(reservation_id,),
            dedup_key=f"usage.release:{reservation_id}",
        )
    )


@pytest.mark.parametrize(
    ("helper", "module_name", "event_type", "task_name"),
    [
        (
            SqlTemplateRepository._enqueue_binding,
            "app.services.template_repository",
            "template.bind",
            "app.tasks.bind_template",
        ),
        (
            SqlSignRepository._enqueue_binding,
            "app.services.sign_repository",
            "sign.bind",
            "app.tasks.bind_sign",
        ),
    ],
)
@pytest.mark.asyncio
async def test_vendor_repository_emits_only_stable_id_binding_intent(
    helper: Any,
    module_name: str,
    event_type: str,
    task_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[OutboxEventSpec] = []

    async def capture(_connection: object, spec: OutboxEventSpec) -> UUID:
        captured.append(spec)
        return uuid4()

    module = __import__(module_name, fromlist=["enqueue_outbox"])
    monkeypatch.setattr(module, "enqueue_outbox", capture)

    await helper(object(), 7)

    assert len(captured) == 1
    spec = captured[0]
    assert spec.event_type == event_type
    assert spec.task_name == task_name
    assert spec.queue == "realtime"
    assert spec.aggregate_id == "7"
    assert spec.args == (7,)
    assert spec.max_attempts == 1
    validate_spec(spec)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("event_type", "usage.changed"),
        ("aggregate_type", "sms_batch"),
        ("aggregate_id", "13800138000"),
        ("args", ("13800138000",)),
        ("dedup_key", "usage.release:13800138000"),
    ],
)
def test_outbox_contract_rejects_malformed_usage_release_reference(
    field: str,
    value: object,
) -> None:
    reservation_id = "fa39c47a-4a50-468f-85ca-b12345678901"
    spec = {
        "event_type": "usage.release",
        "aggregate_type": "usage_reservation",
        "aggregate_id": reservation_id,
        "task_name": "app.tasks.outbox.release_usage",
        "args": (reservation_id,),
        "dedup_key": f"usage.release:{reservation_id}",
    }
    spec[field] = value

    with pytest.raises(ValueError, match="usage release"):
        validate_spec(event_spec(**spec))


def test_outbox_contract_accepts_phone_shaped_chunk_ready_id() -> None:
    chunk_id = 13_800_138_000
    spec = event_spec(
        event_type="chunk.ready",
        aggregate_type="sms_chunk",
        aggregate_id=str(chunk_id),
        task_name="app.tasks.send.process_chunk",
        queue="bulk",
        args=(chunk_id,),
        dedup_key=f"chunk.ready:{chunk_id}",
    )

    validate_spec(spec)
    validate_spec(replace(spec, queue="realtime"))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("event_type", "batch.ready"),
        ("aggregate_type", "sms_batch"),
        ("aggregate_id", "08"),
        ("args", ("13800138000",)),
        ("queue", "callback"),
        ("dedup_key", "chunk.ready:08"),
    ],
)
def test_outbox_contract_rejects_malformed_chunk_ready_reference(
    field: str,
    value: object,
) -> None:
    chunk_id = 8
    spec = {
        "event_type": "chunk.ready",
        "aggregate_type": "sms_chunk",
        "aggregate_id": str(chunk_id),
        "task_name": "app.tasks.send.process_chunk",
        "queue": "realtime",
        "args": (chunk_id,),
        "dedup_key": f"chunk.ready:{chunk_id}",
    }
    spec[field] = value

    with pytest.raises(ValueError):
        validate_spec(event_spec(**spec))


def test_outbox_repository_always_uses_process_shared_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shared_engine = object()
    settings = type("SettingsStub", (), {"database_url": "postgresql+asyncpg://test"})()
    monkeypatch.setattr(
        sql_repository_module,
        "database_engine",
        lambda _database_url: shared_engine,
    )

    assert SqlOutboxRepository(settings)._engine() is shared_engine


@pytest.mark.asyncio
async def test_quota_compensation_uses_fresh_celery_loop_redis_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clients: list[Any] = []
    event_id = uuid4()
    compensation_id = "approval:3:rejected"
    expected_args = (7, "平台部", "notice", "20260726", 1, compensation_id)

    class FakeRedisClient:
        def __init__(self) -> None:
            self.closed = False
            self.eval_calls: list[tuple[object, ...]] = []

        async def eval(self, *args: object) -> list[int]:
            self.eval_calls.append(args)
            return [1, 0, 0]

        async def aclose(self) -> None:
            self.closed = True

    class FakeRedis:
        @staticmethod
        def from_url(redis_url: str, **options: object) -> FakeRedisClient:
            assert redis_url == "redis://test"
            assert options == {"decode_responses": True}
            client = FakeRedisClient()
            clients.append(client)
            return client

    class FakeExecutor:
        def __init__(self, _repository: object) -> None:
            pass

        async def run(
            self,
            selected_event_id: UUID,
            *,
            expected_type: str,
            effect: Any,
        ) -> int:
            assert selected_event_id == event_id
            assert expected_type == "quota.compensation"
            return await effect(
                OutboxClaim(event_id, uuid4(), "quota.compensation", expected_args)
            )

    settings = type(
        "SettingsStub",
        (),
        {
            "database_url": "postgresql+asyncpg://test",
            "redis_control_url": "redis://test",
        },
    )()
    monkeypatch.setattr(outbox_task_module, "Redis", FakeRedis)
    monkeypatch.setattr(outbox_task_module, "OutboxExecutor", FakeExecutor)
    monkeypatch.setattr(outbox_task_module, "get_settings", lambda: settings)

    assert (
        await outbox_task_module._compensate_quota(
            7,
            "平台部",
            "notice",
            "20260726",
            1,
            compensation_id,
            str(event_id),
        )
        == 1
    )
    assert len(clients) == 1
    assert clients[0].closed is True
    assert len(clients[0].eval_calls) == 1


class FakeRepository:
    def __init__(self, leases: list[OutboxLease] | None = None) -> None:
        self.leases = leases or []
        self.claim: OutboxClaim | None = None
        self.events: list[tuple[str, object]] = []
        self.heartbeat_result = True
        self.heartbeat_called = asyncio.Event()

    async def lease_due(self, *, limit: int, lease_seconds: int) -> list[OutboxLease]:
        self.events.append(("lease", (limit, lease_seconds)))
        leases, self.leases = self.leases[:limit], self.leases[limit:]
        return leases

    async def mark_published(self, event_id: UUID, lease_id: UUID) -> None:
        self.events.append(("published", (event_id, lease_id)))

    async def mark_publish_failed(
        self,
        event_id: UUID,
        lease_id: UUID,
        error_type: str,
    ) -> None:
        self.events.append(("publish_failed", (event_id, lease_id, error_type)))

    async def claim_execution(
        self,
        event_id: UUID,
        *,
        lease_seconds: int,
    ) -> OutboxClaim | None:
        self.events.append(("claim", (event_id, lease_seconds)))
        return self.claim

    async def heartbeat(
        self,
        event_id: UUID,
        lease_id: UUID,
        *,
        lease_seconds: int,
    ) -> bool:
        self.events.append(("heartbeat", (event_id, lease_id, lease_seconds)))
        self.heartbeat_called.set()
        return self.heartbeat_result

    async def complete(self, event_id: UUID, lease_id: UUID) -> None:
        self.events.append(("complete", (event_id, lease_id)))

    async def defer_execution(
        self,
        event_id: UUID,
        lease_id: UUID,
        next_attempt_at: datetime,
        *,
        reason: str = "MarketWindowDeferred",
    ) -> None:
        self.events.append(("deferred", (event_id, lease_id, next_attempt_at, reason)))

    async def fail_execution(
        self,
        event_id: UUID,
        lease_id: UUID,
        error_type: str,
    ) -> None:
        self.events.append(("execution_failed", (event_id, lease_id, error_type)))


class FakePublisher:
    def __init__(self, failing: set[UUID] | None = None) -> None:
        self.failing = failing or set()
        self.published: list[UUID] = []

    async def publish(self, event: OutboxLease) -> None:
        if event.event_id in self.failing:
            raise ConnectionError("broker unavailable")
        self.published.append(event.event_id)


def lease(event_id: UUID | None = None) -> OutboxLease:
    return OutboxLease(
        event_id or uuid4(),
        uuid4(),
        "batch.ready",
        "app.tasks.send.process_batch",
        "realtime",
        ("BATCH-1",),
        1,
    )


@pytest.mark.asyncio
async def test_dispatcher_records_publish_success_and_broker_failure() -> None:
    good = lease()
    bad = lease()
    repository = FakeRepository([good, bad])
    publisher = FakePublisher({bad.event_id})

    assert await OutboxDispatcher(repository, publisher).dispatch_once() == 1
    assert publisher.published == [good.event_id]
    assert ("published", (good.event_id, good.lease_id)) in repository.events
    assert (
        "publish_failed",
        (bad.event_id, bad.lease_id, "ConnectionError"),
    ) in repository.events


@pytest.mark.asyncio
async def test_duplicate_delivery_without_execution_claim_has_no_effect() -> None:
    repository = FakeRepository()
    called = False

    async def effect(_: OutboxClaim) -> int:
        nonlocal called
        called = True
        return 1

    result = await OutboxExecutor(repository).run(
        uuid4(),
        expected_type="batch.ready",
        effect=effect,
    )

    assert result == 0
    assert called is False


@pytest.mark.asyncio
async def test_execution_failure_is_persisted_by_safe_exception_type() -> None:
    repository = FakeRepository()
    repository.claim = OutboxClaim(uuid4(), uuid4(), "batch.ready", ("BATCH-1",))

    async def effect(_: OutboxClaim) -> int:
        raise TimeoutError("may contain sensitive details")

    with pytest.raises(TimeoutError):
        await OutboxExecutor(repository).run(
            repository.claim.event_id,
            expected_type="batch.ready",
            effect=effect,
        )

    assert (
        "execution_failed",
        (
            repository.claim.event_id,
            repository.claim.lease_id,
            "TimeoutError",
        ),
    ) in repository.events


async def immediate_first_heartbeat(
    awaitable: Awaitable[bool],
    **options: float,
) -> bool:
    global WAIT_FOR_CALLS
    assert options["timeout"] > 0
    WAIT_FOR_CALLS += 1
    if WAIT_FOR_CALLS == 1:
        close = getattr(awaitable, "close", None)
        if callable(close):
            close()
        raise TimeoutError
    return await awaitable


@pytest.mark.asyncio
async def test_long_execution_renews_lease_before_completing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    global WAIT_FOR_CALLS
    repository = FakeRepository()
    repository.claim = OutboxClaim(uuid4(), uuid4(), "batch.ready", ("BATCH-1",))
    WAIT_FOR_CALLS = 0
    monkeypatch.setattr(asyncio, "wait_for", immediate_first_heartbeat)

    async def effect(_: OutboxClaim) -> int:
        await repository.heartbeat_called.wait()
        return 1

    assert (
        await OutboxExecutor(repository, lease_seconds=15).run(
            repository.claim.event_id,
            expected_type="batch.ready",
            effect=effect,
        )
        == 1
    )
    assert any(event[0] == "heartbeat" for event in repository.events)
    assert any(event[0] == "complete" for event in repository.events)


@pytest.mark.asyncio
async def test_lost_heartbeat_fencing_prevents_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    global WAIT_FOR_CALLS
    repository = FakeRepository()
    repository.claim = OutboxClaim(uuid4(), uuid4(), "batch.ready", ("BATCH-1",))
    repository.heartbeat_result = False
    WAIT_FOR_CALLS = 0
    monkeypatch.setattr(asyncio, "wait_for", immediate_first_heartbeat)

    async def effect(_: OutboxClaim) -> int:
        await repository.heartbeat_called.wait()
        return 1

    with pytest.raises(OutboxLeaseLost):
        await OutboxExecutor(repository, lease_seconds=15).run(
            repository.claim.event_id,
            expected_type="batch.ready",
            effect=effect,
        )
    assert not any(event[0] == "complete" for event in repository.events)
    assert not any(event[0] == "execution_failed" for event in repository.events)


@pytest.mark.asyncio
async def test_celery_publisher_fixes_task_id_to_outbox_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[dict[str, object]] = []

    def send_task(task_name: str, **values: object) -> None:
        sent.append({"task_name": task_name, **values})

    monkeypatch.setattr(celery_app, "send_task", send_task)
    event = lease()

    await CeleryOutboxPublisher().publish(event)

    assert sent == [
        {
            "task_name": "app.tasks.send.process_batch",
            "args": ["BATCH-1", str(event.event_id)],
            "queue": "realtime",
            "task_id": str(event.event_id),
            "headers": {"correlation_id": str(event.event_id)},
            "ignore_result": True,
        }
    ]


@pytest.mark.asyncio
async def test_list_events_sql_filters_state_dead_first_and_hides_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    moment = datetime(2026, 7, 12, 8, 0, tzinfo=UTC)
    connection = FakeConnection(
        [
            FakeResult(scalar=1),
            FakeResult(
                rows=[
                    {
                        "id": "c0a80101-0000-4000-8000-000000000134",
                        "event_type": "usage.release",
                        "aggregate_type": "usage_reservation",
                        "aggregate_id": "c0a80101-0000-4000-8000-000000000134",
                        "task_name": "app.tasks.outbox.release_usage",
                        "queue": "realtime",
                        "state": "dead",
                        "attempts": 12,
                        "max_attempts": 12,
                        "failure_count": 3,
                        "last_error": "BrokerTimeout",
                        "next_attempt_at": moment,
                        "created_at": moment,
                        "updated_at": moment,
                    }
                ]
            ),
        ]
    )
    monkeypatch.setattr(
        sql_repository_module,
        "database_engine",
        lambda _database_url: FakeEngine(connection),
    )
    settings = type("SettingsStub", (), {"database_url": "postgresql+asyncpg://test"})()
    repository = SqlOutboxRepository(settings)

    page = await repository.list_events("dead", 2, 20)

    assert page.total == 1 and page.page == 2 and page.page_size == 20
    item = page.items[0]
    assert item.id == UUID("c0a80101-0000-4000-8000-000000000134")
    assert item.state == "dead" and item.last_error == "BrokerTimeout"
    assert item.attempts == 12 and item.max_attempts == 12
    count_sql, count_params = connection.calls[0]
    rows_sql, rows_params = connection.calls[1]
    assert "count(*)" in count_sql
    assert "CAST(:state AS varchar(16))" in count_sql
    for sql in (count_sql, rows_sql):
        assert "args" not in sql
        assert "dedup_key" not in sql
        assert "correlation_id" not in sql
    assert "(state='dead') DESC" in rows_sql
    assert "updated_at DESC" in rows_sql
    expected_params = {"state": "dead", "limit": 20, "offset": 20}
    assert count_params == expected_params
    assert rows_params == expected_params


@pytest.mark.asyncio
async def test_list_events_rejects_invalid_page() -> None:
    settings = type("SettingsStub", (), {"database_url": "postgresql+asyncpg://test"})()
    repository = SqlOutboxRepository(settings)
    with pytest.raises(ValueError, match="invalid outbox event page"):
        await repository.list_events(None, 0, 20)
    with pytest.raises(ValueError, match="invalid outbox event page"):
        await repository.list_events(None, 1, 101)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("aggregate_type", "aggregate_id", "expected_batch_no"),
    [
        ("sms_batch", "0000000000000000000a12345678901b", "0000000000000000000a12345678901b"),
        ("sms_batch", "BATCH-1", None),
        ("usage_reservation", "c0a80101-0000-4000-8000-a12345678901", None),
    ],
)
async def test_retry_dead_audit_references_batch_no_without_aggregate_id(
    monkeypatch: pytest.MonkeyPatch,
    aggregate_type: str,
    aggregate_id: str,
    expected_batch_no: str | None,
) -> None:
    """聚合主键含手机号外形片段时审计不得重复写入；批次只以顶层 batch_no 引用。"""

    connection = FakeConnection(
        [
            FakeResult(
                rows=[{"aggregate_type": aggregate_type, "aggregate_id": aggregate_id}]
            ),
            FakeResult(),
        ]
    )
    monkeypatch.setattr(
        sql_repository_module,
        "database_engine",
        lambda _database_url: FakeEngine(connection),
    )
    settings = type("SettingsStub", (), {"database_url": "postgresql+asyncpg://test"})()
    repository = SqlOutboxRepository(settings)
    principal = SecurityPrincipal(11, 101, "admin-a", "平台部", "admin")

    assert await repository.retry_dead(
        UUID("c0a80101-0000-4000-8000-000000000135"),
        principal=principal,
    )

    audit_sql, audit_params = connection.calls[1]
    assert "'outbox_retry','outbox_event'" in audit_sql
    expected: dict[str, object] = {
        "actor_account_id": 11,
        "actor_identity_id": 101,
        "aggregate_type": aggregate_type,
    }
    if expected_batch_no is not None:
        expected["batch_no"] = expected_batch_no
    assert json.loads(audit_params["after"]) == expected
    assert "aggregate_id" not in audit_params


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expected_type", "raw_reason", "expected_reason"),
    [
        ("chunk.ready", "MarketWindowDeferred", "MarketWindowDeferred"),
        ("import.ready", "BulkAdmissionDeferred", "BulkAdmissionDeferred"),
        ("import.ready", "13800138000 unsafe", "OutboxError"),
    ],
)
async def test_executor_defers_chunk_and_import_events_with_sanitized_reason(
    expected_type: str,
    raw_reason: str,
    expected_reason: str,
) -> None:
    moment = datetime(2026, 7, 12, 8, 5, tzinfo=UTC)
    repository = FakeRepository()
    claim = OutboxClaim(uuid4(), uuid4(), expected_type, ("ref-1",))
    repository.claim = claim

    async def effect(_: OutboxClaim) -> int:
        raise OutboxDeferred(moment, reason=raw_reason)

    assert (
        await OutboxExecutor(repository).run(
            claim.event_id,
            expected_type=expected_type,
            effect=effect,
        )
        == 0
    )
    assert (
        "deferred",
        (claim.event_id, claim.lease_id, moment, expected_reason),
    ) in repository.events
    assert not any(event[0] == "complete" for event in repository.events)


@pytest.mark.asyncio
async def test_defer_execution_sql_allows_chunk_and_import_without_violating_capacity_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    moment = datetime(2026, 7, 12, 8, 5, tzinfo=UTC)
    connection = FakeConnection([FakeResult(rowcount=1)])
    monkeypatch.setattr(
        sql_repository_module,
        "database_engine",
        lambda _database_url: FakeEngine(connection),
    )
    settings = type("SettingsStub", (), {"database_url": "postgresql+asyncpg://test"})()
    repository = SqlOutboxRepository(settings)
    event_id = uuid4()
    lease_id = uuid4()

    await repository.defer_execution(
        event_id,
        lease_id,
        moment,
        reason="BulkAdmissionDeferred",
    )

    sql, params = connection.calls[0]
    assert "event_type IN ('chunk.ready','import.ready')" in sql
    assert "WHEN event_type='chunk.ready' AND :reason='MarketWindowDeferred'" in sql
    assert "last_error=:reason" in sql
    assert params == {
        "event_id": event_id,
        "lease_id": lease_id,
        "next_attempt_at": moment,
        "reason": "BulkAdmissionDeferred",
    }


def test_outbox_contract_accepts_callback_authority_busy_with_phone_shaped_ids() -> None:
    from pathlib import Path

    lease_id = UUID("13800138-000a-4000-8000-a13800138000")
    task_id = 13_800_138_000
    spec = OutboxEventSpec(
        event_type="callback.ready",
        aggregate_type="callback_task",
        aggregate_id=str(task_id),
        task_name="app.tasks.deliver_callback",
        queue="callback",
        args=(task_id,),
        dedup_key=f"callback:{task_id}:authority-busy:{lease_id}",
    )
    validate_spec(spec)
    validate_spec(
        replace(
            spec,
            aggregate_id="7",
            args=(7,),
            dedup_key=f"callback:7:authority-busy:{lease_id}",
        )
    )

    schema_text = (Path(__file__).parents[2] / "schema.sql").read_text(encoding="utf-8")
    assert (
        "callback[:][1-9][0-9]*[:]authority-busy[:]"
        "[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}|"
    ) in schema_text

    for bad_spec in (
        replace(spec, dedup_key="callback:0:authority-busy:" + str(lease_id)),
        replace(spec, dedup_key=f"callback:{task_id}:authority-busy:13800138000"),
        replace(spec, dedup_key="random:13800138000"),
        replace(spec, args=("13800138000",)),
    ):
        with pytest.raises(ValueError):
            validate_spec(bad_spec)


@pytest.mark.asyncio
async def test_complete_is_idempotent_when_already_completed_and_fails_otherwise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = type("SettingsStub", (), {"database_url": "postgresql+asyncpg://test"})()
    event_id = uuid4()
    lease_id = uuid4()

    already_completed = FakeConnection(
        [
            FakeResult(rowcount=0),
            FakeResult(scalar="completed"),
        ]
    )
    monkeypatch.setattr(
        sql_repository_module,
        "database_engine",
        lambda _database_url: FakeEngine(already_completed),
    )
    await SqlOutboxRepository(settings).complete(event_id, lease_id)
    assert len(already_completed.calls) == 2

    stolen_lease = FakeConnection(
        [
            FakeResult(rowcount=0),
            FakeResult(scalar="processing"),
        ]
    )
    monkeypatch.setattr(
        sql_repository_module,
        "database_engine",
        lambda _database_url: FakeEngine(stolen_lease),
    )
    with pytest.raises(OutboxLeaseLost):
        await SqlOutboxRepository(settings).complete(event_id, lease_id)
