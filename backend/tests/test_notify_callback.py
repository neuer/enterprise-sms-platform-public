"""原始编码器逐字节比对、封闭原因、拒绝错误队列和非引用消息。"""

from __future__ import annotations

import asyncio
import runpy
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.exc import DBAPIError

from app.channels.reference import CALLBACK_TASK, Reference
from app.core.broker_authorization import TaskBoundaryError, check_producer, check_task_boundary
from app.core.runtime_resources import ManagedAsyncEngine
from app.notify import callback, dispatch, reap, results
from app.notify.callback import Claim, Mandate, attempt
from app.notify.callback_wire import REASONS, encode
from app.services.app_management import CallbackUrlValidator
from app.services.crypto import CryptoService, EncryptionContext
from app.settings import Settings


def ticket(n: int = 1) -> dict[str, Any]:
    return {
        "decision": "invoke",
        "config_version": 1,
        "callback_key_version": 3,
        "body": {
            "task_id": str(uuid4()),
            "order_id": str(uuid4()),
            "event_kind": "order.finished" if n == 1 else "order.late_corrected",
            "result_version": n,
            "overall_status": "failed",
            "reason_code": "DELIVERY_FAILED",
            "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        },
    }


@pytest.mark.parametrize("reason", sorted(REASONS))
@pytest.mark.parametrize("n", [1, 2])
def test_matches_frozen_encoder(reason: str, n: int) -> None:
    original = (
        Path(__file__).resolve().parents[2] / "docs/d132/original/integration/callback_wire.py"
    )
    t = ticket(n)
    t["body"]["reason_code"] = reason
    key = secrets.token_bytes(32)
    actual = encode(t, key)
    assert actual == runpy.run_path(str(original))["encode"](t, key)
    raw, headers = actual
    assert len(headers) == 5
    for delta in ({"config_version": 2}, {"callback_key_version": 4}):
        body, other = encode({**t, **delta}, key)
        assert body == raw and headers["X-Notify-Signature"] != other["X-Notify-Signature"]


@pytest.mark.parametrize(
    "patch",
    [
        {"message": "extra"},
        {"phone_mask": "redacted"},
        {"external_ref": "ref"},
        {"recipient_id": None},
        {"task_id": str(UUID(int=0))},
        {"order_id": "null"},
        {"reason_code": None},
        {"reason_code": "PRIVATE_ERROR"},
        {"reason_code": "1" * 11},
        {"overall_status": "delivered"},
        {"overall_status": "accepted_by_provider"},
        {"overall_status": "pending"},
        {"overall_status": []},
        {"event_kind": "order.late_corrected"},
        {"event_kind": "order.sent"},
        {"result_version": False},
        {"result_version": 0},
        {"created_at": "2026-02-29T00:00:00.000000Z"},
        {"created_at": "2026-01-01"},
        {"created_at": "2026-01-01T00:00:00.000000+08:00"},
    ],
)
def test_no_payload_no_extra_fields(patch: dict[str, object]) -> None:
    t = ticket()
    t["body"].update(patch)
    with pytest.raises(ValueError):
        encode(t, secrets.token_bytes(32))


@pytest.mark.parametrize(
    "patch",
    [
        {"config_version": True},
        {"callback_key_version": -1},
        {"decision": "claimed"},
        {"body": {}},
        {"body": "null"},
        {"config_version": 2**53},
    ],
)
def test_invalid_ticket(patch: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        encode({**ticket(), **patch}, secrets.token_bytes(32))
    with pytest.raises(ValueError):
        encode(ticket(), secrets.token_bytes(31))


def test_reference_route_and_producer_only() -> None:
    ref = Reference(uuid4(), uuid4(), 1).wire()
    check_producer("dispatcher", "callback", CALLBACK_TASK)
    check_task_boundary("callback", CALLBACK_TASK, args=(), kwargs=ref, routing_key="callback")
    for role in ("channel", "beat", "bulk", "callback", "report", "realtime"):
        with pytest.raises(TaskBoundaryError):
            check_producer(role, "callback", CALLBACK_TASK)
    for role, route, args, data in [
        ("callback", "channel", (), ref),
        ("channel", "channel", (), ref),
        ("bulk", "bulk", (), ref),
        ("callback", "callback", ("payload",), ref),
        ("callback", "callback", (), {**ref, "body": "redacted"}),
        ("callback", "callback", (), {**ref, "generation": True}),
    ]:
        with pytest.raises(TaskBoundaryError):
            check_task_boundary(role, CALLBACK_TASK, args=args, kwargs=data, routing_key=route)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "decision"),
    [
        (204, "ack"),
        (200, "ack"),
        (301, "retry"),
        (403, "retry"),
        (500, "retry"),
        ("timeout", "retry"),
        ("rebind", "permanent"),
        ("expired", "retry"),
        ("wrong", "permanent"),
    ],
)
async def test_attempt_never_redirects_or_leaks(status: str | int, decision: str) -> None:
    t = ticket()
    key = secrets.token_hex(16)
    crypt = CryptoService(
        aes_keys={1: secrets.token_bytes(32)},
        hmac_keys={1: secrets.token_bytes(32)},
        active_version=1,
    )
    sealed = crypt.encrypt_bound_packed_text(
        key,
        EncryptionContext(
            domain="callback-secret", table="app", column="callback_secret_enc", object_id="sample"
        ),
    )
    claim = Claim(UUID(t["body"]["task_id"]), uuid4(), 1, 2, 1, 3)
    url = "https://sink.invalid/result"
    m = Mandate(
        claim,
        t,
        url,
        sealed,
        "wrong" if status == "wrong" else "sample",
        monotonic() + (-1 if status == "expired" else 10),
    )
    validator = CallbackUrlValidator(
        "10.77.0.0/16",
        resolver=lambda _: ["10.77.0.1", "192.0.2.4"] if status == "rebind" else ["10.77.0.1"],
    )
    calls = []

    class Transport:
        async def post(self, **kw: Any) -> int:
            assert kw["url"] == url and not kw["follow_redirects"]
            assert (
                kw["approved_ips"] == ("10.77.0.1",) and kw["original_hostname"] == "sink.invalid"
            )
            assert (kw["raw_body"], kw["headers"]) == encode(t, key.encode())
            assert key not in str(kw)
            calls.append(1)
            if status == "timeout":
                raise httpx.ReadTimeout("synthetic")
            return int(status)

    assert await attempt(m, crypt, validator, Transport(), 5) == decision
    assert len(calls) == int(status not in ("wrong", "rebind", "expired"))


@pytest.mark.asyncio
async def test_recovery_lock_wait_is_limited_to_consecutive_conflicts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """仅锁等待超时触发快速探测。恢复成功、其它错误和换队列都重置等待时间。"""
    waits: list[str] = []
    sequence = iter(["55P03", "55P03", None, "55P03", "40001", "55P03", None, None])

    class Conflict(Exception):
        def __init__(self, code: str) -> None:
            self.sqlstate = code

    class Engine:
        @asynccontextmanager
        async def begin(self) -> AsyncIterator[Engine]:
            yield self

        async def execute(self, statement: object) -> None:
            waits.append(str(statement))

    async def keys(
        self: object, engine: Engine, query: object, deadline: float | None
    ) -> AsyncIterator[UUID]:
        for _ in range(6 if query is results._CALLBACK_DUE else 2):
            yield uuid4()

    async def process(*args: object, **kwargs: object) -> None:
        if code := next(sequence):
            raise DBAPIError(None, None, Conflict(code))

    monkeypatch.setattr(reap.Cursor, "keys", keys)
    monkeypatch.setattr(callback, "apply", process)
    monkeypatch.setattr(results, "aggregate", process)
    engine = cast(ManagedAsyncEngine, Engine())
    assert await results.scan(engine, asyncio.Event(), callbacks=True) == 8
    assert waits == [
        f"SET LOCAL lock_timeout='{ms}ms'" for ms in (100, 1, 1, 100, 1, 100, 100, 100)
    ]


class _RecoveryPages:
    """用固定顺序的候选行记录每次翻页和取锁，时间由用例控制。"""

    def __init__(self, jobs: list[UUID]) -> None:
        self.jobs = jobs
        self.waits: list[str] = []
        self.pages: list[tuple[bool, object]] = []

    def as_engine(self) -> ManagedAsyncEngine:
        """只在巡检入口把内存替身用作数据库连接池。"""
        return cast(ManagedAsyncEngine, self)

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[_RecoveryPages]:
        yield self

    begin = connect

    async def execute(
        self, query: object, args: dict[str, object] | None = None
    ) -> SimpleNamespace:
        if args is None:
            self.waits.append(str(query))
            return SimpleNamespace()
        self.pages.append((query is results._CALLBACK_DUE, args["after"]))
        after = args["after"]
        start = self.jobs.index(after) + 1 if isinstance(after, UUID) else 0
        rows = [SimpleNamespace(item=k, sort_at=1, until_ts=1) for k in self.jobs[start:]]
        return SimpleNamespace(all=lambda: rows)


@pytest.mark.asyncio
async def test_locked_page_wait_survives_a_short_dispatch_slice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """每轮只够检查一行。回调与父单分别延续锁冲突，读完这页再恢复正常等待。"""
    clock = 10.0
    engine = _RecoveryPages([uuid4(), uuid4()])

    class Locked(Exception):
        sqlstate = "55P03"

    async def locked(*args: object, **kwargs: object) -> None:
        nonlocal clock
        clock += 0.21
        raise DBAPIError(None, None, Locked())

    monkeypatch.setattr(reap, "monotonic", lambda: clock)
    monkeypatch.setattr(callback, "apply", locked)
    monkeypatch.setattr(results, "aggregate", locked)
    cursor = results.ResultCursor()
    for _ in range(6):
        assert (
            await results.scan(
                engine.as_engine(),
                asyncio.Event(),
                callbacks=True,
                cursor=cursor,
                deadline=clock + 0.3,
            )
            == 1
        )
    assert engine.pages == [
        (q, prior) for prior in (None, engine.jobs[0], None) for q in (True, False)
    ]
    assert engine.waits == [f"SET LOCAL lock_timeout='{ms}ms'" for ms in (100, 100, 1, 1, 100, 100)]


@pytest.mark.asyncio
async def test_cancelled_recovery_tail_gets_one_fresh_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """页中途超时的行有机会排到下一页首位，首位再超时也不能阻塞后续工作。"""
    first, slow, last = uuid4(), uuid4(), uuid4()
    cursor = reap.Cursor()
    seen: list[UUID] = []

    class Engine(_RecoveryPages):
        async def scalar(self, query: object, args: dict[str, UUID]) -> str:
            key = args["item"]
            seen.append(key)
            if key == slow:
                raise asyncio.CancelledError
            return "republish"

    engine = Engine([first, slow, last])
    monkeypatch.setattr(reap, "monotonic", lambda: 10.0)
    for _ in range(2):
        with pytest.raises(asyncio.CancelledError):
            await reap.scan(engine.as_engine(), asyncio.Event(), cursor, 10.3)
    assert await reap.scan(engine.as_engine(), asyncio.Event(), cursor, 10.3) == 1
    assert seen == [first, slow, slow, last]
    assert [after for _, after in engine.pages] == [None, first, slow]
    assert cursor.after is None


@pytest.mark.asyncio
async def test_channel_recovery_consecutive_related_locks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """跳过被锁的 Outbox 仍可能在分腿等关联行上冲突，单条成功后恢复正常等待。"""

    class Busy(Exception):
        sqlstate = "55P03"

    class Engine(_RecoveryPages):
        async def scalar(self, query: object, args: dict[str, UUID]) -> str:
            if args["item"] in self.jobs[:2]:
                raise DBAPIError(None, None, Busy())
            return "republish"

    engine = Engine([uuid4() for _ in range(4)])
    monkeypatch.setattr(reap, "monotonic", lambda: 10.0)
    assert await reap.scan(engine.as_engine(), asyncio.Event(), reap.Cursor(), 10.3) == 4
    assert engine.waits == [f"SET LOCAL lock_timeout='{ms}ms'" for ms in (100, 1, 1, 100)]


class _TimedPages(_RecoveryPages):
    def __init__(self, monkeypatch: pytest.MonkeyPatch, target: object) -> None:
        super().__init__([])
        self.key = uuid4()
        self.seen: list[UUID] = []
        self.target = target
        self.clock = 10.0
        self.cancel_next = False
        self.delays: dict[object, float] = {}
        monkeypatch.setattr(dispatch, "monotonic", lambda: self.clock)
        monkeypatch.setattr(reap, "monotonic", lambda: self.clock)
        monkeypatch.setattr(callback, "apply", self.process)
        monkeypatch.setattr(results, "aggregate", self.process)

    async def execute(
        self, query: object, args: dict[str, object] | None = None
    ) -> SimpleNamespace:
        if args is not None:
            self.clock += self.delays.get(query, 0.005)
            self.jobs = [self.key] if query is self.target else []
            if self.jobs and self.cancel_next:
                self.cancel_next = False
                raise asyncio.CancelledError
        return await super().execute(query, args)

    async def scalar(self, query: object, args: dict[str, UUID]) -> str:
        self.seen.append(args["item"])
        return "republish"

    def runner(self, monkeypatch: pytest.MonkeyPatch, *, callbacks: bool = False) -> dispatch.Slice:
        async def no_alert(*args: object) -> None:
            return None

        monkeypatch.setattr(results, "dead_alert", no_alert)
        settings = Settings.model_construct(
            notify_flags={"channel": True, "callback_v2": callbacks}
        )
        return dispatch.Slice(self.as_engine(), settings)

    async def process(self, db: object, *args: object, **kwargs: object) -> None:
        key = args[-1]
        assert isinstance(key, UUID)
        self.seen.append(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("orders_first", [False, True])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_deferred_second_queue_gets_a_fresh_turn(
    monkeypatch: pytest.MonkeyPatch, orders_first: bool, cancelled: bool
) -> None:
    """先读空页后，第二队列虽有工作却已不足一次正常锁等待，不能轮轮排在尾部。"""
    target = results._CALLBACK_DUE if orders_first else results._TERMINAL
    cursor = results.ResultCursor(orders_first=orders_first)
    engine = _TimedPages(monkeypatch, target)
    engine.delays = {results._CALLBACK_DUE: 0.105, results._TERMINAL: 0.105}
    engine.cancel_next = cancelled

    async def scan(budget: float = 0.3) -> int:
        return await results.scan(
            engine.as_engine(),
            asyncio.Event(),
            callbacks=True,
            cursor=cursor,
            deadline=engine.clock + budget,
        )

    assert await scan(0.05) == 0 and not engine.pages
    if cancelled:
        with pytest.raises(asyncio.CancelledError):
            await scan()
    else:
        assert await scan() == 0
    assert not engine.seen and not engine.waits
    engine.clock += 1
    assert await scan() == 1
    assert engine.seen == [engine.key] and engine.waits == ["SET LOCAL lock_timeout='100ms'"]


@pytest.mark.asyncio
@pytest.mark.parametrize("work", ["channel", "callback", "order"])
async def test_dispatch_recovery_can_start_before_other_slow_pages(
    monkeypatch: pytest.MonkeyPatch, work: str
) -> None:
    """模拟单独处理来得及、固定排在前序查询之后就一直来不及的三类工作。"""
    target = {
        "channel": reap._CHANNEL_DUE,
        "callback": results._CALLBACK_DUE,
        "order": results._TERMINAL,
    }[work]
    engine = _TimedPages(monkeypatch, target)
    engine.delays = {reap._CHANNEL_DUE: 0.11, target: 0.11}
    events: list[str] = []

    async def poll() -> bool:
        if work == "channel":
            engine.clock += 0.11
        events.append("sample")
        return True

    async def pick(*args: object) -> None:
        assert events[-1] == "sample"
        events.append("publish")

    runner = engine.runner(monkeypatch)
    monkeypatch.setattr(runner.monitor, "poll", poll)
    monkeypatch.setattr(dispatch, "claim", pick)
    for _ in range(3):
        assert await runner.turn(asyncio.Event()) == len(engine.seen)
        if engine.seen:
            break
        engine.clock += 1
    assert engine.seen == [engine.key] and "publish" in events


@pytest.mark.asyncio
async def test_cancelled_only_row_wraps_to_the_same_item(monkeypatch: pytest.MonkeyPatch) -> None:
    """仅有末行执行被取消时，下一轮直接重查，不把完整的时间片花在空页上。"""
    engine = _TimedPages(monkeypatch, reap._CHANNEL_DUE)
    cursor = reap.Cursor()

    async def cancel(*args: object, **kwargs: object) -> str:
        raise asyncio.CancelledError

    with monkeypatch.context() as fault:
        fault.setattr(reap, "channel_one", cancel)
        with pytest.raises(asyncio.CancelledError):
            await reap.scan(engine.as_engine(), asyncio.Event(), cursor, engine.clock + 0.3)
    assert not engine.seen
    assert await reap.scan(engine.as_engine(), asyncio.Event(), cursor, engine.clock + 0.3) == 1
    assert engine.seen == [engine.key]
    assert [after for _, after in engine.pages] == [None, None]


@pytest.mark.asyncio
@pytest.mark.parametrize("orders", [False, True])
async def test_due_scan_keeps_its_priority_across_early_wakeups(
    monkeypatch: pytest.MonkeyPatch, orders: bool
) -> None:
    """短轮询不应以逾时的半页查询反复挤占下一次到期的巡检。"""
    target = results._TERMINAL if orders else results._CALLBACK_DUE
    engine = _TimedPages(monkeypatch, target)
    engine.delays = {
        reap._CHANNEL_DUE: 0.06,
        results._CALLBACK_DUE: 0.04,
        results._TERMINAL: 0.04,
        target: 0.125,
    }
    runner = engine.runner(monkeypatch)
    scans: list[float] = []

    async def poll() -> bool:
        engine.clock += 0.04
        return True

    async def pick(*args: object) -> None:
        engine.clock += 0.08
        if engine.clock >= end:
            engine.clock = end
            raise TimeoutError

    scan = results.scan

    async def observe(*args: Any, **kwargs: Any) -> int:
        scans.append(engine.clock)
        return await scan(*args, **kwargs)

    monkeypatch.setattr(runner.monitor, "poll", poll)
    monkeypatch.setattr(dispatch, "claim", pick)
    monkeypatch.setattr(results, "scan", observe)
    for _ in range(8):
        end = engine.clock + 0.3
        assert await runner.turn(asyncio.Event()) == len(engine.seen)
        if engine.seen:
            break
        engine.clock += 0.15
    assert engine.seen == [engine.key]
    assert len(scans) >= 2
    assert all(b - a >= 1 for a, b in pairwise(scans))


@pytest.mark.asyncio
async def test_timed_out_claim_gets_an_earlier_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """采样和三次读页耗去 245ms，75ms 的领取需要在新一轮提到前面。"""
    engine = _TimedPages(monkeypatch, object())
    engine.delays = dict.fromkeys(
        (reap._CHANNEL_DUE, results._CALLBACK_DUE, results._TERMINAL), 0.065
    )
    runner = engine.runner(monkeypatch, callbacks=True)
    seen: list[dispatch.Stream] = []
    timeouts = 0

    async def poll() -> bool:
        engine.clock += 0.05
        return True

    async def pick(db: object, stream: dispatch.Stream) -> None:
        nonlocal timeouts
        engine.clock += 0.075
        if engine.clock >= end:
            engine.clock = end
            timeouts += 1
            raise TimeoutError
        seen.append(stream)

    monkeypatch.setattr(runner.monitor, "poll", poll)
    monkeypatch.setattr(dispatch, "claim", pick)
    for _ in range(4):
        end = engine.clock + 0.3
        assert await runner.turn(asyncio.Event()) == 0
        if len(seen) == 2:
            break
        engine.clock += 1
    assert timeouts == 1
    assert seen == ["callback", "channel"]


@pytest.mark.asyncio
async def test_failed_sample_prevents_publication_during_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """续跑或重新排队时不能沿用采样失败前的本地许可。"""
    engine = _TimedPages(monkeypatch, object())
    runner = engine.runner(monkeypatch, callbacks=True)
    samples = 0
    claims: list[int] = []

    async def poll() -> bool:
        nonlocal samples
        samples += 1
        if samples == 1:
            return True
        if samples == 2:
            raise OSError
        return False

    async def pick(*args: object) -> None:
        claims.append(samples)

    monkeypatch.setattr(runner.monitor, "poll", poll)
    monkeypatch.setattr(dispatch, "claim", pick)
    for _ in range(10):
        assert await runner.turn(asyncio.Event()) == 0
        engine.clock += 1
    assert samples >= 3
    assert claims == [1, 1] and not runner.allowed


@pytest.mark.asyncio
async def test_spare_time_after_sampling_processes_due_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """每轮够处理一条，采样后不能因为后面排着优先巡检就空转一轮。"""
    clock = 10.0
    jobs = [uuid4() for _ in range(4)]
    engine = _RecoveryPages(jobs)
    runner = dispatch.Slice(
        engine.as_engine(),
        Settings.model_construct(notify_flags={"channel": True, "callback_v2": False}),
    )
    seen: list[UUID] = []

    async def recover(engine: object, key: UUID, *, cursor: reap.Cursor) -> str:
        nonlocal clock
        clock += 0.21
        seen.append(key)
        return "republish"

    async def pause() -> bool:
        return False

    async def idle(*args: object, **kwargs: object) -> int:
        return 0

    monkeypatch.setattr(dispatch, "monotonic", lambda: clock)
    monkeypatch.setattr(reap, "monotonic", lambda: clock)
    monkeypatch.setattr(reap, "channel_one", recover)
    monkeypatch.setattr(runner.monitor, "poll", pause)
    monkeypatch.setattr(results, "scan", idle)
    monkeypatch.setattr(results, "dead_alert", idle)
    for _ in jobs:
        assert await runner.turn(asyncio.Event()) == 1
        clock += 1
    assert seen == jobs
