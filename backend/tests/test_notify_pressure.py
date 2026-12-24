"""容量门禁、排队模型、派发额度和节拍重建的确定性反例。"""

from __future__ import annotations

import asyncio
import runpy
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.channels.pacer import MARKER, PacerOffline, scoped_bucket
from app.channels.reference import Reference
from app.notify import dispatch
from app.notify.backlog import LIMITS, position, within
from app.notify.pressure import Levels, utilization
from scripts_support.pacer_rebuild import project

MODEL = runpy.run_path(
    str(Path(__file__).resolve().parents[2] / "docs/d132/original/contracts/pacing.py")
)


@pytest.mark.parametrize("channel", ["wecom_app", "wecom_bot", "webhook", "email"])
@pytest.mark.parametrize("lane", ["realtime", "bulk"])
@pytest.mark.parametrize("streak", range(5))
def test_position(channel: str, lane: str, streak: int) -> None:
    for queued, delta in [(0, 0), (0, 1), (1, -1), (3, 1), (8, 2), (99, 1)]:
        for busy in [980, 1020]:
            args = (1000, 997, busy, queued, delta, lane, streak, channel)
            assert position(*args) == MODEL["position"](*args)
    with pytest.raises(ValueError):
        position(1000, 0, 0, 0, -1, lane, streak, channel)


@pytest.mark.parametrize("kind", list(LIMITS))
def test_capacity(kind: str) -> None:
    rows, size = LIMITS[kind]
    assert within(kind, rows, size)
    for r, b in ((rows + 1, 0), (0, size + 1), (0, -1), (-1, 0)):
        assert not within(kind, r, b)


@pytest.mark.parametrize("value", [None, 0, True, -1, "123", 2.5])
def test_malformed_info(value: object) -> None:
    with pytest.raises(ValueError):
        utilization({"used_memory": value, "maxmemory": 300})
    with pytest.raises(ValueError):
        utilization({"used_memory": 100, "maxmemory": value})


def test_two_levels() -> None:
    sample = Levels()
    for percent, expected in [
        (5900, 0),
        (5900, 0),
        (5900, 2),
        (6499, 2),
        (6500, 1),
        (7999, 1),
        (8000, 0),
        (5999, 0),
        (5999, 0),
        (6000, 0),
        (1, 0),
        (1, 0),
        (1, 2),
    ]:
        ratio = utilization({"used_memory": percent * 100, "maxmemory": 1000000})
        assert sum(sample.observe(ratio)) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("slow", [True, False])
async def test_budget(monkeypatch: pytest.MonkeyPatch, slow: bool) -> None:
    settings = SimpleNamespace(notify_flags={"channel": True, "callback_v2": True})
    seen = []

    class Sender:
        async def publish(self, lease: dispatch.Lease, budget: float) -> None:
            assert 0 < budget <= 0.3
            seen.append(lease.queue)
            if slow:
                await asyncio.sleep(5)

    runner = dispatch.Slice(None, settings, Sender())

    async def ok(*args: object) -> bool:
        return True

    async def pick(engine: object, stream: dispatch.Stream) -> dispatch.Lease:
        return dispatch.Lease(stream, Reference(uuid4(), uuid4(), 1), 1, uuid4(), 1)

    async def scan(*args: object) -> int:
        return 0

    async def close(*args: object, **kwargs: object) -> int:
        return 0

    monkeypatch.setattr(dispatch.reap, "scan", scan)
    monkeypatch.setattr(dispatch.results, "scan", close)
    monkeypatch.setattr(dispatch.results, "dead_alert", close)
    monkeypatch.setattr(runner.monitor, "poll", ok)
    monkeypatch.setattr(dispatch, "claim", pick)
    monkeypatch.setattr(dispatch, "acknowledge", ok)
    started = monotonic()
    assert await runner.turn(asyncio.Event()) == (1 if slow else 32)
    assert monotonic() - started < 1
    assert seen == (["channel"] if slow else ["channel", "callback"] * 16)
    stop = asyncio.Event()
    stop.set()
    assert await runner.turn(stop) == 0


@pytest.mark.asyncio
async def test_project_recent_only() -> None:
    nonce = uuid4().hex
    member = str(uuid4())
    bucket = scoped_bucket("wecom-app-default")
    marker = ("rebuilding:" + nonce).encode()
    calls = []

    class Control:
        async def execute_command(self, *args: object) -> object:
            calls.append(args)
            return marker if args[0] == "GET" else 1

    client = Control()
    row = [bucket, member, 1000]
    assert await project(client, {"nonce": nonce, "rows": [row], "count": 1}) == (nonce, 1)
    assert calls == [
        ("GET", MARKER),
        ("ZADD", "ch_rl:" + bucket, "GT", 1000, member),
        ("PEXPIRE", "ch_rl:" + bucket, 120000),
        ("GET", MARKER),
    ]
    for bad in ([row, row], [["bad", member, 1200]], [[bucket, member, True]]):
        with pytest.raises(PacerOffline):
            await project(client, {"nonce": nonce, "rows": bad, "count": len(bad)})
    with pytest.raises(PacerOffline):
        await project(client, {"nonce": nonce, "rows": [], "count": 1})
    marker = b"changed"
    with pytest.raises(PacerOffline):
        await project(client, {"nonce": nonce, "rows": [], "count": 0})


@pytest.mark.asyncio
async def test_slow_reap_yields_to_publication_and_next_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """控制域重启或积压回收超时时，其他阶段仍获得时间片。"""
    runner = dispatch.Slice(
        None, SimpleNamespace(notify_flags={"channel": True, "callback_v2": False})
    )
    events = []

    async def poll() -> bool:
        events.append("sample")
        return True

    async def slow(*args: object) -> int:
        events.append("reap")
        await asyncio.sleep(3)
        return 0

    async def close(*args: object, **kwargs: object) -> int:
        events.append("close")
        return 0

    async def pick(*args: object) -> None:
        events.append("publish")
        return None

    monkeypatch.setattr(dispatch.reap, "scan", slow)
    monkeypatch.setattr(dispatch.results, "scan", close)
    monkeypatch.setattr(dispatch.results, "dead_alert", close)
    monkeypatch.setattr(runner.monitor, "poll", poll)
    monkeypatch.setattr(dispatch, "claim", pick)
    stop = asyncio.Event()
    await runner.turn(stop)
    assert events == ["sample", "reap"]
    runner.reap_at = 0
    await runner.turn(stop)
    assert events == ["sample", "reap", "close", "close", "publish", "sample", "reap"]


@pytest.mark.asyncio
async def test_short_slice_preserves_unstarted_work(monkeypatch: pytest.MonkeyPatch) -> None:
    """剩余时间不够一次正常锁等待时让出时间片。下一轮从首条未尝试的工作继续。"""
    clock = 10.0
    jobs = [uuid4(), uuid4()]
    seen = []
    positions = []

    class Engine:
        @asynccontextmanager
        async def connect(self) -> AsyncIterator[Engine]:
            yield self

        async def execute(self, query: object, args: dict[str, object]) -> SimpleNamespace:
            assert query is dispatch.reap._CHANNEL_DUE
            positions.append(args["after"])
            pending = jobs if args["after"] is None else jobs[1:]
            rows = [SimpleNamespace(item=k, sort_at=1, until_ts=1) for k in pending]
            return SimpleNamespace(all=lambda: rows)

    async def process(engine: Engine, key: object, *, cursor: dispatch.reap.Cursor) -> str:
        nonlocal clock
        assert cursor is runner.channel_cursor
        seen.append(key)
        clock += 0.24
        return "republish"

    async def idle(*args: object, **kwargs: object) -> int:
        return 0

    runner = dispatch.Slice(
        Engine(), SimpleNamespace(notify_flags={"channel": True, "callback_v2": False})
    )
    monkeypatch.setattr(dispatch, "monotonic", lambda: clock)
    monkeypatch.setattr(dispatch.reap, "monotonic", lambda: clock)
    monkeypatch.setattr(dispatch.reap, "channel_one", process)
    monkeypatch.setattr(dispatch.results, "scan", idle)
    monkeypatch.setattr(dispatch.results, "dead_alert", idle)
    monkeypatch.setattr(runner.monitor, "poll", idle)
    stop = asyncio.Event()
    assert await runner.turn(stop) == 1
    assert seen == jobs[:1] and runner.channel_cursor.after == jobs[0]
    clock += 1.0
    assert await runner.turn(stop) == 1
    assert seen == jobs and positions == [None, jobs[0]]
