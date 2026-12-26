"""旧头零探测、新头失败关闭、实际 HTTP 前的最后屏障。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.notify.release import HEAD_QUERY, NEW, OLD
from app.notify.source import is_bridged, native_only
from app.tasks.send import SendWorker, SubmitOutcome
from app.tasks.send_repository import SqlChunkStore
from tests.support.fake_db import FakeConnection, FakeEngine, FakeResult
from tests.support.send_worker import FakeBucket, FakeGateway, FakeStore, chunk


class Connection(FakeConnection):
    def __init__(self, cnt: int, rev: str | None, rows: list[FakeResult] | None = None):
        super().__init__(rows or [])
        self.cnt = cnt
        self.rev = rev
        self.probes: list[str] = []

    async def origin_head(self, statement: str) -> FakeResult:
        assert statement == HEAD_QUERY
        self.probes.append(statement)
        return FakeResult(row={"cnt": self.cnt, "rev": self.rev})


@pytest.mark.asyncio
@pytest.mark.parametrize("count,head", [(2, NEW), (0, None), (1, "0004"), (1, "unknown")])
async def test_invalid_head_never_uses_native_filter(count: int, head: str | None) -> None:
    c: Any = Connection(count, head)
    with pytest.raises(RuntimeError):
        await native_only(c)
    with pytest.raises(RuntimeError):
        await is_bridged(c, 1)
    assert not c.calls


@pytest.mark.asyncio
async def test_reuse_connection_rereads_after_head_switch() -> None:
    c: Any = Connection(1, OLD)
    assert not await is_bridged(c, 1)
    assert not await native_only(c)
    assert not c.calls
    c.rev = NEW
    assert "public.v_bridged_sms_batches" in await native_only(c)
    assert c.probes == [HEAD_QUERY] * 3
    with pytest.raises(ValueError):
        await native_only(c, "unknown")


def test_restricted_view_facts_match_channel_authorization() -> None:
    s = (Path(__file__).parents[1] / "migrations/d132/02_authority.sql").read_text()
    facts = s.split("RETURN QUERY WITH facts AS (\n", 1)[1].split(
        "    WHERE l.leg_id = p_leg_id\n", 1
    )[0]
    assert "c.revoked_at IS NULL" in facts and "v.active_version = o.policy_version" in facts
    assert s.count(facts) == 2
    assert "FROM public.notify_bridged_sms_batches src" in s


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [True, False])
async def test_authority_checked_under_chunk_and_generation_locks(live: bool) -> None:
    c = Connection(
        1,
        NEW,
        [
            FakeResult(row={"id": 3, "batch_id": 2, "status": "submitting", "route_generation": 4}),
            FakeResult(row={"id": 2, "status": "sending", "category": "notice"}),
            FakeResult(
                rows=[
                    {
                        "id": 9,
                        "chunk_id": 3,
                        "vendor_id": "zhihui",
                        "generation": 4,
                        "outcome": "invoking",
                        "safe_to_failover": False,
                        "vendor_code": None,
                    }
                ]
            ),
            FakeResult(scalar=live),
        ],
    )
    store: Any = object.__new__(SqlChunkStore)
    store._engine = lambda: FakeEngine(c)
    assert await store.final_invoke_allowed(3, "zhihui", 9, 4) is live
    assert all("FOR UPDATE" in sql for sql, _ in c.calls[:3])
    assert "hard_expires_at>clock_timestamp()" in c.calls[-1][0]
    assert c.calls[-1][1] == {"id": 2}


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [True, False])
async def test_last_check_blocks_http_and_never_changes_supplier(error: bool) -> None:
    class Denied(FakeStore):
        checks = 0

        async def final_invoke_allowed(
            self, chunk_id: int, vendor_id: str, attempt_id: int | None, generation: int
        ) -> bool:
            self.checks += 1
            assert chunk_id == 3 and attempt_id == generation == 1
            if error:
                raise RuntimeError("origin unavailable")
            return False

    store = Denied()
    gateway = FakeGateway(["must-not-send"])
    bucket = FakeBucket()
    worker = SendWorker(gateway, store, bucket)
    if error:
        with pytest.raises(RuntimeError, match="origin unavailable"):
            await worker.submit(chunk(), lane="realtime")
    else:
        outcome = await worker.submit(chunk(), lane="realtime")
        assert outcome in {SubmitOutcome.REJECTED, SubmitOutcome.FAILED}
        assert bucket.refunds == 1
    assert gateway.calls == 0 and store.checks == 1 and store.attempt_seq == 1
