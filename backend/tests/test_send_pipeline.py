from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

import app.services.send_inflight as send_inflight
from app.core.apikey import ApiAppContext
from app.core.auth.accounts import (
    ActorPrincipal,
    ApplicationPrincipal,
    SecurityPrincipal,
    UncertainEffectPrincipal,
)
from app.services.app_ratelimit import ApplicationRateLimitExceeded
from app.services.category import policy_for_category
from app.services.crypto import CryptoService, EncryptionContext, ProtectedPhone
from app.services.idempotency import (
    CLAIM_RELEASE_LUA,
    CLAIM_RENEW_LUA,
    IdempotencyCoordinator,
    IdempotencyFingerprint,
    IdempotencyScope,
)
from app.services.idempotency_lifecycle import IDEMPOTENCY_LIVE_SQL
from app.services.pipeline import (
    AcceptCommitConflict,
    AcceptCommitUnknown,
    AllFiltered,
    BatchResponse,
    IdempotencyConflict,
    InFlightLimitExceeded,
    InFlightQueryUnavailable,
    InvalidContent,
    MarketApiBulkForbidden,
    PipelineConfig,
    SendPipeline,
    SendRequest,
    SensitiveWord,
    StoredBatch,
)
from app.services.send_admission import SendAdmissionRejected
from app.services.send_inflight import (
    ACTIVE_INFLIGHT_STATES,
    OCCUPYING_CHUNK_STATES,
    AcceptCommitResolution,
    InFlightReservation,
    _apply_reservation_delta,
    _load_bound_batch,
    apply_inflight_delta,
    expand_in_flight_for_split,
    materialize_in_flight_reservation,
    release_in_flight_reservation,
    release_unbound_acceptance_reservation,
    reserve_in_flight_chunks,
)
from app.services.usage_ledger.common import UsageProjectionUnavailable, UsageReservation
from app.services.usage_subject import UsageSubject
from tests.support.fake_db import FakeConnection, FakeResult

ADMIN = SecurityPrincipal(1, 10, "admin", "平台部", "admin")
OPERATOR = SecurityPrincipal(2, 20, "operator01", "平台部", "operator")
SYSTEM_RESEND_SUBJECT = UsageSubject(
    kind="system_effect",
    app_id=88,
    dept="平台部",
    category="notice",
    resolution_id=4,
    effect_generation=2,
)


def _claim_owned(current: str | None, token: str) -> bool:
    return current == token or (current or "").startswith(f"{token}:")


def test_idempotency_live_sql_keeps_unknown_and_unfinished_callback() -> None:
    sql = IDEMPOTENCY_LIVE_SQL.casefold()
    assert "expires_at > now()" in sql
    # 只有可解释的结束状态不受保护，覆盖已知 unknown 与未来新增状态。
    assert "c.status not in ('submitted','failed')" in sql
    assert "callback_task" in sql
    assert "t.status not in ('done','dead')" in sql
    assert "phone" not in sql


@pytest.mark.asyncio
async def test_inflight_optional_ids_have_explicit_asyncpg_types() -> None:
    delta_conn = FakeConnection(
        [
            FakeResult(row={"reserved_chunks": 2, "conservation_blocked_at": None}),
            FakeResult(
                row={
                    "id": 11,
                    "generation": 1,
                    "app_id": 7,
                    "state": "materialized",
                    "batch_id": 99,
                    "reserved_chunks": 2,
                    "expired": False,
                }
            ),
            FakeResult(scalar=3),
            FakeResult(scalar=11),
        ]
    )
    changed = await _apply_reservation_delta(
        cast(AsyncConnection, delta_conn),
        operation="split",
        app_id=7,
        delta=1,
        reservation_id=11,
        generation=1,
        expected_states=frozenset({"materialized"}),
        next_state=None,
        next_reserved_chunks=3,
        reason=None,
        materialized_chunks=None,
        limit=10,
        unbound_only=False,
    )
    assert changed is True
    delta_sql, delta_params = delta_conn.calls[-1]
    assert "UPDATE send_inflight_reservation" in delta_sql
    assert "CAST(:next_state AS VARCHAR)" in delta_sql
    assert "CAST(:materialized_chunks AS INTEGER)" in delta_sql
    assert ":next_state IS NOT NULL" not in delta_sql
    assert delta_params == {
        "id": 11,
        "generation": 1,
        "next_state": None,
        "occupancy": 3,
        "materialized_chunks": None,
        "reason": None,
    }

    load_conn = FakeConnection(
        [
            FakeResult(
                row={
                    "id": 99,
                    "batch_no": "b1",
                    "app_id": 7,
                    "biz_id": "biz-1",
                    "send_inflight_reservation_id": 11,
                    "request_hash": "hash-1",
                }
            )
        ]
    )
    bound = await _load_bound_batch(
        cast(AsyncConnection, load_conn),
        reservation_id=11,
        batch_id=None,
    )
    assert bound is not None and bound["batch_no"] == "b1"
    load_sql, load_params = load_conn.calls[0]
    assert "CAST(:batch_id AS BIGINT)" in load_sql
    assert ":batch_id IS NOT NULL" not in load_sql
    assert load_params == {"batch_id": None, "reservation_id": 11}


@pytest.mark.asyncio
async def test_inflight_mutations_use_conservation_primitive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delegated_ops: list[tuple[str, int]] = []
    real_apply = apply_inflight_delta

    async def recording_apply(
        connection: AsyncConnection,
        **kwargs: Any,
    ) -> InFlightReservation | bool:
        delegated_ops.append((str(kwargs["operation"]), int(kwargs["delta"])))
        return await real_apply(connection, **kwargs)

    monkeypatch.setattr(send_inflight, "apply_inflight_delta", recording_apply)

    reserve_conn = FakeConnection(
        [
            FakeResult(),
            FakeResult(row={"reserved_chunks": 0, "conservation_blocked_at": None}),
            FakeResult(scalar=2),
            FakeResult(row={"id": 15, "generation": 1, "reserved_chunks": 2}),
        ]
    )
    reserved = await reserve_in_flight_chunks(
        cast(AsyncConnection, reserve_conn), app_id=7, estimated=2, limit=10
    )
    assert reserved == InFlightReservation(15, 1, 2)

    materialize_conn = FakeConnection(
        [
            FakeResult(
                row={
                    "id": 15,
                    "generation": 1,
                    "app_id": 7,
                    "reserved_chunks": 2,
                    "state": "batch_bound",
                }
            ),
            FakeResult(row={"reserved_chunks": 2, "conservation_blocked_at": None}),
            FakeResult(
                row={
                    "id": 15,
                    "generation": 1,
                    "app_id": 7,
                    "state": "batch_bound",
                    "batch_id": 99,
                    "reserved_chunks": 2,
                    "expired": False,
                }
            ),
            FakeResult(scalar=4),
            FakeResult(scalar=15),
        ]
    )
    await materialize_in_flight_reservation(
        cast(AsyncConnection, materialize_conn), batch_id=99, actual_chunks=4, limit=10
    )

    split_conn = FakeConnection(
        [
            FakeResult(
                row={
                    "id": 15,
                    "generation": 1,
                    "app_id": 7,
                    "reserved_chunks": 4,
                    "materialized_chunks": 4,
                    "state": "materialized",
                }
            ),
            FakeResult(row={"reserved_chunks": 4, "conservation_blocked_at": None}),
            FakeResult(
                row={
                    "id": 15,
                    "generation": 1,
                    "app_id": 7,
                    "state": "materialized",
                    "batch_id": 99,
                    "reserved_chunks": 4,
                    "expired": False,
                }
            ),
            FakeResult(scalar=5),
            FakeResult(scalar=15),
        ]
    )
    assert await expand_in_flight_for_split(
        cast(AsyncConnection, split_conn), batch_id=99, delta=1, limit=10
    )

    release_conn = FakeConnection(
        [
            FakeResult(row={"reserved_chunks": 5, "conservation_blocked_at": None}),
            FakeResult(
                row={
                    "id": 15,
                    "generation": 1,
                    "app_id": 7,
                    "state": "materialized",
                    "batch_id": 99,
                    "reserved_chunks": 5,
                    "expired": False,
                }
            ),
            FakeResult(scalar=0),
            FakeResult(scalar=15),
        ]
    )
    assert await release_in_flight_reservation(
        cast(AsyncConnection, release_conn),
        reservation_id=15,
        generation=1,
        reason="batch-completed",
        app_id=7,
    )

    unbound_conn = FakeConnection(
        [
            FakeResult(row={"reserved_chunks": 2, "conservation_blocked_at": None}),
            FakeResult(
                row={
                    "id": 16,
                    "generation": 1,
                    "app_id": 7,
                    "state": "reserved",
                    "batch_id": None,
                    "reserved_chunks": 2,
                    "expired": False,
                }
            ),
            FakeResult(scalar=0),
            FakeResult(scalar=16),
        ]
    )
    assert await release_unbound_acceptance_reservation(
        cast(AsyncConnection, unbound_conn), reservation_id=16, generation=1, app_id=7
    )

    assert delegated_ops == [
        ("reserve", 2),
        ("materialize", 2),
        ("split", 1),
        ("release", 0),
        ("release", 0),
    ]
    assert frozenset({"reserved", "batch_bound", "materialized"}) == ACTIVE_INFLIGHT_STATES
    assert (
        frozenset(
            {
                "pending",
                "submitting",
                "retrying",
                "submitted",
                "uncertain",
                "split_capacity_blocked",
                "failover_pending",
            }
        )
        == OCCUPYING_CHUNK_STATES
    )


@pytest.mark.asyncio
async def test_split_expand_does_not_lock_reservation_before_balance() -> None:
    conn = FakeConnection(
        [
            FakeResult(
                row={
                    "id": 15,
                    "generation": 1,
                    "app_id": 7,
                    "reserved_chunks": 4,
                    "materialized_chunks": 4,
                    "state": "materialized",
                }
            ),
            FakeResult(row={"reserved_chunks": 4, "conservation_blocked_at": None}),
            FakeResult(
                row={
                    "id": 15,
                    "generation": 1,
                    "app_id": 7,
                    "state": "materialized",
                    "batch_id": 99,
                    "reserved_chunks": 4,
                    "expired": False,
                }
            ),
            FakeResult(scalar=6),
            FakeResult(scalar=15),
        ]
    )
    expanded = await expand_in_flight_for_split(
        cast(AsyncConnection, conn), batch_id=99, delta=2, limit=10
    )
    assert expanded is True
    lookup_sql, lookup_params = conn.calls[0]
    assert "FROM send_inflight_reservation" in lookup_sql
    assert "FOR UPDATE" not in lookup_sql
    assert lookup_params == {"batch_id": 99}
    locked_sqls = [sql for sql, _ in conn.calls if "FOR UPDATE" in sql]
    assert len(locked_sqls) == 2
    assert "FROM send_inflight_balance" in locked_sqls[0]
    assert "FROM send_inflight_reservation" in locked_sqls[1]
    assert conn.calls[3][1] == {"app_id": 7, "next_value": 6, "stored": 4}
    assert conn.calls[4][1] == {
        "id": 15,
        "generation": 1,
        "next_state": None,
        "occupancy": 6,
        "materialized_chunks": 6,
        "reason": None,
    }


def crypto() -> CryptoService:
    key = base64.b64encode(b"x" * 32).decode()
    return CryptoService.from_secret_values(key, key)


def rotated_crypto() -> CryptoService:
    first = base64.b64encode(b"x" * 32).decode()
    second = base64.b64encode(b"y" * 32).decode()
    ring = json.dumps({"active_version": 2, "keys": {"1": first, "2": second}})
    return CryptoService.from_secret_values(ring, ring)


class FakeIdempotency:
    def __init__(
        self,
        existing: str | None = None,
        *,
        stored_request_hash: str | None = None,
        stored_key_version: int = 1,
    ) -> None:
        self.existing = existing
        self.stored_request_hash = stored_request_hash
        self.stored_key_version = stored_key_version
        self.remembered: list[tuple[IdempotencyScope, str, str]] = []
        self.released: list[str] = []
        self.lookup_calls: list[tuple[IdempotencyScope, str]] = []
        self.inspect_view: Any = None

    async def lookup(self, scope: IdempotencyScope, biz_id: str) -> str | None:
        self.lookup_calls.append((scope, biz_id))
        return self.existing

    async def request_fingerprint(
        self, scope: IdempotencyScope, biz_id: str
    ) -> IdempotencyFingerprint | None:
        if self.stored_request_hash is None:
            return None
        return IdempotencyFingerprint(self.stored_request_hash, self.stored_key_version)

    def claim_key(self, scope: IdempotencyScope, biz_id: str) -> str:
        return f"idem:claim:{scope.key}:{biz_id}"

    def frequency_result_key(self, scope: IdempotencyScope, biz_id: str) -> str:
        return f"idem:freq:{scope.key}:{biz_id}"

    def quota_result_key(self, scope: IdempotencyScope, biz_id: str, date_key: str) -> str:
        return f"idem:quota:{scope.key}:{biz_id}:{date_key}"

    async def remember(self, scope: IdempotencyScope, biz_id: str, batch_no: str) -> None:
        self.remembered.append((scope, biz_id, batch_no))

    async def inspect(self, scope: IdempotencyScope, biz_id: str) -> Any:
        return self.inspect_view

    async def claim(self, scope: IdempotencyScope, biz_id: str, **_kwargs: object) -> str | None:
        return "claim-token"

    async def wait(self, scope: IdempotencyScope, biz_id: str) -> str | None:
        return self.existing

    async def release(self, scope: IdempotencyScope, biz_id: str, token: str) -> None:
        self.released.append(token)

    async def renew(self, scope: IdempotencyScope, biz_id: str, token: str) -> bool:
        return True

    async def heartbeat(
        self,
        scope: IdempotencyScope,
        biz_id: str,
        token: str,
        lost: asyncio.Event,
    ) -> None:
        await asyncio.Event().wait()


class FakeStore:
    def __init__(self) -> None:
        self.commands: list[Any] = []
        self.unbound_releases: list[tuple[int, int, int]] = []
        self.sensitive_hits_result: list[str] = []
        self.sensitive_audits: list[tuple[ActorPrincipal, int]] = []
        self.response = BatchResponse(
            "existing",
            True,
            1,
            0,
            0,
            0,
            1,
            1,
            "queued",
            None,
            None,
        )

    async def response_for(self, batch_no: str) -> BatchResponse:
        return self.response

    async def blacklisted(self, phone_hmacs: set[str]) -> set[str]:
        return set()

    async def sensitive_hits(self, content: str) -> list[str]:
        return self.sensitive_hits_result

    async def audit_sensitive_hit(self, principal: ActorPrincipal, hit_count: int) -> None:
        self.sensitive_audits.append((principal, hit_count))

    async def save(self, command: Any) -> StoredBatch:
        self.commands.append(command)
        return StoredBatch("new-batch", False)

    async def reserve_in_flight_chunks(
        self, app_id: int, estimated: int, limit: int,
    ) -> InFlightReservation:
        if estimated > limit:
            raise InFlightLimitExceeded("应用在途分片已达上限")
        return InFlightReservation(id=1, generation=1, estimated_chunks=estimated)

    async def release_in_flight_reservation(
        self, reservation_id: int, generation: int, reason: str,
    ) -> bool:
        return True

    async def release_unbound_acceptance_reservation(
        self, reservation_id: int, generation: int, app_id: int
    ) -> bool:
        self.unbound_releases.append((reservation_id, generation, app_id))
        return True

    async def resolve_ambiguous_acceptance_commit(self, **_kwargs: object) -> object:
        return AcceptCommitResolution("UNKNOWN")


class FailingStore(FakeStore):
    async def save(self, command: Any) -> StoredBatch:
        raise RuntimeError("database unavailable")

    async def resolve_ambiguous_acceptance_commit(self, **_kwargs: object) -> object:
        return AcceptCommitResolution("UNBOUND")


class IdempotentStore(FakeStore):
    async def save(self, command: Any) -> StoredBatch:
        self.commands.append(command)
        return StoredBatch("existing", True)


class BlockAllStore(FakeStore):
    async def blacklisted(self, phone_hmacs: set[str]) -> set[str]:
        return phone_hmacs


class HistoricalBlacklistStore(FakeStore):
    def __init__(self, blocked: str) -> None:
        super().__init__()
        self.blocked = blocked
        self.seen: set[str] = set()

    async def blacklisted(self, phone_hmacs: set[str]) -> set[str]:
        self.seen = phone_hmacs
        return {self.blocked} & phone_hmacs


class FakePublisher:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    async def enqueue(self, batch_no: str, queue: str) -> None:
        self.events.append((batch_no, queue))


class FakeUsageLedger:
    def __init__(self, *, allowed: bool = True, reused: bool = False) -> None:
        self.reservation_id = uuid4()
        self.allowed = allowed
        self.reused = reused
        self.started: list[dict[str, Any]] = []
        self.frequency: list[dict[str, Any]] = []
        self.quota: list[dict[str, Any]] = []
        self.releases: list[tuple[UUID, str]] = []

    async def start_reservation(self, **values: Any) -> UsageReservation:
        self.started.append(values)
        return UsageReservation(self.reservation_id, self.reused)

    async def allow_frequency(
        self,
        reservation_id: UUID,
        category: str,
        **values: Any,
    ) -> bool:
        self.frequency.append({"reservation_id": reservation_id, "category": category, **values})
        return self.allowed

    async def allow_frequency_many(
        self,
        reservation_id: UUID,
        category: str,
        *,
        app_id: int,
        items: Any,
        limits: Any,
        now: Any = None,
    ) -> list[bool]:
        results = []
        for item in items:
            results.append(
                await self.allow_frequency(
                    reservation_id,
                    category,
                    app_id=app_id,
                    phone_hmac=item.phone_hmac,
                    hmac_aliases=dict(item.hmac_aliases),
                    limits=limits,
                    now=now,
                )
            )
        return results

    async def reserve_quota(self, reservation_id: UUID, **values: Any) -> None:
        self.quota.append({"reservation_id": reservation_id, **values})

    async def request_release(self, reservation_id: UUID, *, event_id: str) -> bool:
        self.releases.append((reservation_id, event_id))
        return True

    async def request_unlinked_release(
        self,
        reservation_id: UUID,
        *,
        event_id: str,
    ) -> bool:
        self.releases.append((reservation_id, event_id))
        return True


@pytest.mark.asyncio
async def test_usage_ledger_replaces_redis_counters_and_commits_stable_reference() -> None:
    ledger = FakeUsageLedger()
    store = FakeStore()
    pipeline = SendPipeline(
        store=store,
        idempotency=FakeIdempotency(),
        crypto=rotated_crypto(),
        publisher=FakePublisher(),
        usage_ledger=ledger,
        config=PipelineConfig(),
        clock=lambda: datetime(2026, 7, 26, 8, 30, tzinfo=UTC),
    )

    response = await pipeline.accept(
        ApiAppContext(7, "app", "研发部", frozenset({"verify"}), daily_quota=10),
        SendRequest("verify", ["13800138000"], content="验证码123456"),
    )

    assert response.batch_no == "new-batch"
    assert ledger.frequency[0]["hmac_aliases"].keys() == {1, 2}
    assert ledger.quota[0]["cost"] == 1
    assert store.commands[0].usage_reservation_id == ledger.reservation_id
    assert ledger.releases == []


@pytest.mark.asyncio
async def test_database_save_failure_creates_durable_usage_release_request() -> None:
    ledger = FakeUsageLedger()
    pipeline = SendPipeline(
        store=FailingStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        usage_ledger=ledger,
        config=PipelineConfig(),
    )

    with pytest.raises(RuntimeError, match="database unavailable"):
        await pipeline.accept(
            ApiAppContext(7, "app", "研发部", frozenset({"notice"})),
            SendRequest(
                "notice",
                ["13800138000"],
                content="通知",
                biz_id="orphan-retry",
            ),
        )

    assert ledger.releases == [
        (
            ledger.reservation_id,
            f"usage:{ledger.reservation_id}:acceptance-failed",
        )
    ]


@pytest.mark.asyncio
async def test_database_idempotent_reuse_releases_new_usage_facts_once() -> None:
    ledger = FakeUsageLedger()
    store = IdempotentStore()
    app = ApiAppContext(7, "app", "研发部", frozenset({"notice"}))
    request = SendRequest(
        "notice",
        ["13800138000"],
        content="通知",
        biz_id="idempotent-race",
    )
    policy = policy_for_category(request.category, app.allowed_categories)
    pipeline = SendPipeline(
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        usage_ledger=ledger,
        config=PipelineConfig(),
    )
    pipeline.idempotency = FakeIdempotency(
        stored_request_hash=pipeline._request_hash(request, app, policy, key_version=1),
    )

    result = await pipeline.accept(app, request)

    assert result.idempotent is True
    assert ledger.releases == [
        (
            ledger.reservation_id,
            f"usage:{ledger.reservation_id}:idempotent-reuse",
        )
    ]


@pytest.mark.asyncio
async def test_database_idempotent_reuse_keeps_original_usage_facts() -> None:
    ledger = FakeUsageLedger(reused=True)
    app = ApiAppContext(7, "app", "研发部", frozenset({"notice"}))
    request = SendRequest(
        "notice",
        ["13800138000"],
        content="通知",
        biz_id="idempotent-race",
    )
    policy = policy_for_category(request.category, app.allowed_categories)
    pipeline = SendPipeline(
        store=IdempotentStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        usage_ledger=ledger,
        config=PipelineConfig(),
    )
    pipeline.idempotency = FakeIdempotency(
        stored_request_hash=pipeline._request_hash(request, app, policy, key_version=1),
    )

    result = await pipeline.accept(app, request)

    assert result.idempotent is True
    assert ledger.releases == []


@pytest.mark.asyncio
async def test_reused_usage_reservation_failure_still_requests_release() -> None:
    ledger = FakeUsageLedger(reused=True)
    pipeline = SendPipeline(
        store=FailingStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        usage_ledger=ledger,
        config=PipelineConfig(),
    )

    with pytest.raises(RuntimeError, match="database unavailable"):
        await pipeline.accept(
            ApiAppContext(7, "app", "研发部", frozenset({"notice"})),
            SendRequest(
                "notice",
                ["13800138000"],
                content="通知",
                biz_id="orphan-retry",
            ),
        )

    assert ledger.releases == [
        (
            ledger.reservation_id,
            f"usage:{ledger.reservation_id}:acceptance-failed",
        )
    ]


@pytest.mark.asyncio
async def test_frequency_filtered_request_releases_all_partial_usage_facts() -> None:
    ledger = FakeUsageLedger(allowed=False)
    pipeline = SendPipeline(
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        usage_ledger=ledger,
        config=PipelineConfig(),
    )

    with pytest.raises(AllFiltered):
        await pipeline.accept(
            ApiAppContext(7, "app", "研发部", frozenset({"verify"})),
            SendRequest("verify", ["13800138000"], content="验证码123456"),
        )

    assert ledger.quota == []
    assert ledger.releases[0][1].endswith(":all-filtered")


@pytest.mark.asyncio
async def test_api_accept_limits_once_and_checks_admission_before_and_after_rendering() -> None:
    class RecordingLimiter:
        def __init__(self) -> None:
            self.calls: list[tuple[int, int]] = []

        async def check(self, *, app_id: int, limit_per_minute: int) -> None:
            self.calls.append((app_id, limit_per_minute))

    class RecordingAdmission:
        calls = 0

        async def authorize(self, **kwargs: object) -> None:
            assert kwargs["app_id"] == 7
            self.calls += 1

    admission = RecordingAdmission()
    limiter = RecordingLimiter()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        acceptance_limiter=limiter,  # type: ignore[arg-type]
        admission_guard=admission,
    )
    app = ApiAppContext(
        7,
        "app",
        "平台部",
        frozenset({"notice"}),
        rate_limit_per_min=9,
    )

    await pipeline.accept(
        app,
        SendRequest(
            category="notice",
            mobiles=("13800138000",),
            content="维护通知",
            biz_id="api-admission",
            is_test=True,
        ),
    )

    assert limiter.calls == [(7, 9)]
    # 初次准入与渲染后的成本准入各一次；应用限流只扣一次。
    assert admission.calls == 2


@pytest.mark.asyncio
async def test_idempotency_short_circuits_frequency_quota_and_storage() -> None:
    store = FakeStore()

    class CountingLimiter:
        def __init__(self) -> None:
            self.calls = 0

        async def check(self, **_values: object) -> None:
            self.calls += 1

    app = ApiAppContext(1, "app", "研发部", frozenset({"verify"}))
    request = SendRequest("verify", ["13800138000"], content="验证码123456", biz_id="biz-1")
    policy = policy_for_category(request.category, app.allowed_categories)
    limiter = CountingLimiter()
    ledger = FakeUsageLedger()
    pipeline = SendPipeline(
        usage_ledger=ledger,
        store=store,
        idempotency=FakeIdempotency("existing"),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        acceptance_limiter=limiter,  # type: ignore[arg-type]
    )
    pipeline.idempotency = FakeIdempotency(
        "existing",
        stored_request_hash=pipeline._request_hash(request, app, policy, key_version=1),
    )
    result = await pipeline.accept(app, request)
    assert result.idempotent is True
    assert limiter.calls == 0
    assert ledger.frequency == []
    assert ledger.quota == []
    assert store.commands == []


@pytest.mark.asyncio
async def test_idempotent_replay_skips_send_limiter_when_bucket_full() -> None:
    class SendFullLimiter:
        def __init__(self) -> None:
            self.checks = 0
            self.replays = 0
            self.costs = 0

        async def check(self, **_values: object) -> None:
            self.checks += 1
            raise ApplicationRateLimitExceeded("应用请求频率超限")

        async def check_replay(self, **_values: object) -> None:
            self.replays += 1

        async def consume_send_cost(self, **_values: object) -> None:
            self.costs += 1
            raise AssertionError("幂等重放不得消耗发送成本")

    app = ApiAppContext(1, "app", "研发部", frozenset({"verify"}))
    request = SendRequest("verify", ["13800138000"], content="验证码123456", biz_id="biz-1")
    policy = policy_for_category(request.category, app.allowed_categories)
    limiter = SendFullLimiter()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        acceptance_limiter=limiter,  # type: ignore[arg-type]
    )
    pipeline.idempotency = FakeIdempotency(
        "existing",
        stored_request_hash=pipeline._request_hash(request, app, policy, key_version=1),
    )
    result = await pipeline.accept(app, request)
    assert result.idempotent is True
    assert limiter.checks == 0
    assert limiter.replays == 1
    assert limiter.costs == 0


@pytest.mark.asyncio
async def test_idempotent_replay_skips_send_admission_guard() -> None:
    class RecordingGuard:
        def __init__(self) -> None:
            self.calls = 0

        async def authorize(self, **_values: object) -> None:
            self.calls += 1
            raise AssertionError("幂等重放不得走积压准入")

    app = ApiAppContext(1, "app", "研发部", frozenset({"verify"}))
    request = SendRequest("verify", ["13800138000"], content="验证码123456", biz_id="biz-1")
    policy = policy_for_category(request.category, app.allowed_categories)
    guard = RecordingGuard()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=FakeIdempotency("existing"),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        admission_guard=guard,
    )
    pipeline.idempotency = FakeIdempotency(
        "existing",
        stored_request_hash=pipeline._request_hash(request, app, policy, key_version=1),
    )
    result = await pipeline.accept(app, request)
    assert result.idempotent is True
    assert guard.calls == 0


@pytest.mark.asyncio
async def test_new_send_is_rejected_by_admission_before_request_limiter() -> None:
    class ClosedGuard:
        def __init__(self) -> None:
            self.calls = 0

        async def authorize(self, **values: object) -> None:
            self.calls += 1
            assert values["category"] == "notice"
            raise SendAdmissionRejected("closed", "outbox_backlog", 60)

    class CountingLimiter:
        def __init__(self) -> None:
            self.calls = 0

        async def check(self, **_values: object) -> None:
            self.calls += 1
            raise AssertionError("积压关闭不得再消耗请求限流")

    guard = ClosedGuard()
    limiter = CountingLimiter()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        acceptance_limiter=limiter,  # type: ignore[arg-type]
        admission_guard=guard,
    )
    with pytest.raises(SendAdmissionRejected) as error:
        await pipeline.accept(
            ApiAppContext(1, "app", "研发部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="通知", biz_id="new-1"),
        )
    assert error.value.reason == "outbox_backlog"
    assert guard.calls == 1
    assert limiter.calls == 0


@pytest.mark.asyncio
async def test_accept_reauthorizes_admission_with_rendered_segment_cost() -> None:
    class RecordingGuard:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        async def authorize(self, **values: object) -> None:
            self.calls.append(values)

    guard = RecordingGuard()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        admission_guard=guard,
    )
    long_content = "通知" * 80
    await pipeline.accept(
        ApiAppContext(1, "app", "研发部", frozenset({"notice"})),
        SendRequest("notice", ["13800138000"], content=long_content, biz_id="seg-1"),
    )
    assert len(guard.calls) == 2
    assert all(call["app_id"] == 1 for call in guard.calls)
    assert guard.calls[0]["estimated_segments"] is None
    assert guard.calls[0]["recipient_count"] == 1
    estimated = guard.calls[1]["estimated_segments"]
    assert isinstance(estimated, int) and estimated >= 2
    assert guard.calls[1]["estimated_chunks"] == 1


@pytest.mark.asyncio
async def test_active_claim_with_different_fingerprint_conflicts_before_admission() -> None:
    from app.services.idempotency import IdempotencyClaimView

    class ClosedGuard:
        async def authorize(self, **_values: object) -> None:
            raise AssertionError("指纹冲突不得走新发送准入")

    idem = FakeIdempotency()
    idem.inspect_view = IdempotencyClaimView("owner", "other-fingerprint", 1)
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=idem,
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        admission_guard=ClosedGuard(),
    )
    with pytest.raises(IdempotencyConflict):
        await pipeline.accept(
            ApiAppContext(1, "app", "研发部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="通知", biz_id="same-key"),
        )


@pytest.mark.asyncio
async def test_expired_unlimited_quota_is_rejected_in_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta

    from app.services.pipeline import QuotaExemptionExpired

    monkeypatch.setattr(
        "app.services.pipeline.admission.get_settings",
        lambda: SimpleNamespace(environment="production"),
    )
    store = FakeStore()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    with pytest.raises(QuotaExemptionExpired):
        await pipeline.accept(
            ApiAppContext(
                1,
                "app",
                "研发部",
                frozenset({"notice"}),
                daily_quota=0,
                unlimited_quota_exempt_until=datetime.now(UTC) - timedelta(seconds=1),
            ),
            SendRequest("notice", ["13800138000"], content="通知", biz_id="expired-1"),
        )
    assert store.commands == []


def test_web_channel_skips_expired_unlimited_quota_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta

    monkeypatch.setattr(
        "app.services.pipeline.admission.get_settings",
        lambda: SimpleNamespace(environment="production"),
    )
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    pipeline._enforce_quota_exemption(
        ApiAppContext(
            1,
            "web-resend",
            "web",
            frozenset({"notice"}),
            daily_quota=0,
            unlimited_quota_exempt_until=datetime.now(UTC) - timedelta(seconds=1),
        ),
        SendRequest(
            "notice",
            ["13800138000"],
            content="通知",
            channel="web",
            biz_id="web-expired-1",
        ),
    )


@pytest.mark.asyncio
async def test_unknown_biz_id_still_hits_send_limiter() -> None:
    class SendFullLimiter:
        async def check(self, **_values: object) -> None:
            raise ApplicationRateLimitExceeded("应用请求频率超限")

        async def check_replay(self, **_values: object) -> None:
            raise AssertionError("未知 biz_id 不得走 replay")

    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        acceptance_limiter=SendFullLimiter(),  # type: ignore[arg-type]
    )
    with pytest.raises(ApplicationRateLimitExceeded):
        await pipeline.accept(
            ApiAppContext(1, "app", "研发部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="通知", biz_id="random-id-1"),
        )


@pytest.mark.asyncio
async def test_market_api_bulk_requires_explicit_preauthorization() -> None:
    mobiles = [f"1380013{index:04d}" for index in range(50)]
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(market_approval_threshold=50),
    )
    with pytest.raises(MarketApiBulkForbidden, match="未预授权"):
        await pipeline.accept(
            ApiAppContext(7, "app", "平台部", frozenset({"market"})),
            SendRequest("market", mobiles, content="活动通知回T退订", biz_id="mkt-1"),
        )
    allowed = ApiAppContext(
        7,
        "app",
        "平台部",
        frozenset({"market"}),
        allow_market_api_bulk=True,
    )
    result = await pipeline.accept(
        allowed,
        SendRequest("market", mobiles, content="活动通知回T退订", biz_id="mkt-2"),
    )
    assert result.accepted == 50


@pytest.mark.asyncio
async def test_in_flight_chunk_cap_blocks_new_acceptance() -> None:
    class BusyStore(FakeStore):
        async def reserve_in_flight_chunks(
            self, app_id: int, estimated: int, limit: int,
        ) -> InFlightReservation:
            assert app_id == 7
            raise InFlightLimitExceeded("应用在途分片已达上限")

    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=BusyStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    with pytest.raises(InFlightLimitExceeded):
        await pipeline.accept(
            ApiAppContext(7, "app", "研发部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="通知", biz_id="busy-1"),
        )


@pytest.mark.asyncio
async def test_in_flight_query_failure_fails_closed() -> None:
    class BrokenStore(FakeStore):
        async def reserve_in_flight_chunks(
            self, app_id: int, estimated: int, limit: int,
        ) -> InFlightReservation:
            raise RuntimeError("database unavailable")

    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=BrokenStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    with pytest.raises(InFlightQueryUnavailable):
        await pipeline.accept(
            ApiAppContext(7, "app", "研发部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="通知", biz_id="busy-2"),
        )


@pytest.mark.asyncio
async def test_unbound_inflight_reservation_releases_on_accept_failure() -> None:
    class TrackingStore(FailingStore):
        def __init__(self) -> None:
            super().__init__()
            self.releases: list[tuple[int, int, str]] = []

        async def reserve_in_flight_chunks(
            self, app_id: int, estimated: int, limit: int
        ) -> InFlightReservation:
            assert app_id == 7
            assert estimated == 1
            assert limit >= 1
            return InFlightReservation(id=41, generation=1, estimated_chunks=estimated)

        async def release_in_flight_reservation(
            self, reservation_id: int, generation: int, reason: str
        ) -> bool:
            self.releases.append((reservation_id, generation, reason))
            return True

    store = TrackingStore()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    with pytest.raises(RuntimeError, match="database unavailable"):
        await pipeline.accept(
            ApiAppContext(7, "app", "研发部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="通知", biz_id="inflight-1"),
        )
    assert store.releases == []
    assert store.unbound_releases == [(41, 1, 7)]


class _ReservedFailingStore(FailingStore):
    def __init__(self) -> None:
        super().__init__()
        self.releases: list[tuple[int, int, str]] = []
        self.resolution: AcceptCommitResolution | None = None

    async def reserve_in_flight_chunks(
        self, app_id: int, estimated: int, limit: int
    ) -> InFlightReservation:
        return InFlightReservation(id=41, generation=1, estimated_chunks=estimated)

    async def release_in_flight_reservation(
        self, reservation_id: int, generation: int, reason: str
    ) -> bool:
        self.releases.append((reservation_id, generation, reason))
        return True

    async def resolve_ambiguous_acceptance_commit(self, **_kwargs: object) -> object:
        assert self.resolution is not None
        return self.resolution


@pytest.mark.asyncio
async def test_ambiguous_commit_keeps_bound_inflight_reservation() -> None:
    store = _ReservedFailingStore()
    store.resolution = AcceptCommitResolution(
        "BOUND_TO_EXPECTED_BATCH",
        batch_no="existing",
    )
    app = ApiAppContext(7, "app", "研发部", frozenset({"notice"}))
    request = SendRequest("notice", ["13800138000"], content="通知", biz_id="bound-1")
    policy = policy_for_category(request.category, app.allowed_categories)
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency(
            stored_request_hash="pending",
        ),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    assert isinstance(pipeline.idempotency, FakeIdempotency)
    pipeline.idempotency.stored_request_hash = pipeline._request_hash(
        request, app, policy, key_version=1
    )
    result = await pipeline.accept(app, request)
    assert result.batch_no == "existing"
    assert store.releases == []
    assert store.unbound_releases == []


@pytest.mark.asyncio
async def test_unknown_commit_does_not_release_inflight() -> None:
    store = _ReservedFailingStore()
    store.resolution = AcceptCommitResolution("UNKNOWN")
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    with pytest.raises(AcceptCommitUnknown, match="尚未确认"):
        await pipeline.accept(
            ApiAppContext(7, "app", "研发部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="通知", biz_id="unk-1"),
        )
    assert store.releases == []
    assert store.unbound_releases == []


@pytest.mark.asyncio
async def test_conflicting_bound_commit_does_not_release_inflight() -> None:
    store = _ReservedFailingStore()
    store.resolution = AcceptCommitResolution("BOUND_TO_CONFLICTING_BATCH")
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    with pytest.raises(AcceptCommitConflict, match="不一致"):
        await pipeline.accept(
            ApiAppContext(7, "app", "研发部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="通知", biz_id="conf-1"),
        )
    assert store.releases == []
    assert store.unbound_releases == []


@pytest.mark.asyncio
async def test_unbound_commit_resolution_still_releases_inflight() -> None:
    store = _ReservedFailingStore()
    store.resolution = AcceptCommitResolution("UNBOUND")
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    with pytest.raises(RuntimeError, match="database unavailable"):
        await pipeline.accept(
            ApiAppContext(7, "app", "研发部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="通知", biz_id="unb-1"),
        )
    assert store.releases == []
    assert store.unbound_releases == [(41, 1, 7)]


@pytest.mark.asyncio
async def test_idempotency_same_key_different_hash_conflicts() -> None:
    store = FakeStore()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency("existing", stored_request_hash="other-hash"),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )

    with pytest.raises(IdempotencyConflict, match="不同请求"):
        await pipeline.accept(
            ApiAppContext(1, "app", "研发部", frozenset({"notice"})),
            SendRequest(
                "notice",
                ["13800138000"],
                content="通知",
                biz_id="biz-1",
            ),
        )
    assert store.commands == []


@pytest.mark.asyncio
async def test_retired_fingerprint_key_version_maps_to_conflict_not_param_error() -> None:
    """指纹绑定的 HMAC 版本退役后重试应 409 幂等冲突，不得 400 诱导换 biz_id 重发。"""

    store = FakeStore()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency(
            "existing",
            stored_request_hash="hash-of-retired-version",
            stored_key_version=99,
        ),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )

    with pytest.raises(IdempotencyConflict, match="版本已退役"):
        await pipeline.accept(
            ApiAppContext(1, "app", "研发部", frozenset({"notice"})),
            SendRequest(
                "notice",
                ["13800138000"],
                content="通知",
                biz_id="biz-1",
            ),
        )
    assert store.commands == []


@pytest.mark.asyncio
async def test_web_idempotency_uses_web_scope_and_same_hash_returns_original() -> None:
    app = ApiAppContext(0, "web", "平台部", frozenset({"notice"}))
    request = SendRequest(
        "notice",
        ["13800138000"],
        content="维护通知",
        biz_id="web-biz-1",
        channel="web",
        actor=ADMIN,
    )
    policy = policy_for_category(
        request.category,
        app.allowed_categories,
        notice_blacklist=app.blacklist_check,
    )
    store = FakeStore()
    crypto_service = crypto()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto_service,
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    expected_hash = pipeline._request_hash(request, app, policy, key_version=1)
    idempotency = FakeIdempotency("existing", stored_request_hash=expected_hash)
    pipeline.idempotency = idempotency

    result = await pipeline.accept(app, request)

    assert result.idempotent is True
    assert idempotency.lookup_calls == [(IdempotencyScope("account", "1:10"), "web-biz-1")]
    assert store.commands == []


@pytest.mark.asyncio
async def test_web_idempotency_isolates_different_accounts_with_same_biz_id() -> None:
    store = FakeStore()
    idempotency = FakeIdempotency()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=idempotency,
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    app = ApiAppContext(0, "web", "平台部", frozenset({"notice"}))
    other = SecurityPrincipal(2, 20, "operator01", "平台部", "operator")

    first = await pipeline.accept(
        app,
        SendRequest(
            "notice",
            ["13800138000"],
            content="维护通知",
            biz_id="shared-biz",
            channel="web",
            actor=ADMIN,
        ),
    )
    second = await pipeline.accept(
        app,
        SendRequest(
            "notice",
            ["13800138000"],
            content="维护通知",
            biz_id="shared-biz",
            channel="web",
            actor=other,
        ),
    )

    assert first.idempotent is False and second.idempotent is False
    assert store.commands[0].scope_id != store.commands[1].scope_id
    assert {item[0] for item in idempotency.remembered} == {
        IdempotencyScope("account", "1:10"),
        IdempotencyScope("account", "2:20"),
    }
    assert len(store.commands) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("instant", ["0001-01-01T00:00:00+08:00", "9999-12-31T23:59:59-08:00"])
async def test_unrepresentable_schedule_fails_before_idempotency_claim(instant: str) -> None:
    ledger = FakeUsageLedger()
    pipeline = SendPipeline(
        usage_ledger=ledger,
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    app = ApiAppContext(1, "app", "研发部", frozenset({"notice"}))
    with pytest.raises(ValueError, match="scheduled_at"):
        await pipeline.accept(
            app,
            SendRequest(
                "notice",
                ["13800138000"],
                content="通知",
                scheduled_at=datetime.fromisoformat(instant),
                biz_id="extreme-time",
            ),
        )
    assert not ledger.started


@pytest.mark.asyncio
async def test_initial_accept_checks_final_market_window_before_reservation() -> None:
    store = FakeStore()
    ledger = FakeUsageLedger()
    pipeline = SendPipeline(
        usage_ledger=ledger,
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(max_schedule_ahead_days=1),
        clock=lambda: datetime(2026, 7, 11, 14, 0, tzinfo=UTC),
    )
    app = ApiAppContext(1, "app", "研发部", frozenset({"market"}))
    # 当地时间 22:00 申请次日 21:00，实际要到第三天 08:00 才能下发。
    with pytest.raises(ValueError, match="不能超过"):
        await pipeline.accept(
            app,
            SendRequest(
                "market",
                ["13800138000"],
                content="营销通知",
                scheduled_at=datetime(2026, 7, 12, 13, 0, tzinfo=UTC),
                biz_id="window-crosses-limit",
            ),
        )
    assert not store.commands
    assert not ledger.started


@pytest.mark.asyncio
async def test_initial_accept_rejects_past_or_beyond_max_schedule_window() -> None:
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(max_schedule_ahead_days=90),
        clock=lambda: datetime(2026, 7, 11, 8, 0, tzinfo=UTC),
    )
    app = ApiAppContext(1, "app", "研发部", frozenset({"notice"}))

    with pytest.raises(ValueError, match="future"):
        await pipeline.accept(
            app,
            SendRequest(
                "notice",
                ["13800138000"],
                content="通知",
                scheduled_at=datetime(2026, 7, 10, 8, 0, tzinfo=UTC),
                biz_id="past-schedule",
            ),
        )
    with pytest.raises(ValueError, match="不能超过"):
        await pipeline.accept(
            app,
            SendRequest(
                "notice",
                ["13800138000"],
                content="通知",
                scheduled_at=datetime(2026, 10, 20, 8, 0, tzinfo=UTC),
                biz_id="far-schedule",
            ),
        )


@pytest.mark.asyncio
@pytest.mark.concurrency
@pytest.mark.idempotency
async def test_concurrent_idempotent_requests_execute_side_effects_once() -> None:
    class ClaimRedis:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}
            self.expires_at: dict[str, float] = {}
            self.now = 0.0
            self.renewals = 0
            self.renewed = asyncio.Event()

        def _expire(self, key: str) -> None:
            if self.expires_at.get(key, float("inf")) <= self.now:
                self.values.pop(key, None)
                self.expires_at.pop(key, None)

        async def get(self, key: str) -> str | None:
            self._expire(key)
            return self.values.get(key)

        async def set(self, key: str, value: str, **kwargs: Any) -> bool:
            if kwargs.get("nx") and key in self.values:
                return False
            self.values[key] = value
            if "ex" in kwargs:
                self.expires_at[key] = self.now + float(kwargs["ex"])
            return True

        async def delete(self, key: str) -> None:
            self.values.pop(key, None)

        async def eval(self, script: str, numkeys: int, *values: str | int | float) -> int:
            key, token, *args = values
            assert numkeys == 1 and isinstance(key, str) and isinstance(token, str)
            self._expire(key)
            if script == CLAIM_RENEW_LUA:
                if not _claim_owned(self.values.get(key), token):
                    return 0
                self.renewals += 1
                self.expires_at[key] = self.now + float(args[0])
                self.renewed.set()
                return 1
            assert script == CLAIM_RELEASE_LUA
            if not _claim_owned(self.values.get(key), token):
                return 0
            self.values.pop(key, None)
            self.expires_at.pop(key, None)
            return 1

    class ConcurrentStore(FakeStore):
        def __init__(self) -> None:
            super().__init__()
            self.by_biz: dict[str, tuple[str, str]] = {}

        async def exists(self, scope: IdempotencyScope, biz_id: str, batch_no: str) -> bool:
            return self.by_biz.get(f"{scope.key}:{biz_id}", (None, None))[0] == batch_no

        async def find_existing(self, scope: IdempotencyScope, biz_id: str) -> str | None:
            return self.by_biz.get(f"{scope.key}:{biz_id}", (None, None))[0]

        async def find_request_fingerprint(
            self, scope: IdempotencyScope, biz_id: str
        ) -> IdempotencyFingerprint | None:
            value = self.by_biz.get(f"{scope.key}:{biz_id}", (None, None))[1]
            return IdempotencyFingerprint(value, 1) if value is not None else None

        async def save(self, command: Any) -> StoredBatch:
            self.commands.append(command)
            self.by_biz[f"{command.scope_kind}:{command.scope_id}:{command.biz_id}"] = (
                "shared-batch",
                command.request_hash,
            )
            return StoredBatch("shared-batch", False)

        async def response_for(self, batch_no: str) -> BatchResponse:
            return BatchResponse(batch_no, True, 1, 0, 0, 0, 1, 1, "queued", None, None)

    class BlockingLedger(FakeUsageLedger):
        def __init__(self) -> None:
            super().__init__()
            self.entered = asyncio.Event()
            self.resume = asyncio.Event()

        async def allow_frequency(self, reservation_id: UUID, category: str, **values: Any) -> bool:
            self.entered.set()
            await self.resume.wait()
            return await super().allow_frequency(reservation_id, category, **values)

    redis = ClaimRedis()
    store = ConcurrentStore()
    ledger = BlockingLedger()
    publisher = FakePublisher()
    heartbeat_ticks: asyncio.Queue[None] = asyncio.Queue()
    contender_waiting = asyncio.Event()
    contender_resume = asyncio.Event()

    async def controlled_sleep(seconds: float) -> None:
        # 由测试显式推进租约时间，避免心跳空转抢占真实加密线程的调度。
        if seconds == 2:
            await heartbeat_ticks.get()
        else:
            assert seconds == 1
            contender_waiting.set()
            await contender_resume.wait()

    coordinator = IdempotencyCoordinator(
        redis,
        store,
        claim_ttl_s=6,
        heartbeat_interval_s=2,
        wait_attempts=30,
        wait_interval_s=1,
        sleeper=controlled_sleep,
        clock=lambda: redis.now,
    )
    pipeline = SendPipeline(
        usage_ledger=ledger,
        store=store,
        idempotency=coordinator,
        crypto=crypto(),
        publisher=publisher,
        config=PipelineConfig(),
    )
    request = SendRequest(
        "verify",
        ["13800138000"],
        content="验证码123456",
        biz_id="same-biz",
    )

    app = ApiAppContext(7, "app", "研发部", frozenset({"verify"}))
    # 任一任务失败立即传播，并取消另一任务；所有事件等待共用原有 5 秒上限。
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        owner = tasks.create_task(pipeline.accept(app, request))
        await ledger.entered.wait()
        assert redis.now == 0
        contender = tasks.create_task(pipeline.accept(app, request))
        await contender_waiting.wait()
        initial_renewals = redis.renewals
        for _tick in range(4):
            redis.renewed.clear()
            redis.now += 2
            heartbeat_ticks.put_nowait(None)
            await redis.renewed.wait()
        assert redis.renewals == initial_renewals + 4
        assert redis.now > coordinator.claim_ttl_s
        claim_key = coordinator.claim_key(IdempotencyScope("app", "7"), "same-biz")
        assert redis.expires_at[claim_key] > redis.now
        assert not owner.done() and not contender.done()
        assert not ledger.frequency and not ledger.quota and not store.commands
        assert not publisher.events
        ledger.resume.set()
        first = await owner
        contender_resume.set()
        second = await contender

    assert first.batch_no == second.batch_no == "shared-batch"
    assert sorted([first.idempotent, second.idempotent]) == [False, True]
    assert len(ledger.frequency) == 1
    assert len(ledger.quota) == 1
    assert len(store.commands) == 1
    assert publisher.events == [("shared-batch", "realtime")]


@pytest.mark.asyncio
async def test_idempotency_claim_is_released_after_pipeline_failure() -> None:
    class ClaimRedis:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}

        async def get(self, key: str) -> str | None:
            return self.values.get(key)

        async def set(self, key: str, value: str, **kwargs: Any) -> bool:
            if kwargs.get("nx") and key in self.values:
                return False
            self.values[key] = value
            return True

        async def delete(self, key: str) -> None:
            self.values.pop(key, None)

        async def eval(self, script: str, numkeys: int, *values: str | int | float) -> int:
            key, token, *_ = values
            assert numkeys == 1 and isinstance(key, str) and isinstance(token, str)
            if script == CLAIM_RENEW_LUA:
                return int(_claim_owned(self.values.get(key), token))
            assert script == CLAIM_RELEASE_LUA
            if not _claim_owned(self.values.get(key), token):
                return 0
            self.values.pop(key, None)
            return 1

    class RepositoryFailingStore(FailingStore):
        async def find_request_fingerprint(
            self, scope: IdempotencyScope, biz_id: str
        ) -> IdempotencyFingerprint | None:
            return None

        async def exists(self, scope: IdempotencyScope, biz_id: str, batch_no: str) -> bool:
            return False

        async def find_existing(self, scope: IdempotencyScope, biz_id: str) -> str | None:
            return None

    redis = ClaimRedis()
    coordinator = IdempotencyCoordinator(redis, RepositoryFailingStore())
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=RepositoryFailingStore(),
        idempotency=coordinator,
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    request = SendRequest(
        "notice",
        ["13800138000"],
        content="通知",
        biz_id="retryable-biz",
    )
    with pytest.raises(RuntimeError, match="database unavailable"):
        await pipeline.accept(
            ApiAppContext(7, "app", "研发部", frozenset({"notice"})),
            request,
        )
    assert not any(key.startswith("idem:claim:") for key in redis.values)
    scope = IdempotencyScope("app", "7")
    assert await coordinator.claim(scope, "retryable-biz") is not None


@pytest.mark.asyncio
async def test_lost_claim_fails_closed_before_business_side_effects() -> None:
    class LostClaimIdempotency(FakeIdempotency):
        async def renew(self, scope: IdempotencyScope, biz_id: str, token: str) -> bool:
            return False

    store = FakeStore()
    publisher = FakePublisher()
    ledger = FakeUsageLedger()
    pipeline = SendPipeline(
        usage_ledger=ledger,
        store=store,
        idempotency=LostClaimIdempotency(),
        crypto=crypto(),
        publisher=publisher,
        config=PipelineConfig(),
    )

    with pytest.raises(RuntimeError, match="claim lost"):
        await pipeline.accept(
            ApiAppContext(7, "app", "研发部", frozenset({"notice"})),
            SendRequest(
                "notice",
                ["13800138000"],
                content="通知",
                biz_id="lost-claim",
            ),
        )

    assert ledger.frequency == []
    assert ledger.quota == []
    assert store.commands == []
    assert publisher.events == []


@pytest.mark.asyncio
async def test_phone_protect_waves_renew_ownership_between_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checks = 0

    async def ownership() -> None:
        nonlocal checks
        checks += 1

    def fake_protect(
        self: SendPipeline,
        phones: Any,
        *,
        blacklist_required: bool,
    ) -> tuple[list[Any], dict[str, Any], dict[str, str], dict[str, dict[int, str]]]:
        return [], {}, {}, {}

    monkeypatch.setattr(SendPipeline, "_protect_plain_phones", fake_protect)
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    await pipeline._protect_plain_phones_batched(
        ["13800138000"] * 4001,
        blacklist_required=False,
        ownership_check=ownership,
    )
    assert checks >= 1


@pytest.mark.asyncio
async def test_replaced_claim_stops_frequency_loop_before_quota_and_storage() -> None:
    class LosingIdempotency(FakeIdempotency):
        lost = False

        async def renew(self, scope: IdempotencyScope, biz_id: str, token: str) -> bool:
            return not self.lost

    idem = LosingIdempotency()

    class ReplacingLedger(FakeUsageLedger):
        async def allow_frequency_many(self, *args: Any, **values: Any) -> list[bool]:
            result = await super().allow_frequency_many(*args, **values)
            idem.lost = True
            return result

    ledger = ReplacingLedger()
    store = FakeStore()
    publisher = FakePublisher()
    pipeline = SendPipeline(
        usage_ledger=ledger,
        store=store,
        idempotency=idem,
        crypto=crypto(),
        publisher=publisher,
        config=PipelineConfig(),
    )
    with pytest.raises(RuntimeError, match="claim lost"):
        await pipeline.accept(
            ApiAppContext(7, "app", "研发部", frozenset({"verify"})),
            SendRequest(
                "verify",
                [f"1380013{i:04d}" for i in range(201)],
                content="验证码123456",
                biz_id="freq-race",
            ),
        )
    assert len(ledger.frequency) == 200
    assert ledger.quota == []
    assert ledger.releases
    assert store.commands == []
    assert publisher.events == []


@pytest.mark.asyncio
async def test_quota_projection_failure_stops_storage_and_requests_release() -> None:
    class UnavailableLedger(FakeUsageLedger):
        async def reserve_quota(self, reservation_id: UUID, **values: Any) -> None:
            raise UsageProjectionUnavailable("usage projection unavailable")

    ledger = UnavailableLedger()
    store = FakeStore()
    publisher = FakePublisher()
    pipeline = SendPipeline(
        usage_ledger=ledger,
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=publisher,
        config=PipelineConfig(),
    )
    with pytest.raises(UsageProjectionUnavailable):
        await pipeline.accept(
            ApiAppContext(7, "app", "研发部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="通知", biz_id="quota-race"),
        )
    assert ledger.quota == []
    assert ledger.releases
    assert store.commands == []
    assert publisher.events == []


@pytest.mark.asyncio
async def test_claim_loss_after_reserve_requests_release_without_save_or_publish() -> None:
    class LosingIdempotency(FakeIdempotency):
        def __init__(self) -> None:
            super().__init__()
            self.lost = False

        async def renew(self, scope: IdempotencyScope, biz_id: str, token: str) -> bool:
            return not self.lost

    idem = LosingIdempotency()

    class LosingLedger(FakeUsageLedger):
        async def reserve_quota(self, reservation_id: UUID, **values: Any) -> None:
            await super().reserve_quota(reservation_id, **values)
            idem.lost = True

    store = FakeStore()
    ledger = LosingLedger()
    publisher = FakePublisher()
    pipeline = SendPipeline(
        usage_ledger=ledger,
        store=store,
        idempotency=idem,
        crypto=crypto(),
        publisher=publisher,
        config=PipelineConfig(),
    )

    with pytest.raises(RuntimeError, match="claim lost"):
        await pipeline.accept(
            ApiAppContext(7, "app", "研发部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="通知", biz_id="refund-race"),
        )

    assert len(ledger.quota) == 1
    assert ledger.releases
    assert store.commands == []
    assert publisher.events == []


@pytest.mark.asyncio
async def test_release_failure_does_not_mask_successful_response(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class ReleaseFailureIdempotency(FakeIdempotency):
        async def release(self, scope: IdempotencyScope, biz_id: str, token: str) -> None:
            raise RuntimeError("redis unavailable")

    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=ReleaseFailureIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )

    result = await pipeline.accept(
        ApiAppContext(7, "app", "研发部", frozenset({"notice"})),
        SendRequest(
            "notice",
            ["13800138000"],
            content="通知",
            biz_id="release-failure",
        ),
    )

    assert result.batch_no == "new-batch"
    assert "idempotency claim release unavailable" in caplog.text
    assert "release-failure" not in caplog.text
    assert "claim-token" not in caplog.text


@pytest.mark.asyncio
async def test_verify_pipeline_deduplicates_encrypts_masks_and_enqueues_reference_only() -> None:
    service = crypto()
    store = FakeStore()
    ledger = FakeUsageLedger()
    publisher = FakePublisher()
    app = ApiAppContext(
        7,
        "app-iam",
        "平台部",
        frozenset({"verify"}),
        "【青鸾】",
        100,
    )
    pipeline = SendPipeline(
        usage_ledger=ledger,
        store=store,
        idempotency=FakeIdempotency(),
        crypto=service,
        publisher=publisher,
        config=PipelineConfig(),
    )
    result = await pipeline.accept(
        app,
        SendRequest(
            "verify",
            ["13800138000", "13800138000", "13900139000"],
            content="验证码123456",
            biz_id="biz-2",
        ),
    )

    command = store.commands[0]
    assert result.accepted == 2
    assert result.removed_duplicate == 1
    assert not hasattr(command, "persisted_content")
    assert (
        service.decrypt_bound_packed_text(
            command.display_content_enc,
            EncryptionContext(
                domain="sms-display-content",
                table="sms_batch",
                column="display_content_enc",
                object_id=command.batch_no,
            ),
        )
        == "验证码******"
    )
    assert b"123456" not in command.display_content_enc
    assert (
        service.decrypt_bound_packed_text(
            command.send_content_enc,
            EncryptionContext(
                domain="sms-content",
                table="sms_batch",
                column="send_content_enc",
                object_id=command.batch_no,
            ),
        )
        == "验证码123456"
    )
    assert command.sign_name == "【青鸾】"
    assert all(message.phone_mask in {"138****8000", "139****9000"} for message in command.messages)
    assert all(not hasattr(message, "phone") for message in command.messages)
    assert ledger.quota[0]["cost"] == 2
    assert ledger.quota[0]["category"] == "verify"
    assert publisher.events == [("new-batch", "realtime")]


@pytest.mark.asyncio
async def test_pipeline_resolves_approved_default_sign_before_billing_and_storage() -> None:
    class FakeSigns:
        async def resolve(self, name: str) -> str:
            assert name == "青鸾平台"
            return "【青鸾平台】"

    store = FakeStore()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        signs=FakeSigns(),
        config=PipelineConfig(),
    )
    await pipeline.accept(
        ApiAppContext(
            7,
            "app-oa",
            "平台部",
            frozenset({"notice"}),
            default_sign="青鸾平台",
        ),
        SendRequest("notice", ["13800138000"], content="通知"),
    )
    assert store.commands[0].sign_name == "【青鸾平台】"
    assert store.commands[0].segments == 1


@pytest.mark.asyncio
async def test_sensitive_audit_policy_records_count_and_allows_send() -> None:
    store = FakeStore()
    store.sensitive_hits_result = ["敏感", "禁词"]
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(sensitive_hit_action="audit"),
    )
    await pipeline.accept(
        ApiAppContext(7, "app", "平台部", frozenset({"verify"})),
        SendRequest("verify", ["13800138000"], content="敏感内容"),
    )
    assert store.sensitive_audits == [(ApplicationPrincipal(7, "app", "平台部"), 2)]
    assert store.commands


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("category", "content", "channel", "consent"),
    [
        ("notice", "系统通知", "api", False),
        ("verify", "验证码123456", "api", False),
        ("market", "营销活动回T退订", "api", False),
        ("notice", "系统通知", "web", False),
        ("market", "营销活动回T退订", "web", True),
    ],
)
async def test_sensitive_audit_accepts_notice_verify_and_market(
    category: str,
    content: str,
    channel: str,
    consent: bool,
) -> None:
    store = FakeStore()
    store.sensitive_hits_result = ["敏感"]
    publisher = FakePublisher()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=publisher,
        config=PipelineConfig(sensitive_hit_action="audit"),
    )
    await pipeline.accept(
        ApiAppContext(7, "app", "平台部", frozenset({category})),
        SendRequest(
            category,
            ["13800138000"],
            content=content,
            channel=channel,
            consent_confirmed=consent,
            actor=ADMIN if channel == "web" else None,
        ),
    )
    assert store.sensitive_audits == [
        (ADMIN if channel == "web" else ApplicationPrincipal(7, "app", "平台部"), 1),
    ]
    assert len(store.commands) == 1
    assert store.commands[0].category == category


@pytest.mark.asyncio
async def test_sensitive_block_still_rejects_without_a_batch() -> None:
    store = FakeStore()
    store.sensitive_hits_result = ["禁词"]
    publisher = FakePublisher()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=publisher,
        config=PipelineConfig(sensitive_hit_action="block"),
    )
    with pytest.raises(SensitiveWord):
        await pipeline.accept(
            ApiAppContext(7, "app", "平台部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="通知"),
        )
    assert store.commands == []
    assert store.sensitive_audits == []
    assert publisher.events == []


@pytest.mark.asyncio
async def test_sensitive_miss_does_not_write_hit_audit() -> None:
    store = FakeStore()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(sensitive_hit_action="audit"),
    )
    await pipeline.accept(
        ApiAppContext(7, "app", "平台部", frozenset({"verify"})),
        SendRequest("verify", ["13800138000"], content="普通验证码"),
    )
    assert store.sensitive_audits == []
    assert store.commands


@pytest.mark.asyncio
async def test_sensitive_audit_failure_releases_claim_without_send_side_effects() -> None:
    class FailingAudit(FakeStore):
        async def audit_sensitive_hit(self, principal: ActorPrincipal, hit_count: int) -> None:
            raise RuntimeError("synthetic audit failure")

    store = FailingAudit()
    store.sensitive_hits_result = ["敏感"]
    ledger = FakeUsageLedger()
    publisher = FakePublisher()
    idempotency = FakeIdempotency()
    pipeline = SendPipeline(
        usage_ledger=ledger,
        store=store,
        idempotency=idempotency,
        crypto=crypto(),
        publisher=publisher,
        config=PipelineConfig(sensitive_hit_action="audit"),
    )
    with pytest.raises(RuntimeError, match="synthetic audit failure"):
        await pipeline.accept(
            ApiAppContext(7, "app", "平台部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="通知", biz_id="biz-audit"),
        )
    assert store.commands == []
    assert publisher.events == []
    assert ledger.started == []
    assert ledger.quota == []
    assert idempotency.released == ["claim-token"]


@pytest.mark.asyncio
async def test_all_filtered_reserves_no_quota_so_no_refund_is_needed() -> None:
    ledger = FakeUsageLedger()
    pipeline = SendPipeline(
        usage_ledger=ledger,
        store=BlockAllStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    with pytest.raises(AllFiltered):
        await pipeline.accept(
            ApiAppContext(7, "app", "平台部", frozenset({"market"})),
            SendRequest("market", ["13800138000"], content="营销回T退订"),
        )
    assert ledger.quota == []
    assert ledger.releases == []


@pytest.mark.asyncio
async def test_pipeline_historical_blacklist_filters_active_protected_phone() -> None:
    service_crypto = rotated_crypto()
    blocked_candidates = service_crypto.hmac_candidates("13800138000")
    store = HistoricalBlacklistStore(blocked_candidates[1])
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency(),
        crypto=service_crypto,
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )

    result = await pipeline.accept(
        ApiAppContext(7, "app", "平台部", frozenset({"market"})),
        SendRequest(
            "market",
            ["13800138000", "13900139000"],
            content="营销回T退订",
        ),
    )

    assert result.removed_blacklist == 1
    assert blocked_candidates[1] in store.seen
    assert blocked_candidates[2] in store.seen
    assert len(store.commands[0].messages) == 1
    assert all(
        message.phone_hmac != blocked_candidates[1] for message in store.commands[0].messages
    )


@pytest.mark.asyncio
async def test_plain_send_uses_same_oldest_retained_hmac_for_frequency() -> None:
    service_crypto = rotated_crypto()
    ledger = FakeUsageLedger()
    pipeline = SendPipeline(
        usage_ledger=ledger,
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=service_crypto,
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )

    await pipeline.accept(
        ApiAppContext(7, "app", "平台部", frozenset({"verify"})),
        SendRequest("verify", ["13800138000"], content="维护通知"),
    )

    assert ledger.frequency[0]["phone_hmac"] == service_crypto.hmac_candidates("13800138000")[1]


@pytest.mark.asyncio
async def test_web_market_uses_independent_threshold_and_waits_for_approval() -> None:
    store = FakeStore()
    publisher = FakePublisher()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=publisher,
        config=PipelineConfig(approval_threshold=100, market_approval_threshold=2),
    )
    result = await pipeline.accept(
        ApiAppContext(7, "app", "平台部", frozenset({"market"})),
        SendRequest(
            "market",
            ["13800138000", "13900139000"],
            content="活动回T退订",
            channel="web",
            consent_confirmed=True,
            actor=OPERATOR,
        ),
    )
    assert result.status == "pending_approval"
    assert store.commands[0].principal == OPERATOR
    assert store.commands[0].approval_threshold == 2
    assert publisher.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("channel", "is_test"), [("api", False), ("web", False), ("web", True)])
async def test_market_requires_configured_suffix_before_usage_when_manual(
    channel: str, is_test: bool
) -> None:
    store = FakeStore()
    publisher = FakePublisher()
    ledger = FakeUsageLedger()
    pipeline = SendPipeline(
        usage_ledger=ledger,
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=publisher,
        config=PipelineConfig(unsubscribe_auto_append=False, unsubscribe_suffix="退订回N"),
    )
    app = ApiAppContext(7, "app", "平台部", frozenset({"market"}))
    with pytest.raises(InvalidContent, match="退订语"):
        await pipeline.accept(
            app,
            SendRequest(
                "market",
                ["1" + "0" * 10],
                content="活动回T退订",
                channel=channel,
                consent_confirmed=True,
                actor=OPERATOR if channel == "web" else None,
                is_test=is_test,
                biz_id="manual-suffix",
            ),
        )
    assert not store.commands and not publisher.events and not ledger.started


@pytest.mark.asyncio
async def test_market_test_send_bypasses_window_and_approval_but_keeps_controls() -> None:
    store = FakeStore()
    publisher = FakePublisher()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=publisher,
        config=PipelineConfig(market_approval_threshold=1),
        clock=lambda: datetime(2026, 7, 11, 22, 0, tzinfo=UTC),
    )
    result = await pipeline.accept(
        ApiAppContext(7, "app", "平台部", frozenset({"market"})),
        SendRequest(
            "market",
            ["13800138000"],
            content="测试回T退订",
            channel="web",
            consent_confirmed=True,
            actor=OPERATOR,
            is_test=True,
        ),
    )
    assert result.status == "queued"
    assert store.commands[0].is_test is True
    assert publisher.events == [("new-batch", "bulk")]


@pytest.mark.asyncio
async def test_storage_failure_requests_release_of_reserved_usage() -> None:
    ledger = FakeUsageLedger()
    pipeline = SendPipeline(
        usage_ledger=ledger,
        store=FailingStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    with pytest.raises(RuntimeError, match="database unavailable"):
        await pipeline.accept(
            ApiAppContext(1, "app", "研发部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="系统通知", biz_id="storage-failed"),
        )
    assert len(ledger.quota) == 1
    assert ledger.releases == [
        (ledger.reservation_id, f"usage:{ledger.reservation_id}:acceptance-failed")
    ]


@pytest.mark.asyncio
async def test_save_commit_then_raise_returns_fact_and_only_requests_unlinked_release() -> None:
    class CommitThenRaiseIdempotency(FakeIdempotency):
        def __init__(self) -> None:
            super().__init__()
            self.lookups = 0

        async def lookup(self, scope: IdempotencyScope, biz_id: str) -> str | None:
            self.lookups += 1
            return "committed-batch" if self.lookups >= 3 else None

    store = FailingStore()
    app = ApiAppContext(1, "app", "研发部", frozenset({"notice"}))
    request = SendRequest("notice", ["13800138000"], content="通知", biz_id="commit-race")
    policy = policy_for_category(request.category, app.allowed_categories)
    ledger = FakeUsageLedger()
    pipeline = SendPipeline(
        usage_ledger=ledger,
        store=store,
        idempotency=CommitThenRaiseIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    assert isinstance(pipeline.idempotency, FakeIdempotency)
    pipeline.idempotency.stored_request_hash = pipeline._request_hash(
        request, app, policy, key_version=1
    )
    result = await pipeline.accept(app, request)
    assert result.batch_no == "existing"
    assert ledger.releases == [
        (ledger.reservation_id, f"usage:{ledger.reservation_id}:idempotent-reuse")
    ]


@pytest.mark.asyncio
async def test_refund_failure_does_not_mask_storage_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class BrokenLedger(FakeUsageLedger):
        async def request_unlinked_release(self, reservation_id: UUID, *, event_id: str) -> bool:
            raise RuntimeError("usage release unavailable")

    pipeline = SendPipeline(
        usage_ledger=BrokenLedger(),
        store=FailingStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    with pytest.raises(RuntimeError, match="database unavailable"):
        await pipeline.accept(
            ApiAppContext(1, "app", "研发部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="通知", biz_id="refund-fail"),
        )
    assert "usage reservation release fact unavailable" in caplog.text


@pytest.mark.asyncio
async def test_empty_idempotency_fingerprint_conflicts() -> None:
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=FakeIdempotency("existing"),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    with pytest.raises(IdempotencyConflict, match="缺少请求指纹"):
        await pipeline.accept(
            ApiAppContext(1, "app", "研发部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="通知", biz_id="legacy-empty"),
        )


@pytest.mark.asyncio
async def test_frequency_batch_uses_allow_frequency_many_and_ownership_check() -> None:
    class CountingLedger(FakeUsageLedger):
        def __init__(self) -> None:
            super().__init__()
            self.many_calls = 0

        async def allow_frequency_many(self, *args: Any, **kwargs: Any) -> list[bool]:
            self.many_calls += 1
            return await super().allow_frequency_many(*args, **kwargs)

    class LosingIdempotency(FakeIdempotency):
        def __init__(self) -> None:
            super().__init__()
            self.renews = 0

        async def renew(self, scope: IdempotencyScope, biz_id: str, token: str) -> bool:
            self.renews += 1
            return self.renews < 5

    phones = [f"1380013{index:04d}" for index in range(250)]
    ledger = CountingLedger()
    pipeline = SendPipeline(
        store=FakeStore(),
        idempotency=LosingIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        usage_ledger=ledger,
    )
    from app.services.pipeline import IdempotencyClaimLost

    with pytest.raises(IdempotencyClaimLost):
        await pipeline.accept(
            ApiAppContext(1, "app", "研发部", frozenset({"verify"})),
            SendRequest("verify", phones, content="验证码123456", biz_id="freq-batch"),
        )
    assert ledger.many_calls >= 1
    assert ledger.releases
    assert ledger.releases[0][1].endswith(":acceptance-failed")


@pytest.mark.asyncio
async def test_frequency_many_covers_two_hundred_phones_in_one_ledger_call() -> None:
    class CountingLedger(FakeUsageLedger):
        def __init__(self) -> None:
            super().__init__()
            self.many_calls = 0

        async def allow_frequency_many(self, *args: Any, **kwargs: Any) -> list[bool]:
            self.many_calls += 1
            return await super().allow_frequency_many(*args, **kwargs)

    phones = [f"1380013{index:04d}" for index in range(200)]
    ledger = CountingLedger()
    pipeline = SendPipeline(
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        usage_ledger=ledger,
    )
    result = await pipeline.accept(
        ApiAppContext(1, "app", "研发部", frozenset({"verify"})),
        SendRequest("verify", phones, content="验证码123456", biz_id="freq-200"),
    )
    assert result.accepted == 200
    assert ledger.many_calls == 1
    assert len(ledger.frequency) == 200


@pytest.mark.asyncio
async def test_protect_plain_phones_splits_beyond_one_thousand() -> None:
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    seen: list[int] = []

    def fake_protect(
        phones: Sequence[str],
        *,
        blacklist_required: bool,
    ) -> tuple[
        list[ProtectedPhone],
        dict[str, frozenset[str]],
        dict[str, str],
        dict[str, dict[int, str]],
    ]:
        seen.append(len(phones))
        assert blacklist_required is False
        return ([], {}, {}, {})

    pipeline._protect_plain_phones = fake_protect  # type: ignore[method-assign]
    phones = [f"1380013{index:04d}" for index in range(1001)]
    protected, candidates, hmacs, aliases = await pipeline._protect_plain_phones_batched(
        phones,
        blacklist_required=False,
    )
    assert seen == [1000, 1]
    assert protected == []
    assert candidates == {}
    assert hmacs == {}
    assert aliases == {}


@pytest.mark.asyncio
async def test_test_send_rejects_explicit_schedule() -> None:
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        clock=lambda: datetime(2026, 7, 11, 8, 0, tzinfo=UTC),
    )
    with pytest.raises(ValueError, match="测试发送不支持定时投递"):
        await pipeline.accept(
            ApiAppContext(1, "app", "研发部", frozenset({"notice"})),
            SendRequest(
                "notice",
                ["13800138000"],
                content="通知",
                is_test=True,
                scheduled_at=datetime(2026, 7, 12, 8, 0, tzinfo=UTC),
            ),
        )


def test_request_hash_normalizes_mobile_order_and_timezone() -> None:
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    app = ApiAppContext(1, "app", "研发部", frozenset({"notice"}))
    policy = policy_for_category("notice", app.allowed_categories)
    shanghai = datetime(2026, 8, 20, 16, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    left = SendRequest(
        "notice",
        ["13900139000", "13800138000"],
        content="通知",
        scheduled_at=shanghai,
        biz_id="same",
    )
    right = SendRequest(
        "notice",
        ["13800138000", "13900139000"],
        content="通知",
        scheduled_at=shanghai.astimezone(UTC),
        biz_id="same",
    )
    assert pipeline._request_hash(left, app, policy, key_version=1) == pipeline._request_hash(
        right,
        app,
        policy,
        key_version=1,
    )
    assert pipeline._request_hash(
        left,
        app,
        policy,
        key_version=1,
        normalize=False,
    ) != pipeline._request_hash(left, app, policy, key_version=1)


@pytest.mark.asyncio
async def test_legacy_fingerprint_still_matches_same_request() -> None:
    app = ApiAppContext(1, "app", "研发部", frozenset({"notice"}))
    request = SendRequest(
        "notice",
        ["13900139000", "13800138000"],
        content="通知",
        scheduled_at=datetime(2026, 8, 20, 16, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
        biz_id="legacy-hash",
    )
    policy = policy_for_category(request.category, app.allowed_categories)
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    legacy = pipeline._request_hash(
        request,
        app,
        policy,
        key_version=1,
        normalize=False,
    )
    pipeline.idempotency = FakeIdempotency("existing", stored_request_hash=legacy)
    result = await pipeline.accept(app, request)
    assert result.idempotent is True


@pytest.mark.asyncio
async def test_idempotent_fingerprint_conflict_releases_new_usage() -> None:
    ledger = FakeUsageLedger()
    pipeline = SendPipeline(
        store=IdempotentStore(),
        idempotency=FakeIdempotency(stored_request_hash="other-hash"),
        crypto=crypto(),
        publisher=FakePublisher(),
        usage_ledger=ledger,
        config=PipelineConfig(),
    )
    with pytest.raises(IdempotencyConflict, match="不同请求"):
        await pipeline.accept(
            ApiAppContext(7, "app", "研发部", frozenset({"notice"})),
            SendRequest(
                "notice",
                ["13800138000"],
                content="通知",
                biz_id="conflict-after-save",
            ),
        )
    assert ledger.releases
    assert ledger.releases[0][1].endswith(":idempotent-reuse")


@pytest.mark.asyncio
async def test_unbound_commit_fact_releases_usage_without_cache_lookup() -> None:
    class LookupBoom(FakeIdempotency):
        def __init__(self) -> None:
            super().__init__()
            self.lookups = 0

        async def lookup(self, scope: IdempotencyScope, biz_id: str) -> str | None:
            self.lookups += 1
            if self.lookups >= 3:
                raise RuntimeError("idempotency lookup unavailable")
            return None

    ledger = FakeUsageLedger()
    pipeline = SendPipeline(
        store=FailingStore(),
        idempotency=LookupBoom(),
        crypto=crypto(),
        publisher=FakePublisher(),
        usage_ledger=ledger,
        config=PipelineConfig(),
    )
    with pytest.raises(RuntimeError, match="database unavailable"):
        await pipeline.accept(
            ApiAppContext(7, "app", "研发部", frozenset({"notice"})),
            SendRequest(
                "notice",
                ["13800138000"],
                content="通知",
                biz_id="lookup-boom",
            ),
        )
    assert ledger.releases
    assert ledger.releases[0][1].endswith(":acceptance-failed")


@pytest.mark.asyncio
async def test_web_channel_skips_application_rate_limiter() -> None:
    class BoomLimiter:
        async def check(self, **_values: object) -> None:
            raise AssertionError("Web 渠道不得走应用限流桶")

    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        acceptance_limiter=BoomLimiter(),  # type: ignore[arg-type]
    )
    result = await pipeline.accept(
        ApiAppContext(0, "web", "平台部", frozenset({"notice"}), rate_limit_per_min=60),
        SendRequest(
            "notice",
            ["13800138000"],
            content="维护通知",
            biz_id="web-no-app-limit",
            channel="web",
            actor=ADMIN,
        ),
    )
    assert result.batch_no == "new-batch"


@pytest.mark.asyncio
async def test_system_resend_hits_application_rate_limiter() -> None:
    class BoomLimiter:
        async def check(self, **_values: object) -> None:
            raise ApplicationRateLimitExceeded("应用请求频率超限")

    class OpenStore(FakeStore):
        async def verify_uncertain_effect(self, principal: UncertainEffectPrincipal) -> None:
            return None

    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=OpenStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        acceptance_limiter=BoomLimiter(),  # type: ignore[arg-type]
    )
    with pytest.raises(ApplicationRateLimitExceeded):
        await pipeline.accept(
            ApiAppContext(
                88,
                "system-uncertain-resend",
                "平台部",
                frozenset({"notice"}),
                rate_limit_per_min=60,
            ),
            SendRequest(
                "notice",
                ["13800138000"],
                content="维护通知",
                biz_id="manual-resend:4:2",
                channel="web",
                actor=UncertainEffectPrincipal(4, 1, 2, 2, "平台部"),
                usage_subject=SYSTEM_RESEND_SUBJECT,
            ),
        )


@pytest.mark.asyncio
async def test_uncertain_effect_principal_requires_verified_resolution() -> None:
    class ClosedStore(FakeStore):
        async def verify_uncertain_effect(self, principal: UncertainEffectPrincipal) -> None:
            raise ValueError("system resend principal is not forgeable")

    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=ClosedStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    with pytest.raises(ValueError, match="system resend principal is not forgeable"):
        await pipeline.accept(
            ApiAppContext(88, "system-uncertain-resend", "平台部", frozenset({"notice"})),
            SendRequest(
                "notice",
                ["13800138000"],
                content="维护通知",
                biz_id="manual-resend:4:2",
                channel="web",
                actor=UncertainEffectPrincipal(4, 1, 2, 2, "平台部"),
                usage_subject=SYSTEM_RESEND_SUBJECT,
            ),
        )


@pytest.mark.asyncio
async def test_uncertain_effect_principal_creates_child_after_verify() -> None:
    class OpenStore(FakeStore):
        def __init__(self) -> None:
            super().__init__()
            self.verified: list[UncertainEffectPrincipal] = []

        async def verify_uncertain_effect(self, principal: UncertainEffectPrincipal) -> None:
            self.verified.append(principal)

    class RecordingGuard:
        calls: list[int] = []

        async def authorize(self, *, app_id: int, **_values: object) -> None:
            self.calls.append(app_id)

    guard = RecordingGuard()
    store = OpenStore()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        admission_guard=guard,
    )
    result = await pipeline.accept(
        ApiAppContext(88, "system-uncertain-resend", "平台部", frozenset({"notice"})),
        SendRequest(
            "notice",
            ["13800138000"],
            content="维护通知",
            biz_id="manual-resend:4:2",
            channel="web",
            actor=UncertainEffectPrincipal(4, 1, 2, 2, "平台部"),
            usage_subject=SYSTEM_RESEND_SUBJECT,
        ),
    )
    assert result.batch_no == "new-batch"
    assert store.verified[0].resolution_id == 4
    assert store.commands[0].principal.actor_name == "system_resend:4"
    assert store.commands[0].app_id == 88
    assert guard.calls and set(guard.calls) == {88}
    assert store.commands[0].dept == "平台部"


@pytest.mark.asyncio
async def test_accept_replay_returns_existing_without_admission() -> None:
    class BoomAdmission:
        async def authorize(self, **_values: object) -> None:
            raise AssertionError("replay must not authorize new send")

    app = ApiAppContext(7, "app", "研发部", frozenset({"notice"}))
    request = SendRequest(
        "notice",
        ["13800138000"],
        content="通知",
        biz_id="replay-1",
    )
    idempotency = FakeIdempotency(existing="existing")
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=idempotency,
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        admission_guard=BoomAdmission(),
    )
    policy = policy_for_category("notice", app.allowed_categories)
    idempotency.stored_request_hash = pipeline._request_hash(request, app, policy, key_version=1)
    replayed = await pipeline.accept(app, request)
    assert replayed is not None
    assert replayed.batch_no == "existing"
    assert replayed.idempotent is True


@pytest.mark.asyncio
async def test_accept_replay_rejects_fingerprint_mismatch() -> None:
    idempotency = FakeIdempotency()
    idempotency.inspect_view = SimpleNamespace(fingerprint="other-hash")
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=idempotency,
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    with pytest.raises(IdempotencyConflict):
        await pipeline.accept(
            ApiAppContext(7, "app", "研发部", frozenset({"notice"})),
            SendRequest(
                "notice",
                ["13800138000"],
                content="通知",
                biz_id="replay-conflict",
            ),
        )


@pytest.mark.asyncio
async def test_accept_replay_waits_for_in_flight_claim() -> None:
    class WaitIdempotency(FakeIdempotency):
        def __init__(self) -> None:
            super().__init__()
            self.inspect_view = SimpleNamespace(fingerprint="")

        async def lookup(self, scope: IdempotencyScope, biz_id: str) -> str | None:
            return None

        async def wait(self, scope: IdempotencyScope, biz_id: str) -> str | None:
            return "existing"

    app = ApiAppContext(7, "app", "研发部", frozenset({"notice"}))
    request = SendRequest(
        "notice",
        ["13800138000"],
        content="通知",
        biz_id="replay-wait",
    )
    idempotency = WaitIdempotency()
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=idempotency,
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    policy = policy_for_category("notice", app.allowed_categories)
    idempotency.stored_request_hash = pipeline._request_hash(request, app, policy, key_version=1)
    replayed = await pipeline.accept(app, request)
    assert replayed is not None
    assert replayed.batch_no == "existing"


@pytest.mark.asyncio
async def test_accept_replay_consumes_replay_limit_only() -> None:
    class ReplayLimiter:
        def __init__(self) -> None:
            self.checked = 0
            self.replayed = 0

        async def check(self, **_values: object) -> None:
            self.checked += 1

        async def check_replay(self, **_values: object) -> None:
            self.replayed += 1

    app = ApiAppContext(7, "app", "研发部", frozenset({"notice"}))
    request = SendRequest(
        "notice",
        ["13800138000"],
        content="通知",
        biz_id="replay-limit",
    )
    limiter = ReplayLimiter()
    idempotency = FakeIdempotency(existing="existing")
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=idempotency,
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        acceptance_limiter=limiter,  # type: ignore[arg-type]
    )
    policy = policy_for_category("notice", app.allowed_categories)
    idempotency.stored_request_hash = pipeline._request_hash(request, app, policy, key_version=1)
    replayed = await pipeline.accept(app, request)
    assert replayed is not None
    assert limiter.replayed == 1
    assert limiter.checked == 0


class _UnboundAfterSaveStore(_ReservedFailingStore):
    """落库失败且 reservation 未绑定；之后幂等记录才出现同 biz_id 批次。"""

    def __init__(self) -> None:
        super().__init__()
        self.save_attempted = False
        self.resolution = AcceptCommitResolution("UNBOUND")

    async def save(self, command: Any) -> StoredBatch:
        self.save_attempted = True
        raise RuntimeError("database unavailable")


class _LookupAfterSaveIdempotency(FakeIdempotency):
    def __init__(self, store: _UnboundAfterSaveStore) -> None:
        super().__init__()
        self.store = store

    async def lookup(self, scope: IdempotencyScope, biz_id: str) -> str | None:
        self.lookup_calls.append((scope, biz_id))
        return "committed-batch" if self.store.save_attempted else None


def _unbound_after_save_pipeline(
    usage_ledger: FakeUsageLedger,
) -> tuple[SendPipeline, _UnboundAfterSaveStore, ApiAppContext, SendRequest]:
    store = _UnboundAfterSaveStore()
    app = ApiAppContext(7, "app", "研发部", frozenset({"notice"}))
    request = SendRequest("notice", ["13800138000"], content="通知", biz_id="unbound-hit")
    pipeline = SendPipeline(
        store=store,
        idempotency=_LookupAfterSaveIdempotency(store),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        usage_ledger=usage_ledger,
    )
    return pipeline, store, app, request


@pytest.mark.asyncio
async def test_unbound_commit_lookup_hit_reuses_batch_and_releases_new_usage() -> None:
    ledger = FakeUsageLedger()
    pipeline, store, app, request = _unbound_after_save_pipeline(ledger)
    policy = policy_for_category(request.category, app.allowed_categories)
    assert isinstance(pipeline.idempotency, FakeIdempotency)
    pipeline.idempotency.stored_request_hash = pipeline._request_hash(
        request, app, policy, key_version=1
    )

    result = await pipeline.accept(app, request)

    assert result.batch_no == "existing"
    assert [event for _id, event in ledger.releases] == [
        f"usage:{ledger.reservation_id}:idempotent-reuse"
    ]
    assert store.releases == []
    assert store.unbound_releases == [(41, 1, 7)]


@pytest.mark.asyncio
async def test_unbound_commit_lookup_hit_with_other_request_compensates_and_conflicts() -> None:
    ledger = FakeUsageLedger()
    pipeline, store, app, request = _unbound_after_save_pipeline(ledger)
    policy = policy_for_category(request.category, app.allowed_categories)
    stored_hash = pipeline._request_hash(request, app, policy, key_version=1)
    original_fingerprint = pipeline.idempotency.request_fingerprint

    async def changes_after_save(scope: IdempotencyScope, biz_id: str) -> Any:
        if store.save_attempted:
            return IdempotencyFingerprint("0" * 64, 1)
        return await original_fingerprint(scope, biz_id)

    assert isinstance(pipeline.idempotency, FakeIdempotency)
    pipeline.idempotency.stored_request_hash = stored_hash
    pipeline.idempotency.request_fingerprint = changes_after_save  # type: ignore[method-assign]

    with pytest.raises(IdempotencyConflict):
        await pipeline.accept(app, request)

    assert [event for _id, event in ledger.releases] == [
        f"usage:{ledger.reservation_id}:acceptance-failed"
    ]
    assert store.releases == []
    assert store.unbound_releases == [(41, 1, 7)]


@pytest.mark.asyncio
async def test_idempotent_store_hit_releases_new_ledger_reservation() -> None:
    store = IdempotentStore()
    ledger = FakeUsageLedger()
    app = ApiAppContext(1, "app", "研发部", frozenset({"notice"}))
    request = SendRequest("notice", ["13800138000"], content="通知", biz_id="store-hit")
    policy = policy_for_category(request.category, app.allowed_categories)
    pipeline = SendPipeline(
        usage_ledger=ledger,
        store=store,
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    assert isinstance(pipeline.idempotency, FakeIdempotency)
    pipeline.idempotency.stored_request_hash = pipeline._request_hash(
        request, app, policy, key_version=1
    )

    result = await pipeline.accept(app, request)

    assert result.batch_no == "existing"
    assert len(ledger.quota) == 1
    assert ledger.releases == [
        (ledger.reservation_id, f"usage:{ledger.reservation_id}:idempotent-reuse")
    ]


@pytest.mark.asyncio
async def test_usage_release_failure_is_logged_without_masking_original_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class BrokenReleaseLedger(FakeUsageLedger):
        async def request_unlinked_release(self, reservation_id: UUID, *, event_id: str) -> bool:
            raise ConnectionError("ledger down")

    pipeline = SendPipeline(
        store=FailingStore(),
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
        usage_ledger=BrokenReleaseLedger(),
    )

    with pytest.raises(RuntimeError, match="database unavailable"):
        await pipeline.accept(
            ApiAppContext(1, "app", "研发部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="通知", biz_id="release-failed"),
        )

    assert "usage reservation release fact unavailable" in caplog.text


@pytest.mark.parametrize("arguments", [{}, {"usage_ledger": None}])
def test_pipeline_requires_ledger_at_construction(arguments: dict[str, Any]) -> None:
    store = FakeStore()
    publisher = FakePublisher()
    with pytest.raises(TypeError, match="usage_ledger|PostgreSQL usage ledger"):
        SendPipeline(
            store=store,
            idempotency=FakeIdempotency(),
            crypto=crypto(),
            publisher=publisher,
            config=PipelineConfig(),
            **arguments,
        )
    assert store.commands == []
    assert publisher.events == []


@pytest.mark.asyncio
async def test_missing_inflight_reservation_port_fails_closed() -> None:
    pipeline = SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=object(),  # type: ignore[arg-type]
        idempotency=FakeIdempotency(),
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )
    with pytest.raises(InFlightQueryUnavailable):
        await pipeline._enforce_in_flight(
            ApiAppContext(7, "app", "研发部", frozenset({"notice"})),
            SendRequest("notice", ["13800138000"], content="通知", biz_id="missing-port"),
            recipient_count=1,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
async def test_accept_preserves_historical_fingerprint_and_uses_active_key_for_new_send(
    existing: bool,
) -> None:
    # 固定值来自清理前的请求指纹，包含已退役 UAT 字段的常量键值。
    legacy_hash = "b7b0e7846e018877497087d7c43e78d98f926c4042e50603afa9c071bd499288"
    active_hash = "e3a29d3949615ab628bf4b1cd3d122a5756d0c5f8b8c69a61b110a972eefd1f3"
    store = FakeStore()
    pipeline = SendPipeline(
        store=store,
        idempotency=FakeIdempotency(
            existing="existing" if existing else None,
            stored_request_hash=legacy_hash if existing else None,
            stored_key_version=1,
        ),
        crypto=rotated_crypto(),
        publisher=FakePublisher(),
        usage_ledger=FakeUsageLedger(),
        config=PipelineConfig(),
    )
    result = await pipeline.accept(
        ApiAppContext(7, "app", "平台部", frozenset({"notice"})),
        SendRequest(
            "notice", ("13800138000",), content="通知", biz_id="fingerprint-compat"
        ),
    )
    assert result.idempotent is existing
    if existing:
        assert result.batch_no == "existing"
        assert store.commands == []
    else:
        assert store.commands[0].request_hash == active_hash
        assert store.commands[0].request_hash_key_version == 2
