from __future__ import annotations

import inspect
import os
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest

import app.tasks.imports as imports_module
from app.services.import_repository import SqlImportRepository
from app.services.imports import RemovedPhone
from app.tasks import TRANSIENT_TASK_ERRORS, celery_app, register_task_modules
from app.tasks.imports import ImportSender, dispatch_imports_once, process_import_once
from app.tasks.scheduler import build_beat_schedule


class FakeRepository:
    async def pending_parse_ids(self) -> list[str]:
        return ["import-1", "import-2"]


class FakeSender:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, import_id: str) -> None:
        self.sent.append(import_id)


@pytest.mark.asyncio
async def test_dispatcher_republishes_pending_and_expired_import_leases() -> None:
    sender = FakeSender()

    count = await dispatch_imports_once(
        cast(SqlImportRepository, FakeRepository()),
        cast(ImportSender, sender),
    )

    assert count == 2
    assert sender.sent == ["import-1", "import-2"]


def test_import_tasks_have_crash_recovery_and_bounded_worker_settings() -> None:
    assert celery_app.conf.task_acks_late is True
    assert celery_app.conf.task_reject_on_worker_lost is True
    assert celery_app.conf.worker_prefetch_multiplier == 1
    assert celery_app.conf.worker_max_tasks_per_child == 200
    assert celery_app.conf.worker_max_memory_per_child == 512_000
    assert celery_app.conf.broker_use_ssl is False
    assert celery_app.conf.redis_backend_use_ssl is None
    task = celery_app.tasks["app.tasks.process_import"]
    assert task.soft_time_limit == 120
    assert task.time_limit == 150
    assert build_beat_schedule({})["dispatch-imports"] == {
        "task": "app.tasks.dispatch_imports",
        "schedule": 30,
        "options": {"queue": "bulk"},
    }


def test_production_celery_redis_transport_requires_verified_tls(
    tmp_path: Path,
) -> None:
    ca_file = tmp_path / "redis-ca.pem"
    ldap_ca_file = tmp_path / "ldap-ca.pem"
    broker_secret = tmp_path / "broker"
    auth_secret = tmp_path / "auth"
    control_secret = tmp_path / "control"
    for path, value in (
        (ca_file, "redis-ca"),
        (ldap_ca_file, "ldap-ca"),
        (broker_secret, "broker-pass"),
        (auth_secret, "auth-pass"),
        (control_secret, "control-pass"),
    ):
        path.write_text(value, encoding="utf-8")

    env = os.environ.copy()
    env.update(
        {
            "ENVIRONMENT": "production",
            "SMS_COMPONENT": "worker",
            "REDIS_BROKER_ROLE": "realtime",
            "DEBUG": "0",
            "AUTH_MOCK": "0",
            "VENDOR_MOCK": "0",
            "VENDOR_BASE_URL": "https://vendor.example.test",
                "REDIS_HA_MODE": "managed",
                "REDIS_BROKER_HOST": "broker.redis.example",
                "REDIS_AUTH_HOST": "auth.redis.example",
                "REDIS_CONTROL_HOST": "control.redis.example",
                "REDIS_CA_CERTS_FILE": str(ca_file),
            "LDAP_CA_CERTS_FILE": str(ldap_ca_file),
            "REDIS_BROKER_PASSWORD_FILE": str(broker_secret),
            "REDIS_AUTH_PASSWORD_FILE": str(auth_secret),
            "REDIS_CONTROL_PASSWORD_FILE": str(control_secret),
            "TRUSTED_HOSTS": "sms.example.test",
        }
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import ssl; from app.tasks import celery_app; "
                "expected={'ssl_ca_certs':r'"
                + str(ca_file)
                + "','ssl_cert_reqs':ssl.CERT_REQUIRED,'ssl_check_hostname':True}; "
                "assert celery_app.conf.broker_use_ssl == expected; "
                "assert celery_app.conf.redis_backend_use_ssl == expected"
            ),
        ],
        check=False,
        capture_output=True,
        cwd=Path(__file__).parents[1],
        env=env,
        text=True,
        timeout=15,
    )

    assert result.returncode == 0, result.stderr


def test_background_tasks_retry_only_transient_failures_with_hard_bounds() -> None:
    register_task_modules()

    expected_limits = {
        "app.tasks.process_import": (120, 150),
        "app.tasks.dispatch_imports": (120, 150),
        "app.tasks.anomaly_scan": (120, 150),
        "app.tasks.dispatch_exports": (120, 150),
        "app.tasks.cleanup_exports": (300, 360),
        "app.tasks.housekeeping": (900, 960),
    }
    for name, (soft_limit, hard_limit) in expected_limits.items():
        task = celery_app.tasks[name]
        assert task.autoretry_for == TRANSIENT_TASK_ERRORS
        assert task.retry_backoff is True
        assert task.retry_backoff_max == 300
        assert task.retry_jitter is True
        assert task.max_retries == 3
        assert task.soft_time_limit == soft_limit
        assert task.time_limit == hard_limit

    from sqlalchemy.exc import ProgrammingError

    assert ProgrammingError not in TRANSIENT_TASK_ERRORS


@pytest.mark.asyncio
async def test_process_import_streams_chunks_and_cleans_encrypted_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import_id = uuid4()
    lease_id = uuid4()
    claim = SimpleNamespace(
        import_id=import_id,
        lease_id=lease_id,
        source_file="source.enc",
        source_size=64,
        filename="phones.csv",
    )
    accepted_phone = SimpleNamespace(
        phone_hmac="a" * 64,
        phone_mask="138****8000",
        source_row=1,
    )
    blocked_phone = SimpleNamespace(
        phone_hmac="b" * 64,
        phone_mask="139****9000",
        source_row=2,
    )
    parse_chunk = SimpleNamespace(
        candidates_by_active={
            accepted_phone.phone_hmac: {"a" * 64},
            blocked_phone.phone_hmac: {"b" * 64},
        },
        valid=(accepted_phone, blocked_phone),
        removed=(RemovedPhone("137****7000", 3, "invalid"),),
    )

    class Repository:
        def __init__(self) -> None:
            self.appended: list[tuple[Any, ...]] = []
            self.finished: dict[str, Any] | None = None
            self.cleared = False

        async def claim_parse(self, requested: str) -> Any:
            assert requested == str(import_id)
            return claim

        async def append_parse_batch(
            self,
            actual_claim: Any,
            phones: tuple[Any, ...],
        ) -> bool:
            assert actual_claim is claim
            self.appended.append(phones)
            return True

        async def finish_parse(self, actual_claim: Any, **values: Any) -> bool:
            assert actual_claim is claim
            self.finished = values
            return True

        async def clear_source(self, actual_claim: Any) -> None:
            assert actual_claim is claim
            self.cleared = True

    class Redis:
        def __init__(self) -> None:
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    class Codec:
        def __init__(self) -> None:
            self.removed: list[str] = []

        def decrypt_to_memory(self, *args: Any, **kwargs: Any) -> BytesIO:
            return BytesIO(b"encrypted-test-source")

        def remove(self, name: str) -> None:
            self.removed.append(name)

    class Parser:
        def __init__(self) -> None:
            self.blacklist = self

        def iter_chunks(self, *args: Any, **kwargs: Any) -> Any:
            return iter((parse_chunk,))

        async def matches(self, candidates: set[str]) -> set[str]:
            assert candidates == {"a" * 64, "b" * 64}
            return {"b" * 64}

    repository = Repository()
    redis = Redis()
    codec = Codec()
    parser = Parser()
    settings = SimpleNamespace(
        redis_control_url="redis://synthetic",
        import_storage_dir=tmp_path,
    )

    async def immediate(function: Any, *args: Any, **kwargs: Any) -> Any:
        kwargs.pop("timeout_s", None)
        result = function(*args, **kwargs)
        return await result if inspect.isawaitable(result) else result

    monkeypatch.setattr(imports_module, "get_settings", lambda: settings)
    monkeypatch.setattr(imports_module, "SqlImportRepository", lambda _settings: repository)
    monkeypatch.setattr(
        imports_module.CryptoService,
        "from_settings",
        lambda _settings: object(),
    )
    async def load_policy() -> object:
        return object()

    monkeypatch.setattr(
        imports_module,
        "SqlRuntimePolicyLoader",
        lambda *_args, **_kwargs: SimpleNamespace(load=load_policy),
    )
    monkeypatch.setattr(
        imports_module.ImportLimits,
        "from_policy",
        lambda _policy: SimpleNamespace(max_bytes=1024),
    )
    monkeypatch.setattr(imports_module, "ImportFileCodec", lambda *_args: codec)
    monkeypatch.setattr(imports_module.Redis, "from_url", lambda *_args, **_kwargs: redis)
    monkeypatch.setattr(imports_module, "ImportParser", lambda *_args, **_kwargs: parser)
    monkeypatch.setattr(imports_module, "run_bounded", immediate)

    assert await process_import_once(str(import_id)) == 1
    assert repository.appended == [(accepted_phone,)]
    assert repository.finished == {
        "valid": 1,
        "invalid": 1,
        "duplicate": 0,
        "blacklisted": 1,
        "invalid_file": f"removed-{import_id}-{lease_id}.csv",
    }
    assert repository.cleared
    assert codec.removed == ["source.enc"]
    assert redis.closed
    removed_file = tmp_path / f"removed-{import_id}-{lease_id}.csv"
    removed_text = removed_file.read_text(encoding="utf-8")
    assert "138****8000" not in removed_text
    assert "139****9000" in removed_text
    assert "137****7000" in removed_text


@pytest.mark.asyncio
async def test_import_outbox_defers_across_sustained_bulk_slot_contention_without_dead_letter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta

    from app.core import bulk_admission
    from app.services import outbox_repository as outbox_repo_module
    from app.services.outbox import OutboxClaim, OutboxDispatcher, OutboxLease

    import_id = str(uuid4())
    event_id = uuid4()
    now = datetime(2026, 9, 10, 8, 0, tzinfo=UTC)
    state: dict[str, Any] = {
        "state": "pending",
        "attempts": 0,
        "max_attempts": 3,
        "failure_count": 0,
        "last_error": None,
        "lease_id": None,
        "next_attempt_at": now,
    }
    slot_busy = True
    parsed_calls: list[tuple[str, bool]] = []

    class FakeOutboxRepo:
        async def lease_due(self, *, limit: int, lease_seconds: int) -> list[OutboxLease]:
            if state["state"] == "pending" and state["attempts"] >= state["max_attempts"]:
                state["state"] = "dead"
                return []
            if state["state"] != "pending" or state["next_attempt_at"] > now:
                return []
            lease_id = uuid4()
            state["state"] = "leased"
            state["attempts"] += 1
            state["lease_id"] = lease_id
            return [
                OutboxLease(
                    event_id,
                    lease_id,
                    "import.ready",
                    "app.tasks.process_import",
                    "bulk",
                    (import_id,),
                    state["attempts"],
                )
            ]

        async def mark_published(self, eid: Any, lid: Any) -> None:
            assert eid == event_id and lid == state["lease_id"]
            state["state"] = "published"

        async def mark_publish_failed(self, *_args: object) -> None:
            raise AssertionError("publish should succeed")

        async def claim_execution(self, eid: Any, *, lease_seconds: int) -> OutboxClaim | None:
            assert eid == event_id
            if state["state"] not in {"leased", "published"}:
                return None
            lease_id = uuid4()
            state["state"] = "processing"
            state["lease_id"] = lease_id
            return OutboxClaim(event_id, lease_id, "import.ready", (import_id,))

        async def heartbeat(self, *_args: object, **_kwargs: object) -> bool:
            return True

        async def defer_execution(
            self,
            eid: Any,
            lid: Any,
            next_attempt_at: datetime,
            *,
            reason: str = "MarketWindowDeferred",
        ) -> None:
            assert eid == event_id and lid == state["lease_id"]
            assert state["state"] == "processing"
            state["state"] = "pending"
            state["attempts"] = max(0, state["attempts"] - 1)
            state["next_attempt_at"] = next_attempt_at
            state["last_error"] = reason
            state["lease_id"] = None

        async def fail_execution(self, *_args: object) -> None:
            state["failure_count"] += 1
            state["state"] = (
                "dead" if state["attempts"] >= state["max_attempts"] else "pending"
            )

        async def complete(self, eid: Any, lid: Any) -> None:
            assert eid == event_id and lid == state["lease_id"]
            state["state"] = "completed"
            state["last_error"] = None
            state["lease_id"] = None

    class Lease:
        def __init__(self) -> None:
            self.acquired = False

        async def try_acquire(self) -> bool:
            if slot_busy:
                return False
            self.acquired = True
            return True

        async def release(self) -> None:
            self.acquired = False

    class Publisher:
        async def publish(self, lease: OutboxLease) -> None:
            assert lease.args == (import_id,)

    async def fake_parse(selected_id: str, *, defer_on_contended: bool = False) -> int:
        parsed_calls.append((selected_id, defer_on_contended))
        return 3

    async def noop_heartbeat(*_args: object, **_kwargs: object) -> None:
        return None

    repo = FakeOutboxRepo()
    monkeypatch.setattr(bulk_admission, "SqlBulkTaskLease", Lease)
    monkeypatch.setattr(outbox_repo_module, "SqlOutboxRepository", lambda *_a: repo)
    monkeypatch.setattr(imports_module, "get_settings", lambda: object())
    monkeypatch.setattr(imports_module, "process_import_once", fake_parse)
    monkeypatch.setattr(
        "app.services.runtime_heartbeat.touch_runtime_heartbeat",
        noop_heartbeat,
    )

    dispatcher = OutboxDispatcher(repo, Publisher())
    # 连续繁忙超过 3 分钟（15 轮 * 16s = 240s），绝不耗尽 max_attempts=3 进入 dead。
    for _ in range(15):
        assert await dispatcher.dispatch_once() == 1
        assert state["state"] == "published"
        assert await imports_module._process_import_outbox(import_id, str(event_id)) == 0
        assert state["state"] == "pending"
        assert state["attempts"] == 0
        assert state["failure_count"] == 0
        assert state["last_error"] == "BulkAdmissionDeferred"
        now = state["next_attempt_at"] + timedelta(seconds=1)

    assert parsed_calls == []
    slot_busy = False
    assert await dispatcher.dispatch_once() == 1
    assert await imports_module._process_import_outbox(import_id, str(event_id)) == 3
    assert state["state"] == "completed"
    assert parsed_calls == [(import_id, True)]


@pytest.mark.asyncio
async def test_import_outbox_defers_when_another_worker_holds_active_parse_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.outbox import OutboxDeferred

    import_id = str(uuid4())
    settled = False

    class ContendedRepo:
        async def claim_parse(self, requested: str) -> None:
            assert requested == import_id
            return None

        async def is_parse_settled(self, requested: str) -> bool:
            assert requested == import_id
            return settled

    monkeypatch.setattr(imports_module, "get_settings", lambda: object())
    monkeypatch.setattr(imports_module, "SqlImportRepository", lambda _settings: ContendedRepo())

    with pytest.raises(OutboxDeferred) as deferred:
        await process_import_once(import_id, defer_on_contended=True)
    assert deferred.value.reason == "ImportParseActive"

    # Beat 兜底路径保持无参数返回 0；终态后 Outbox 路径也幂等返回 0。
    assert await process_import_once(import_id, defer_on_contended=False) == 0
    settled = True
    assert await process_import_once(import_id, defer_on_contended=True) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["timeout", "cancel"])
async def test_process_import_defers_temporary_close_until_interrupted_chunk_thread_finishes(
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import asyncio
    from tempfile import SpooledTemporaryFile
    from threading import Event

    from app.core import bounded_executor, bulk_admission
    from app.core.bulk_admission import async_bulk_task_admission, drain_deferred_bulk_cleanups

    import_id = uuid4()
    lease_id = uuid4()
    claim = SimpleNamespace(
        import_id=import_id,
        lease_id=lease_id,
        source_file="source.enc",
        source_size=12,
        filename="phones.csv",
    )
    loop = asyncio.get_running_loop()
    async_thread_started = asyncio.Event()
    thread_started = Event()
    allow_thread_finish = Event()
    thread_read_succeeded: list[bytes] = []

    class TrackedTemp(SpooledTemporaryFile[bytes]):
        def __init__(self) -> None:
            super().__init__(max_size=1024, mode="w+b")
            self.write(b"13800138000\n")
            self.seek(0)
            self.close_calls = 0

        def close(self) -> None:
            self.close_calls += 1
            super().close()

    tracked_temp = TrackedTemp()

    class Repository:
        def __init__(self) -> None:
            self.released = False
            self.failed: str | None = None
            self.cleared = False

        async def claim_parse(self, _requested: str) -> Any:
            return claim

        async def fail_parse(self, actual_claim: Any, error: str) -> bool:
            assert actual_claim is claim
            self.failed = error
            return True

        async def clear_source(self, actual_claim: Any) -> None:
            assert actual_claim is claim
            self.cleared = True

        async def release_parse(self, actual_claim: Any) -> None:
            assert actual_claim is claim
            self.released = True

    class Redis:
        def __init__(self) -> None:
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    class Codec:
        def decrypt_to_memory(self, *_args: Any, **_kwargs: Any) -> TrackedTemp:
            return tracked_temp

        def remove(self, _name: str) -> None:
            return None

    class BlockingChunks:
        def __iter__(self) -> BlockingChunks:
            return self

        def __next__(self) -> Any:
            thread_started.set()
            loop.call_soon_threadsafe(async_thread_started.set)
            assert allow_thread_finish.wait(5)
            tracked_temp.seek(0)
            thread_read_succeeded.append(tracked_temp.read())
            raise StopIteration

    class Parser:
        def __init__(self) -> None:
            self.blacklist = self

        def iter_chunks(self, *_args: Any, **_kwargs: Any) -> BlockingChunks:
            return BlockingChunks()

    executor = bounded_executor.BoundedExecutor(max_workers=1, max_pending=1)
    repository = Repository()
    redis = Redis()
    settings = SimpleNamespace(
        redis_control_url="redis://synthetic",
        import_storage_dir=tmp_path,
    )

    async def fast_timeout_run_bounded(function: Any, *args: Any, **kwargs: Any) -> Any:
        if mode == "timeout" and function is imports_module._next_chunk:
            kwargs["timeout_s"] = 0.02
        return await bounded_executor.run_bounded(function, *args, **kwargs)

    async def load_policy() -> object:
        return object()

    lease_events: list[str] = []

    class FakeBulkLease:
        async def try_acquire(self) -> bool:
            lease_events.append("acquired")
            return True

        async def release(self) -> None:
            lease_events.append("released")

    monkeypatch.setattr(bulk_admission, "SqlBulkTaskLease", FakeBulkLease)
    monkeypatch.setattr(bounded_executor, "_current_executor", lambda _pool: executor)
    monkeypatch.setattr(imports_module, "get_settings", lambda: settings)
    monkeypatch.setattr(imports_module, "SqlImportRepository", lambda _settings: repository)
    monkeypatch.setattr(
        imports_module.CryptoService,
        "from_settings",
        lambda _settings: object(),
    )
    monkeypatch.setattr(
        imports_module,
        "SqlRuntimePolicyLoader",
        lambda *_args, **_kwargs: SimpleNamespace(load=load_policy),
    )
    monkeypatch.setattr(
        imports_module.ImportLimits,
        "from_policy",
        lambda _policy: SimpleNamespace(max_bytes=1024),
    )
    monkeypatch.setattr(imports_module, "ImportFileCodec", lambda *_args: Codec())
    monkeypatch.setattr(imports_module.Redis, "from_url", lambda *_args, **_kwargs: redis)
    monkeypatch.setattr(imports_module, "ImportParser", lambda *_args, **_kwargs: Parser())
    monkeypatch.setattr(imports_module, "run_bounded", fast_timeout_run_bounded)

    try:
        if mode == "timeout":
            with pytest.raises(TimeoutError):
                async with async_bulk_task_admission():
                    await process_import_once(str(import_id))
            assert repository.released is True
            assert lease_events == ["acquired"]
        else:
            parse_task = asyncio.create_task(process_import_once(str(import_id)))
            await async_thread_started.wait()
            parse_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await parse_task
            assert repository.released is True
        assert thread_started.is_set()
        assert redis.closed is True
        # 后台线程尚未结束前，SpooledTemporaryFile 绝不能提前关闭。
        assert tracked_temp.closed is False
        assert tracked_temp.close_calls == 0

        allow_thread_finish.set()
        await drain_deferred_bulk_cleanups()
        assert thread_read_succeeded == [b"13800138000\n"]
        assert tracked_temp.closed is True
        assert tracked_temp.close_calls == 1
        if mode == "timeout":
            assert lease_events == ["acquired", "released"]
    finally:
        allow_thread_finish.set()
        await drain_deferred_bulk_cleanups()
        executor.close()
