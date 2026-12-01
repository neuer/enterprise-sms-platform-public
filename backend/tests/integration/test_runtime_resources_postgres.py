from __future__ import annotations

import asyncio
import os
from contextlib import suppress
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

import app.core.runtime_resources as resources
from app.services import balance_repository
from app.settings import Settings

pytestmark = pytest.mark.skipif(
    "OUTBOX_POSTGRES_DSN" not in os.environ,
    reason="requires isolated migrated PostgreSQL",
)


async def _pipe(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    try:
        while data := await reader.read(65_536):
            writer.write(data)
            await writer.drain()
    finally:
        writer.close()
        with suppress(ConnectionError):
            await writer.wait_closed()


@pytest.mark.asyncio
async def test_bounded_pool_recovers_dead_connections_and_closes_without_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    monkeypatch.setitem(
        resources._BUDGETS,
        "background",
        resources.DatabasePoolBudget(
            pool_size=2,
            max_overflow=1,
            pool_timeout_seconds=1.5,
            connect_timeout_seconds=1,
            statement_timeout_ms=5_000,
        ),
    )
    engine = resources.database_engine(
        database_url,
        component="background",
    )
    active = 0
    peak = 0

    async def load() -> None:
        nonlocal active, peak
        async with engine.connect() as connection:
            active += 1
            peak = max(peak, active)
            try:
                await connection.execute(text("SELECT pg_sleep(0.03)"))
            finally:
                active -= 1

    try:
        await asyncio.gather(*(load() for _ in range(12)))
        assert peak <= 3

        admin = create_async_engine(database_url)
        try:
            async with admin.begin() as connection:
                await connection.execute(
                    text(
                        """
                        SELECT pg_terminate_backend(pid)
                        FROM pg_stat_activity
                        WHERE application_name='sms-background'
                          AND pid<>pg_backend_pid()
                        """
                    )
                )
            async with engine.connect() as connection:
                assert await connection.scalar(text("SELECT 1")) == 1
        finally:
            await admin.dispose()

        snapshot = next(
            item
            for item in resources.resource_snapshot().database_components
            if item.component == "background"
        )
        assert snapshot.open <= snapshot.budget == 3
        assert snapshot.checked_out == 0
        assert snapshot.timeouts == 0
    finally:
        await resources.close_runtime_resources()
    closed = next(
        item
        for item in resources.resource_snapshot().database_components
        if item.component == "background"
    )
    assert closed.open == 0
    assert closed.checked_out == 0
    assert closed.leaked_on_shutdown == 0


@pytest.mark.asyncio
async def test_connect_failure_is_bounded_and_same_pool_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    target_host = target.host or "127.0.0.1"
    target_port = target.port or 5432
    proxy_tasks: set[asyncio.Task[None]] = set()

    async def proxy(
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        server_reader, server_writer = await asyncio.open_connection(
            target_host,
            target_port,
        )
        await asyncio.gather(
            _pipe(client_reader, server_writer),
            _pipe(server_reader, client_writer),
        )

    def track_proxy(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.create_task(proxy(reader, writer))
        proxy_tasks.add(task)
        task.add_done_callback(proxy_tasks.discard)

    reservation = await asyncio.start_server(track_proxy, "127.0.0.1", 0)
    proxy_port = int(reservation.sockets[0].getsockname()[1])
    reservation.close()
    await reservation.wait_closed()

    proxied_url = target.set(host="127.0.0.1", port=proxy_port)
    monkeypatch.setitem(
        resources._BUDGETS,
        "background",
        resources.DatabasePoolBudget(
            pool_size=1,
            max_overflow=0,
            pool_timeout_seconds=0.25,
            connect_timeout_seconds=0.25,
            statement_timeout_ms=5_000,
        ),
    )
    engine = resources.database_engine(proxied_url, component="background")

    async def probe() -> int:
        async with engine.connect() as connection:
            return int(await connection.scalar(text("SELECT 1")))

    with pytest.raises((OSError, ConnectionError, TimeoutError, DBAPIError)):
        await asyncio.wait_for(probe(), timeout=1)

    server = await asyncio.start_server(
        track_proxy,
        "127.0.0.1",
        proxy_port,
    )
    try:
        assert await asyncio.wait_for(probe(), timeout=2) == 1
    finally:
        await resources.close_runtime_resources()
        server.close()
        await server.wait_closed()
        if proxy_tasks:
            await asyncio.wait_for(
                asyncio.gather(*proxy_tasks, return_exceptions=True),
                timeout=2,
            )


@pytest.mark.asyncio
async def test_real_prefork_workers_preserve_parent_and_close_independent_pools() -> None:
    import signal
    import sys

    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.runtime_pool_process_probe",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    communication = asyncio.create_task(process.communicate())

    def phases(output: bytes) -> str:
        allowed = {
            "parent-warmed",
            "workers-started",
            "child-discarded",
            "child-pool-exercised",
            "child-resources-closed",
            "child-result-sent",
            "results-received",
        }
        observed = [
            line.removeprefix("prefork-phase:")
            for line in output.decode("utf-8", errors="replace").splitlines()
            if line.startswith("prefork-phase:") and line.removeprefix("prefork-phase:") in allowed
        ]
        return ",".join(observed) or "no-phase"

    try:
        try:
            output, _stderr = await asyncio.wait_for(asyncio.shield(communication), timeout=50)
        except TimeoutError:
            # 独立进程组仅属于本探针；超时必须回收继承 stdout 的所有子进程。
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            output, _stderr = await asyncio.wait_for(communication, timeout=5)
            pytest.fail(f"prefork resource probe timed out; phases={phases(output)}")
        assert process.returncode == 0, f"prefork resource probe failed; phases={phases(output)}"
        assert output.splitlines()[-1] == (
            b"prefork-pools: isolated, bounded, parent-preserved, closed"
        )
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
        if not communication.done():
            communication.cancel()
            with suppress(asyncio.CancelledError):
                await communication


@pytest.mark.asyncio
async def test_repository_returns_connections_and_rolls_back_without_closing_shared_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """仓储成功、SQL 失败和任务取消均归还连接；只有进程退出关闭共享池。"""

    database_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    monkeypatch.setitem(
        resources._BUDGETS,
        "background",
        resources.DatabasePoolBudget(1, 0, 1, 1, 5_000),
    )
    engine = resources.database_engine(database_url, component="background")
    monkeypatch.setattr("app.core.sql_repository.database_engine", lambda _: engine)
    repository = balance_repository.SqlBalanceRepository(
        cast(Settings, SimpleNamespace(database_url=database_url))
    )
    async with engine.connect() as connection:
        pid = await connection.scalar(text("SELECT pg_backend_pid()"))
        before = await connection.scalar(text("SELECT count(*) FROM balance_snapshot"))
    try:
        threshold = await repository.alert_threshold()
        await repository.save_snapshot(12345)
        with pytest.raises(DBAPIError):
            await repository.save_snapshot(cast(int, None))
        assert await repository.alert_threshold() == threshold
        entered = asyncio.Event()

        async def interrupted_write() -> None:
            async with engine.begin() as connection:
                await connection.execute(
                    text("INSERT INTO balance_snapshot(balance) VALUES(54321)")
                )
                entered.set()
                await asyncio.Future()

        task = asyncio.create_task(interrupted_write())
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT pg_backend_pid()")) == pid
            assert (
                await connection.scalar(text("SELECT count(*) FROM balance_snapshot")) == before + 1
            )
        snapshot = next(
            item
            for item in resources.resource_snapshot().database_components
            if item.component == "background"
        )
        assert snapshot.open == 1
        assert snapshot.checked_out == 0
    finally:
        await resources.close_runtime_resources()
    snapshot = next(
        item
        for item in resources.resource_snapshot().database_components
        if item.component == "background"
    )
    assert snapshot.open == 0
    assert snapshot.leaked_on_shutdown == 0
