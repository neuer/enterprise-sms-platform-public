"""在父进程维护锁和本地任务的生命周期，不向任一消息队列发送维护参数。"""

from __future__ import annotations

import asyncio
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.jobtrack import JOB_SPECS
from app.notify.release import HEAD_QUERY, NEW, OLD
from app.tasks import beat, scheduler
from app.tasks import notify_maintenance as maintenance
from tests.test_beat_lock import FakeRedis


@pytest.fixture(autouse=True)
def snapshot() -> Any:
    saved = dict(JOB_SPECS)
    yield
    JOB_SPECS.clear()
    JOB_SPECS.update(saved)


class Child:
    returncode: int | None = None

    def terminate(self) -> None:
        self.returncode = 0

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode or 0

    def poll(self) -> int | None:
        return self.returncode


@pytest.mark.parametrize("failure", ["contended", "quit", "lost", "dead", "start"])
def test_under_singleton_lock(failure: str) -> None:
    child = Child()
    lock = FakeRedis(acquired=failure != "contended")
    if failure == "lost":
        lock.eval = lambda *_: 0  # type: ignore[method-assign]
    stopped = threading.Event()
    worker = threading.Thread(target=lambda: stopped.wait(3))

    def begin() -> tuple[threading.Event, threading.Thread]:
        if failure == "start":
            raise RuntimeError("maintenance failed to start")
        worker.start()
        if failure == "dead":
            stopped.set()
            worker.join()
        return stopped, worker

    def run() -> int:
        return beat.run_beat(
            lock,
            process_factory=lambda _: child,
            wait=lambda _: None,
            stop_requested=lambda: failure == "quit",
            maintenance=begin,
        )

    if failure == "start":
        with pytest.raises(RuntimeError, match="failed to start"):
            run()
        assert child.returncode == 0 and worker.ident is None
    elif failure == "contended":
        assert run() == 75 and worker.ident is None
    else:
        assert run() == (0 if failure == "quit" else 1)
        assert stopped.is_set() and not worker.is_alive() and child.returncode == 0


@pytest.mark.asyncio
async def test_registered_only_at_new_head(monkeypatch: pytest.MonkeyPatch) -> None:
    head = OLD
    queries = []

    class Connection:
        async def execute(self, query: object) -> object:
            queries.append(str(query))
            return SimpleNamespace(one=lambda: SimpleNamespace(cnt=1, rev=head))

    @asynccontextmanager
    async def conn() -> Any:
        yield Connection()

    monkeypatch.setattr(scheduler, "database_engine", lambda _: SimpleNamespace(connect=conn))
    monkeypatch.setattr(scheduler, "get_settings", lambda: SimpleNamespace(database_url=None))
    snapshot = scheduler.build_beat_schedule({"report_timeout_scan_seconds": "23"})
    await scheduler._configure_maintenance(snapshot)
    assert queries == [HEAD_QUERY] and maintenance.NAME not in JOB_SPECS
    head = NEW
    await scheduler._configure_maintenance(snapshot)
    assert JOB_SPECS[maintenance.NAME].expect_interval_s == 23
    snapshot["expire-report-timeouts"]["schedule"] = 36
    assert JOB_SPECS[maintenance.NAME].expect_interval_s == 23
    assert all("notify" not in spec["task"] for spec in snapshot.values())
    with pytest.raises(ValueError):
        maintenance.configure(0)


@pytest.mark.asyncio
async def test_stop_and_retry_in_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    sequence = []
    closed = threading.Event()
    stop = threading.Event()

    async def service(sweep: maintenance.Sweep, signal: threading.Event) -> None:
        sequence.append(sweep)
        if len(sequence) == 1:
            raise TimeoutError
        assert signal is stop
        stop.set()

    async def done() -> None:
        closed.set()

    monkeypatch.setattr(maintenance, "close_runtime_resources", done)
    monkeypatch.setattr(maintenance, "maintain", service)
    await asyncio.wait_for(maintenance._serve(0, stop), timeout=2)
    assert closed.is_set() and len(sequence) == 2 and sequence[0] is sequence[1]
