"""跟进轮询不改变事务性派发、空闲退避及停机边界。"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine

import pytest

from app import outbox_dispatcher as runner
from app.services.outbox import OutboxDispatcher, OutboxStats
from tests.test_outbox import FakeRepository


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcomes", "idle", "expected"),
    [
        ([1, 0, 0, 0, 0], 1.0, [0.15, 0.3, 1.0, 1.0]),
        ([1, 0, 1, 0, 0], 1.0, [0.15, 0.15, 0.3]),
        ([1, -1, 0], 1.0, [1.0, 1.0]),
        ([-1, -1, 0], 1.0, [1.0, 1.0, 1.0]),
        ([0, 0], 0.7, [0.7, 0.7]),
        ([1, 0, 0, 0], 0.1, [0.1, 0.1, 0.1]),
    ],
)
async def test_follow_up_polls(
    monkeypatch: pytest.MonkeyPatch, outcomes: list[int], idle: float, expected: list[float]
) -> None:
    stop = asyncio.Event()
    steps = iter(outcomes)
    observed: list[float] = []

    class Repository(FakeRepository):
        async def stats(self) -> OutboxStats:
            return OutboxStats(0, 0, 0, 0, 0, 0)

    async def dispatch(self: OutboxDispatcher, *, stop: asyncio.Event) -> int:
        n = next(steps, None)
        if n is None:
            stop.set()
            return 0
        if n < 0:
            raise ConnectionError()
        return n

    async def wait(task: Coroutine[object, object, bool], **kwargs: float) -> None:
        task.close()
        observed.append(kwargs["timeout"])
        if len(observed) > len(outcomes):
            stop.set()
        raise TimeoutError

    monkeypatch.setattr(runner, "SqlOutboxRepository", Repository)
    monkeypatch.setattr(OutboxDispatcher, "dispatch_once", dispatch)
    monkeypatch.setattr(asyncio, "wait_for", wait)
    await runner.dispatch_forever(stop=stop, idle_seconds=idle)
    assert observed == expected


@pytest.mark.parametrize("invalid", [0, 0.099, 30.01, float("nan")])
@pytest.mark.asyncio
async def test_idle_bounds(invalid: float) -> None:
    with pytest.raises(ValueError, match="invalid outbox idle interval"):
        await runner.dispatch_forever(stop=asyncio.Event(), idle_seconds=invalid)


@pytest.mark.asyncio
async def test_empty_signal_and_termination_do_not_leave_waiters() -> None:
    from app.services.outbox_wakeup import idle

    before = asyncio.all_tasks()
    stop = asyncio.Event()
    hint = asyncio.Event()
    hint.set()
    await asyncio.wait_for(idle(stop, hint, 30), 0.5)
    assert not hint.is_set() and not stop.is_set()
    await idle(stop, hint, 0.01)
    pending = asyncio.create_task(idle(stop, hint, 30))
    await asyncio.sleep(0)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    stop.set()
    await asyncio.wait_for(idle(stop, hint, 30), 0.5)
    assert not asyncio.all_tasks() - before


@pytest.mark.asyncio
async def test_one_connection_reserves_all_budget_for_polling() -> None:
    from types import SimpleNamespace
    from typing import cast

    from app.core.runtime_resources import ManagedAsyncEngine
    from app.services.outbox_wakeup import wakeup

    engine = cast(ManagedAsyncEngine, SimpleNamespace(budget=SimpleNamespace(pool_size=1)))
    async with wakeup(engine) as event:
        assert event is None
