"""原始编码器逐字节比对、封闭原因、拒绝错误队列和非引用消息。"""

from __future__ import annotations

import asyncio
import runpy
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.exc import DBAPIError

from app.channels.reference import CALLBACK_TASK, Reference
from app.core.broker_authorization import TaskBoundaryError, check_producer, check_task_boundary
from app.notify import reap, results
from app.notify.callback import Claim, Mandate, attempt
from app.notify.callback_wire import REASONS, encode
from app.services.app_management import CallbackUrlValidator
from app.services.crypto import CryptoService, EncryptionContext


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

    monkeypatch.setattr(results.Cursor, "keys", keys)
    monkeypatch.setattr(results.callback, "apply", process)
    monkeypatch.setattr(results, "aggregate", process)
    assert await results.scan(Engine(), asyncio.Event(), callbacks=True) == 8
    assert waits == [
        f"SET LOCAL lock_timeout='{ms}ms'" for ms in (100, 1, 1, 100, 1, 100, 100, 100)
    ]


class _RecoveryPages:
    """用固定顺序的候选行记录每次翻页和取锁，时间由用例控制。"""

    def __init__(self, jobs: list[UUID]) -> None:
        self.jobs = jobs
        self.waits: list[str] = []
        self.pages: list[tuple[bool, object]] = []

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
    monkeypatch.setattr(results.callback, "apply", locked)
    monkeypatch.setattr(results, "aggregate", locked)
    cursor = results.ResultCursor()
    for _ in range(6):
        assert (
            await results.scan(
                engine, asyncio.Event(), callbacks=True, cursor=cursor, deadline=clock + 0.3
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
            await reap.scan(engine, asyncio.Event(), cursor, 10.3)
    assert await reap.scan(engine, asyncio.Event(), cursor, 10.3) == 1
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
    assert await reap.scan(engine, asyncio.Event(), reap.Cursor(), 10.3) == 4
    assert engine.waits == [f"SET LOCAL lock_timeout='{ms}ms'" for ms in (100, 1, 1, 100)]
