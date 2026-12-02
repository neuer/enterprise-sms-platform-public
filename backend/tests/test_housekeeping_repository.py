from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.services.housekeeping import LifecyclePolicy
from app.services.housekeeping_repository import PLANS, SqlHousekeepingRepository
from tests.support.fake_db import FakeConnection, FakeEngine, FakeResult


def repository(
    results: list[FakeResult],
) -> tuple[SqlHousekeepingRepository, FakeConnection]:
    connection = FakeConnection(results)
    repo = SqlHousekeepingRepository()
    repo._engine = lambda: FakeEngine(connection)  # type: ignore[method-assign]
    return repo, connection


@pytest.mark.asyncio
async def test_runtime_compaction_uses_fixed_function_and_shared_page_budget() -> None:
    repo, connection = repository([FakeResult(), FakeResult(), FakeResult([{"affected": 5}])])
    result = await repo.cleanup_page(
        "worker_lease_events", LifecyclePolicy(90, 90, 30),
        cutoff=datetime(2020, 1, 1, tzinfo=UTC), cursor=None, limit=5,
    )
    assert result.affected == result.counts.runtime_events == 5
    assert result.cursor is None
    assert "lock_timeout='1s'" in connection.calls[0][0]
    assert "statement_timeout='5s'" in connection.calls[1][0]
    assert "public.compact_runtime_events" in connection.calls[2][0]
    assert connection.calls[2][1]["stream"] == "worker_lease"
    assert connection.calls[2][1]["limit"] == 5


@pytest.mark.asyncio
async def test_lifecycle_ledger_compaction_uses_restricted_definer_function() -> None:
    repo, connection = repository(
        [
            FakeResult(), FakeResult(), FakeResult([{"affected": 4}]),
            FakeResult(), FakeResult(), FakeResult([{"affected": 2}]),
        ]
    )
    alloc_page = await repo.cleanup_page(
        "usage_chunk_allocations", LifecyclePolicy(90, 90, 30),
        cutoff=datetime(2020, 1, 1, tzinfo=UTC), cursor=None, limit=10,
    )
    claim_page = await repo.cleanup_page(
        "idempotency_claims", LifecyclePolicy(90, 90, 30),
        cutoff=datetime(2020, 1, 1, tzinfo=UTC), cursor=None, limit=10,
    )
    assert alloc_page.affected == 4 and alloc_page.counts.usage == 0
    assert claim_page.affected == claim_page.counts.idempotency == 2
    assert "public.compact_lifecycle_ledgers" in connection.calls[2][0]
    assert connection.calls[2][1]["stream"] == "usage_chunk_allocation"
    assert connection.calls[5][1]["stream"] == "idempotency_claim"
    assert "state='completed'" in PLANS["outbox"].predicate
    assert "dead" not in PLANS["outbox"].predicate
    assert PLANS["outbox"].keys == (("completed_at", "timestamptz"), ("id", "uuid"))


@pytest.mark.asyncio
async def test_outbox_cleanup_orders_and_paginates_by_completed_at_and_id() -> None:
    ts = datetime(2025, 11, 1, 12, 0, tzinfo=UTC)
    id_low = UUID("00000000-0000-4000-8000-000000000001")
    id_high = UUID("00000000-0000-4000-8000-000000000009")
    repo, connection = repository(
        [
            FakeResult(),
            FakeResult(),
            FakeResult(
                [
                    {"completed_at": ts, "id": id_low},
                    {"completed_at": ts, "id": id_high},
                ]
            ),
        ]
    )
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    prior_cursor = (datetime(2025, 10, 31, 23, 59, tzinfo=UTC), id_low)
    page = await repo.cleanup_page(
        "outbox",
        LifecyclePolicy(90, 90, 30),
        cutoff=cutoff,
        cursor=prior_cursor,
        limit=2,
    )
    sql, params = connection.calls[-1]
    assert page.affected == 2
    assert page.cursor == (ts, id_high)
    assert "ORDER BY p.completed_at,p.id LIMIT :limit" in sql
    assert (
        "AND (p.completed_at,p.id) > (CAST(:after_0 AS timestamptz),CAST(:after_1 AS uuid))"
        in sql
    )
    assert params["after_0"] == prior_cursor[0]
    assert params["after_1"] == prior_cursor[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", (0, 1001))
async def test_runtime_compaction_rejects_invalid_page_without_database(limit: int) -> None:
    repo, connection = repository([])
    with pytest.raises(ValueError, match="invalid runtime event compaction page"):
        await repo.cleanup_page(
            "worker_lease_events", LifecyclePolicy(90, 90, 30),
            cutoff=datetime(2020, 1, 1, tzinfo=UTC), cursor=None, limit=limit,
        )
    assert not connection.calls


@pytest.mark.asyncio
async def test_runtime_compaction_rejects_naive_cutoff() -> None:
    repo, connection = repository([])
    with pytest.raises(ValueError, match="invalid runtime event compaction page"):
        await repo.cleanup_page(
            "worker_lease_events", LifecyclePolicy(90, 90, 30),
            cutoff=datetime(2020, 1, 1), cursor=None, limit=5,
        )
    assert not connection.calls


@pytest.mark.asyncio
async def test_repository_loads_policy_and_lists_safe_import_file_metadata() -> None:
    repo, connection = repository(
        [
            FakeResult(
                [
                    {"key": "raw_log_retention_days", "value": "91"},
                    {"key": "unmatched_retention_days", "value": "92"},
                    {"key": "job_history_days", "value": "31"},
                ]
            ),
            FakeResult(
                [
                    {
                        "id": 4,
                        "invalid_file": "safe.csv",
                        "source_file": "source.smsx",
                    }
                ]
            ),
        ]
    )

    assert await repo.policy() == LifecyclePolicy(91, 92, 31)
    imports = await repo.expired_imports(cutoff=datetime.now(UTC), after_id=0, limit=50)

    assert imports[0].invalid_file == "safe.csv"
    assert imports[0].source_file == "source.smsx"
    assert "reservation_expires_at<=CAST(:cutoff AS timestamptz)" in connection.calls[1][0]
    assert "phone_enc" not in connection.calls[1][0].lower()
    assert "LIMIT :limit" in connection.calls[1][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("table", [table for table in PLANS if table != "idempotency"])
async def test_cleanup_pages_are_bounded_and_use_a_separate_transaction(table: str) -> None:
    plan = PLANS[table]
    key = {name: 7 if kind in {"bigint", "smallint"} else "key" for name, kind in plan.keys}
    repo, connection = repository([FakeResult(), FakeResult(), FakeResult([key])])
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    cursor = tuple(key.values())
    result = await repo.cleanup_page(
        table, LifecyclePolicy(90, 90, 30), cutoff=cutoff, cursor=cursor, limit=5
    )
    sql, params = connection.calls[-1]
    assert result.affected == 1
    assert result.cursor == cursor
    assert "LIMIT :limit" in sql
    assert "audit_log" not in sql
    assert "now()" not in sql
    assert params["cutoff"] == cutoff
    assert params["limit"] == 5
    assert "after_0" in params
    assert "SET LOCAL statement_timeout='5s'" in connection.calls[1][0]


def test_cleanup_parent_guards_prevent_unbounded_cascade_and_active_fact_deletion() -> None:
    assert "usage_frequency_entry e" in PLANS["usage"].predicate
    assert "usage_quota_entry e" in PLANS["usage"].predicate
    assert "usage_chunk_allocation" in PLANS["usage"].predicate
    assert "usage_frequency_alias a" in PLANS["usage_subject"].predicate
    assert "status='uncertain'" in PLANS["raw"].predicate
    assert "processed = TRUE" in PLANS["raw"].predicate
    assert "status<>'running'" in PLANS["jobs"].predicate
    assert "expires_at>CAST(:cutoff AS timestamptz)" in PLANS["usage_frequency"].predicate
    assert "callback_batch_event" in PLANS["callbacks"].predicate
    assert "recovered_from_task_id=p.id" in PLANS["callbacks"].predicate
    assert "status IN ('done','dead')" in PLANS["callbacks"].predicate


@pytest.mark.asyncio
async def test_idempotency_cleanup_rechecks_protection_after_bounded_batch_locks() -> None:
    repo, connection = repository([
        FakeResult(), FakeResult(), FakeResult([{"id": 7}]), FakeResult(), FakeResult([{"id": 7}]),
    ])
    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    result = await repo.cleanup_page(
        "idempotency", LifecyclePolicy(90, 90, 30), cutoff=cutoff, cursor=(6,), limit=5,
    )
    assert result.affected == result.counts.idempotency == 1
    assert result.cursor == (7,)
    selection, params = connection.calls[2]
    deletion, values = connection.calls[4]
    assert "LIMIT :limit FOR UPDATE OF b SKIP LOCKED" in selection
    assert params["cutoff"] == cutoff and params["limit"] == 5
    assert "result_expires_at=i.expires_at" in connection.calls[3][0]
    assert "callback_task" in deletion and "now()" in deletion
    assert values == {"ids": [7], "cutoff": cutoff}
