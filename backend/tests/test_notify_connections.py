"""通知连接握手失败时，HTTP 关闭入口，后台任务保留下一轮。"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from asyncpg import exceptions as pg
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.errors import ApiError
from app.core.runtime_resources import DatabasePoolBudget, ManagedAsyncEngine
from app.notify import admission
from app.services.notify import coordinator, review

pytestmark = pytest.mark.asyncio


@asynccontextmanager
async def refusing_pool(
    error: type[BaseException], component: str = "notify-accept"
) -> AsyncIterator[ManagedAsyncEngine]:
    """走真实 SQLAlchemy 驱动建连路径，故障发生在执行 SQL 前，不访问网络。"""

    async def reject() -> None:
        raise error("synthetic handshake detail")

    raw = create_async_engine(URL.create("postgresql+asyncpg"), async_creator=reject)
    try:
        yield ManagedAsyncEngine(raw, component, DatabasePoolBudget(1, 0, 1, 1, 3000))
    finally:
        await raw.dispose()


@pytest.mark.parametrize(
    ("component", "error"),
    [
        ("notify-accept", pg.TooManyConnectionsError),
        ("notify-auth", pg.CannotConnectNowError),
        ("notify-channel", pg.ConnectionDoesNotExistError),
        ("notify-accept", pg.InterfaceError),
        ("notify-accept", pg.InternalClientError),
    ],
)
async def test_raw_handshake_is_sanitized(component: str, error: type[Exception]) -> None:
    async with refusing_pool(error, component) as pool:
        with pytest.raises(SQLAlchemyError) as failure:
            async with pool.connect():
                pytest.fail("handshake succeeded")
    assert failure.value.__suppress_context__
    assert "synthetic" not in str(failure.value)


@pytest.mark.parametrize(
    ("component", "error"),
    [
        ("api", pg.TooManyConnectionsError),
        ("notify-accept", asyncio.CancelledError),
        ("notify-auth", ValueError),
    ],
)
async def test_native_errors_and_cancellation_propagate(
    component: str, error: type[BaseException]
) -> None:
    async with refusing_pool(error, component) as pool:
        with pytest.raises(error, match="synthetic"):
            async with pool.begin():
                pytest.fail("handshake succeeded")


@pytest.mark.parametrize("error", [pg.CannotConnectNowError, TimeoutError, ConnectionRefusedError])
async def test_review_handles_failure_after_admission(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    actor = SimpleNamespace(dept="test", account_id=1, role="approver", principal=None)
    settings = SimpleNamespace(is_production=False, notify_flags={"approval": True})
    change = review.NotifyDecision(
        action="approve", expected_generation=1, expected_plan_digest="a" * 64
    )
    async with refusing_pool(error) as pool:
        monkeypatch.setattr(admission, "notify_pool", lambda _: pool)
        monkeypatch.setattr(review, "notify_pool", lambda _: pool)
        with pytest.raises(ApiError) as gate:
            await admission.require_active(settings, "approval")
        with pytest.raises(ApiError) as read:
            await review.list_orders(actor)
        with pytest.raises(ApiError) as write:
            await review.decide(actor, "a" * 32, change, settings)
    for failure in (gate, read, write):
        assert (failure.value.status_code, failure.value.code) == (503, "UNAVAILABLE")


@pytest.mark.parametrize("bridge", [False, True])
async def test_background_checks_retry_on_next_tick(
    monkeypatch: pytest.MonkeyPatch, bridge: bool
) -> None:
    """首次建连拒绝后先等待，第二次借连接时取消，确认任务既不退出也不忙等。"""
    waits = []
    calls = 0

    async def pause(seconds: float) -> None:
        waits.append(seconds)

    async with refusing_pool(pg.TooManyConnectionsError) as pool:

        def checkout(role: str) -> ManagedAsyncEngine:
            nonlocal calls
            assert role == "accept"
            calls += 1
            if calls == 2:
                raise asyncio.CancelledError
            return pool

        module = coordinator if bridge else review
        monkeypatch.setattr(admission, "notify_pool", checkout)
        monkeypatch.setattr(module, "asyncio", SimpleNamespace(sleep=pause))
        settings = SimpleNamespace(notify_flags={"sms_bridge": bridge})
        with pytest.raises(asyncio.CancelledError):
            if bridge:
                await coordinator.monitor(settings, admission.Slots())
            else:
                await review.watch(settings)
    assert calls == 2 and waits == ([1] if bridge else [5])


async def test_notification_maintenance_retries_when_job_registration_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """维护任务借用原生调度池。登记任务失败也要等到下一轮，退出时正常关闭。"""
    from app.core import jobtrack
    from app.tasks import notify_maintenance as maintenance

    stop = threading.Event()
    attempts = 0
    close = AsyncMock()
    async with refusing_pool(pg.CannotConnectNowError, "beat") as pool:

        def checkout(_repo: jobtrack.SqlJobRunRepository) -> ManagedAsyncEngine:
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                stop.set()
            return pool

        monkeypatch.setattr(jobtrack.SqlJobRunRepository, "_engine", checkout)
        monkeypatch.setattr(maintenance, "close_runtime_resources", close)
        await asyncio.wait_for(maintenance._serve(0, stop), timeout=2)
    assert attempts == 2
    close.assert_awaited_once_with()
