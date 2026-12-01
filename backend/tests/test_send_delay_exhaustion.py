from __future__ import annotations

import pytest

import app.tasks.send_repository as module  # noqa: E402
from app.tasks.send_repository import SqlChunkStore  # noqa: E402
from tests.support.fake_db import FakeConnection, FakeEngine, FakeResult


def _connection(results: list[FakeResult]) -> FakeConnection:
    remaining = list(results)

    def handle(sql: str, _params: object) -> FakeResult:
        if "AND f.effect_generation=r.effect_generation" in sql:
            return FakeResult()  # 本夹具没有既有人工未受理确认。
        if not remaining:
            raise AssertionError(f"unexpected SQL: {sql}")
        return remaining.pop(0)

    return FakeConnection(handler=handle)


def store_for(connection: FakeConnection) -> SqlChunkStore:
    store = object.__new__(SqlChunkStore)
    store._engine = lambda: FakeEngine(connection)  # type: ignore[method-assign]
    return store


@pytest.mark.asyncio
async def test_exhaustion_finalizes_messages_batch_and_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _connection(
        [
            FakeResult(scalar=None),
            FakeResult(scalar=11),
            FakeResult(),
            FakeResult(scalar=11),
            FakeResult(rowcount=1),
            FakeResult(row={"id": 11, "status": "completed"}),
            FakeResult(),
        ]
    )
    callbacks: list[int] = []

    async def callback(_connection: object, batch_id: int) -> None:
        callbacks.append(batch_id)

    monkeypatch.setattr(module, "enqueue_batch_finished", callback)
    await store_for(connection).delay(7, 1011, 1800)

    sql = "\n".join(item[0] for item in connection.calls)
    assert "SELECT batch_id FROM sms_chunk" in sql
    assert "SELECT id FROM sms_batch" in sql and "FOR UPDATE" in sql
    assert "RETURNING batch_id" in sql
    assert "retry_not_before=NULL" in sql
    assert "UPDATE sms_message SET status='failed'" in sql
    assert "UPDATE sms_batch" in sql
    assert callbacks == [11]


@pytest.mark.asyncio
async def test_race_loser_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = _connection([FakeResult(scalar=None), FakeResult(scalar=None)])
    effects: list[object] = []

    async def unexpected(*args: object, **kwargs: object) -> int:
        effects.append((args, kwargs))
        return 0

    monkeypatch.setattr(module, "enqueue_batch_finished", unexpected)
    await store_for(connection).delay(7, 1011, 1800)

    assert len(connection.calls) == 2
    assert effects == []


@pytest.mark.asyncio
async def test_non_exhausted_retry_semantics_are_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _connection([FakeResult(scalar="market")])
    enqueued: list[tuple[int, str, int]] = []

    async def enqueue(chunk_id: int, lane: str, countdown: int) -> None:
        enqueued.append((chunk_id, lane, countdown))

    store = store_for(connection)
    monkeypatch.setattr(store, "_enqueue_retry", enqueue)
    await store.delay(7, 1011, 1800)

    assert enqueued == [(7, "bulk", 1800)]


@pytest.mark.asyncio
async def test_race_after_batch_lock_does_not_duplicate_terminal_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _connection(
        [
            FakeResult(scalar=None),
            FakeResult(scalar=11),
            FakeResult(),
            FakeResult(scalar=None),
        ]
    )
    effects: list[object] = []

    async def unexpected(*args: object, **kwargs: object) -> int:
        effects.append((args, kwargs))
        return 0

    monkeypatch.setattr(module, "enqueue_batch_finished", unexpected)
    await store_for(connection).delay(7, 1011, 1800)

    assert len(connection.calls) == 4
    assert effects == []


@pytest.mark.asyncio
async def test_exhaustion_keeps_batch_sending_when_other_messages_are_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _connection(
        [
            FakeResult(scalar=None),
            FakeResult(scalar=11),
            FakeResult(),
            FakeResult(scalar=11),
            FakeResult(rowcount=1),
            FakeResult(row={"id": 11, "status": "sending"}),
        ]
    )
    callbacks: list[int] = []

    async def callback(_connection: object, batch_id: int) -> None:
        callbacks.append(batch_id)

    monkeypatch.setattr(module, "enqueue_batch_finished", callback)
    await store_for(connection).delay(7, 1011, 1800)

    assert callbacks == []
