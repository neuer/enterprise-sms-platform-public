from __future__ import annotations

from typing import Any

import pytest

from app.tasks.send import (
    ChunkPayload,
    SendWorker,
    SubmissionClaim,
    SubmissionClaimStatus,
    SubmitOutcome,
)
from app.vendor.routing import PRIMARY_VENDOR_ID, VendorAttempt, VendorRouter
from app.vendor.zhihui import VendorApiError, VendorProtocolError, VendorTransportError
from tests.support.send_worker import (
    FakeBucket,
    FakeGateway,
    FakeStore,
    HistoryStore,
    chunk,
)
from tests.vendor_failover_r5_support import two_vendor_registry


class TokenWaitObserved(RuntimeError):
    pass


class FakeVendorMonitor:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []

    async def record_failure(self, *, code: int, chunk_id: int, batch_id: int) -> None:
        self.events.append(("failure", (code, chunk_id, batch_id)))

    async def record_success(self) -> None:
        self.events.append(("success", None))


def public_events(store: FakeStore) -> list[tuple[str, Any]]:
    """忽略 invoking 账本事件，现有断言仍检查业务状态迁移。"""

    return [event for event in store.events if event[0] != "attempt"]


@pytest.mark.asyncio
async def test_duplicate_delivery_that_cannot_claim_chunk_never_calls_vendor() -> None:
    trace: list[str] = []

    class TracingBucket(FakeBucket):
        async def acquire(self, **kwargs: Any) -> int | None:
            trace.append("token")
            return 12345

        async def refund(self, *, lease_epoch: int, **kwargs: Any) -> None:
            trace.append(f"refund:{lease_epoch}")

    class TracingStore(FakeStore):
        async def claim_submission(
            self,
            chunk_id: int,
            expected_retry_count: int,
        ) -> SubmissionClaim:
            trace.append("claim")
            return await super().claim_submission(
                chunk_id,
                expected_retry_count,
            )

    gateway = FakeGateway(["must-not-send"])
    store = TracingStore()
    store.claimed = False
    await SendWorker(gateway, store, TracingBucket()).submit(chunk(), lane="realtime")
    assert trace == ["token", "claim", "refund:12345"]
    assert gateway.calls == 0


@pytest.mark.asyncio
async def test_waiting_for_token_does_not_claim_or_create_stale_submitting() -> None:
    class EmptyBucket(FakeBucket):
        async def acquire(self, **kwargs: Any) -> int | None:
            return None

    async def observe_wait(_seconds: float) -> None:
        raise TokenWaitObserved

    store = FakeStore()
    worker = SendWorker(
        FakeGateway(["must-not-send"]),
        store,
        EmptyBucket(),
        sleeper=observe_wait,
    )

    with pytest.raises(TokenWaitObserved):
        await worker.submit(chunk(), lane="realtime")

    assert store.events == []


@pytest.mark.asyncio
async def test_retry_is_persisted_without_sleeping_in_current_worker() -> None:
    class RetryBucket(FakeBucket):
        def __init__(self) -> None:
            self.calls = 0

        async def acquire(self, **kwargs: Any) -> int | None:
            self.calls += 1
            return 1000 if self.calls == 1 else None

    async def observe_wait(seconds: float) -> None:
        raise AssertionError(f"current worker must not sleep for a persisted retry: {seconds}")

    store = FakeStore()
    bucket = RetryBucket()
    worker = SendWorker(
        FakeGateway([VendorApiError(5002, "fast")]),
        store,
        bucket,
        sleeper=observe_wait,
    )

    await worker.submit(chunk(), lane="realtime")

    assert public_events(store) == [
        ("submitting", 3),
        ("retrying", (3, 5002)),
    ]
    assert bucket.calls == 1


@pytest.mark.asyncio
async def test_stale_payload_retry_count_cannot_claim_and_refunds_same_epoch() -> None:
    class FencedStore(FakeStore):
        async def claim_submission(
            self,
            chunk_id: int,
            expected_retry_count: int,
        ) -> SubmissionClaim:
            await super().claim_submission(
                chunk_id,
                expected_retry_count,
            )
            return SubmissionClaim(
                SubmissionClaimStatus.CLAIMED
                if expected_retry_count == 5
                else SubmissionClaimStatus.STALE
            )

    stale = ChunkPayload(
        3,
        2,
        "a" * 32,
        ("13800138000",),
        "通知",
        "",
        "【青鸾】",
        retry_count=4,
    )
    bucket = FakeBucket()
    gateway = FakeGateway(["must-not-send"])
    store = FencedStore()

    await SendWorker(gateway, store, bucket).submit(stale, lane="realtime")

    assert store.claim_counts == [4]
    assert bucket.refund_epochs == [1000]
    assert gateway.calls == 0


@pytest.mark.asyncio
async def test_transport_error_becomes_uncertain_without_retry() -> None:
    gateway = FakeGateway([VendorTransportError("timeout")])
    store = FakeStore()
    worker = SendWorker(gateway, store, FakeBucket())

    await worker.submit(chunk(), lane="realtime")

    assert gateway.calls == 1
    assert ("uncertain", 3) in store.events
    assert not any(event[0] == "failed" for event in store.events)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        VendorProtocolError("vendor HTTP status 503"),
        VendorProtocolError("vendor response is not JSON"),
        VendorProtocolError("vendor Send.data is invalid"),
    ],
)
async def test_protocol_error_becomes_uncertain_without_retry_or_failure(
    error: VendorProtocolError,
) -> None:
    gateway = FakeGateway([error])
    store = FakeStore()

    await SendWorker(gateway, store, FakeBucket()).submit(chunk(), lane="realtime")

    assert gateway.calls == 1
    assert public_events(store) == [("submitting", 3), ("uncertain", 3)]


@pytest.mark.asyncio
async def test_backoff_error_schedules_one_durable_retry_and_returns() -> None:
    gateway = FakeGateway([VendorApiError(5002, "fast"), VendorApiError(5003, "qps"), "task-9"])
    store = FakeStore()
    sleeps: list[float] = []

    async def sleeper(seconds: float) -> None:
        sleeps.append(seconds)

    worker = SendWorker(gateway, store, FakeBucket(), sleeper=sleeper)
    await worker.submit(chunk(), lane="realtime")

    assert sleeps == []
    assert gateway.calls == 1
    assert public_events(store) == [
        ("submitting", 3),
        ("retrying", (3, 5002)),
    ]


@pytest.mark.asyncio
async def test_balance_error_blocks_batch_and_pauses_both_queues() -> None:
    store = HistoryStore()
    worker = SendWorker(FakeGateway([VendorApiError(999, "balance")]), store, FakeBucket())
    await worker.submit(chunk(), lane="bulk")
    assert ("balance", (2, 3)) in store.events
    assert ("pause", 999) in store.events
    assert ("attempt", (1, "paused")) in store.events


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [1000, 1009, 5000, 10003, 10004])
async def test_pause_codes_requeue_chunk_instead_of_permanent_failed(code: int) -> None:
    """熔断码与 999 语义对齐：暂停队列 + chunk 回退可重投，不 mark_failed。"""

    store = FakeStore()
    monitor = FakeVendorMonitor()

    await SendWorker(
        FakeGateway([VendorApiError(code, "account issue")]),
        store,
        FakeBucket(),
        monitor=monitor,
    ).submit(chunk(), lane="realtime")

    assert ("pause_blocked", (3, code)) in store.events
    assert ("pause", code) in store.events
    assert all(event[0] != "failed" for event in store.events)
    assert monitor.events == [("failure", (code, 3, 2))]


@pytest.mark.asyncio
async def test_1010_fails_chunk_without_pausing_queues_and_emits_critical_monitor_event() -> None:
    store = FakeStore()
    monitor = FakeVendorMonitor()

    await SendWorker(
        FakeGateway([VendorApiError(1010, "IP not registered")]),
        store,
        FakeBucket(),
        monitor=monitor,
    ).submit(chunk(), lane="realtime")

    assert ("pause", 1010) not in store.events
    assert ("failed", (3, 1010)) in store.events
    assert monitor.events == [("failure", (1010, 3, 2))]


@pytest.mark.asyncio
async def test_delay_and_parameter_errors_are_not_immediately_retried() -> None:
    delayed_store = FakeStore()
    delayed_gateway = FakeGateway([VendorApiError(1011, "service time")])
    await SendWorker(delayed_gateway, delayed_store, FakeBucket()).submit(
        chunk(),
        lane="bulk",
    )
    assert ("delay", (3, 1011, 1800)) in delayed_store.events
    assert delayed_gateway.calls == 1

    failed_store = FakeStore()
    await SendWorker(
        FakeGateway([VendorApiError(1002, "bad content")]),
        failed_store,
        FakeBucket(),
    ).submit(chunk(), lane="realtime")
    assert ("failed", (3, 1002)) in failed_store.events

    locked_store = FakeStore()
    locked_gateway = FakeGateway([VendorApiError(10010, "locked")])
    await SendWorker(locked_gateway, locked_store, FakeBucket()).submit(
        chunk(),
        lane="realtime",
    )
    assert ("delay", (3, 10010, 300)) in locked_store.events
    assert locked_gateway.calls == 1


@pytest.mark.asyncio
async def test_unknown_vendor_code_fails_closed_without_retry() -> None:
    store = FakeStore()
    with pytest.raises(VendorProtocolError) as captured:
        VendorApiError(987654, "unknown")
    gateway = FakeGateway([captured.value, "must-not-retry"])

    await SendWorker(gateway, store, FakeBucket()).submit(chunk(), lane="realtime")

    assert gateway.calls == 1
    assert ("uncertain", 3) in store.events
    assert not any(event[0] in {"retrying", "delay", "split"} for event in store.events)


@pytest.mark.asyncio
async def test_vendor_reflection_is_replaced_before_chunk_persistence() -> None:
    reflected = "secretKey=credential-value content=验证码839204"
    store = FakeStore()

    await SendWorker(
        FakeGateway([VendorApiError(1002, reflected)]),
        store,
        FakeBucket(),
    ).submit(chunk(), lane="realtime")

    assert reflected not in "".join(store.failed_messages)
    assert all("secretKey" not in item for item in store.failed_messages)
    assert ("failed", (3, 1002)) in store.events


@pytest.mark.asyncio
@pytest.mark.parametrize("is_child", [False, True])
async def test_1006_unsplittable_or_reloaded_child_is_terminal(is_child: bool) -> None:
    """单号码无法再折半；子片从 Outbox 重载也不能重新获得拆分次数。"""
    store = FakeStore()
    original = ChunkPayload(
        3,
        2,
        "a" * 32,
        ("13800138000", "13900139000") if is_child else ("13800138000",),
        "通知",
        "",
        "",
        parent_chunk_id=1 if is_child else None,
    )
    gateway = FakeGateway([VendorApiError(1006, "too many"), "should-not-run"])
    outcome = await SendWorker(gateway, store, FakeBucket()).submit(original, lane="realtime")
    assert outcome is SubmitOutcome.FAILED
    assert gateway.calls == 1
    assert ("failed", (3, 1006)) in store.events
    assert not any(event[0] == "split" for event in store.events)


@pytest.mark.asyncio
async def test_1006_after_last_minute_exclusion_does_not_split_a_single_recipient() -> None:
    class FilteredStore(FakeStore):
        async def eligible_dispatch_phones(self, chunk: ChunkPayload) -> tuple[str, ...]:
            return chunk.phones[:1]

    class SingleGateway(FakeGateway):
        async def send(self, *args: Any, **kwargs: Any) -> str:
            assert len(args[0]) == 1
            return await super().send(*args, **kwargs)

    store = FilteredStore()
    gateway = SingleGateway([VendorApiError(1006, "too many")])
    original = ChunkPayload(3, 2, "a" * 32, tuple(f"17{n:09d}" for n in range(2)), "通知", "", "")
    outcome = await SendWorker(gateway, store, FakeBucket()).submit(original, lane="realtime")
    assert outcome is SubmitOutcome.FAILED
    assert gateway.calls == 1
    assert ("failed", (3, 1006)) in store.events
    assert not any(event[0] == "split" for event in store.events)


@pytest.mark.asyncio
async def test_1006_splits_once_and_submits_children() -> None:
    store = FakeStore()
    original = ChunkPayload(3, 2, "a" * 32, ("13800138000", "13900139000"), "通知", "", "")
    store.split_chunks = [
        ChunkPayload(4, 2, "a" * 24 + "00000002", ("13800138000",), "通知", "", ""),
        ChunkPayload(5, 2, "a" * 24 + "00000003", ("13900139000",), "通知", "", ""),
    ]
    gateway = FakeGateway([VendorApiError(1006, "too many"), "task-4", "task-5"])
    await SendWorker(gateway, store, FakeBucket()).submit(original, lane="realtime")
    assert gateway.calls == 3
    assert ("split", 3) in store.events
    assert ("submitted", (4, "task-4")) in store.events
    assert ("submitted", (5, "task-5")) in store.events


@pytest.mark.asyncio
async def test_1006_empty_split_does_not_recall_vendor() -> None:
    store = FakeStore()
    original = ChunkPayload(3, 2, "a" * 32, ("13800138000", "13900139000"), "通知", "", "")
    gateway = FakeGateway([VendorApiError(1006, "too many"), "should-not-run"])
    outcome = await SendWorker(gateway, store, FakeBucket()).submit(
        original,
        lane="realtime",
    )
    assert outcome is SubmitOutcome.STALE
    assert gateway.calls == 1
    assert ("split", 3) in store.events
    assert not any(event[0] in {"delay", "failed"} for event in store.events)


@pytest.mark.asyncio
async def test_backoff_budget_exhaustion_marks_terminal_failure() -> None:
    store = FakeStore()

    async def no_wait(_: float) -> None:
        return None

    gateway = FakeGateway([VendorApiError(5002, "fast")])
    exhausted = ChunkPayload(
        chunk_id=3,
        batch_id=2,
        custom_id="a" * 32,
        phones=("13800138000",),
        content="通知",
        template_id="",
        sign_name="【青鸾】",
        retry_count=5,
    )
    await SendWorker(gateway, store, FakeBucket(), sleeper=no_wait).submit(
        exhausted,
        lane="realtime",
    )
    assert gateway.calls == 1
    assert ("failed", (3, 5002)) in store.events


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("persisted_retry_count", "expected_retry_events", "expected_failed"),
    [(2, 1, False), (4, 1, False), (5, 0, True)],
)
async def test_recovered_chunk_uses_persisted_retry_budget(
    persisted_retry_count: int,
    expected_retry_events: int,
    expected_failed: bool,
) -> None:
    recovered = ChunkPayload(
        chunk_id=3,
        batch_id=2,
        custom_id="a" * 32,
        phones=("13800138000",),
        content="通知",
        template_id="",
        sign_name="【青鸾】",
        retry_count=persisted_retry_count,
    )
    gateway = FakeGateway([VendorApiError(5002, "fast") for _ in range(6)])
    store = FakeStore()
    sleeps: list[float] = []

    async def sleeper(seconds: float) -> None:
        sleeps.append(seconds)

    await SendWorker(gateway, store, FakeBucket(), sleeper=sleeper).submit(
        recovered,
        lane="realtime",
    )

    assert gateway.calls == 1
    assert sleeps == []
    assert sum(event[0] == "retrying" for event in store.events) == expected_retry_events
    assert (("failed", (3, 5002)) in store.events) is expected_failed


@pytest.mark.asyncio
async def test_retry_schedule_uses_persisted_count_and_remaining_delay() -> None:
    class CasStore(FakeStore):
        def __init__(self) -> None:
            super().__init__()
            self.schedules: list[tuple[int, int, int, int]] = []

        async def schedule_retry(
            self,
            chunk_id: int,
            code: int,
            expected_retry_count: int,
            delay_s: int,
        ) -> bool:
            self.schedules.append((chunk_id, code, expected_retry_count, delay_s))
            return False

    recovered = ChunkPayload(
        3,
        2,
        "a" * 32,
        ("13800138000",),
        "通知",
        "",
        "【青鸾】",
        retry_count=4,
    )
    store = CasStore()
    gateway = FakeGateway([VendorApiError(5002, "fast") for _ in range(6)])

    await SendWorker(gateway, store, FakeBucket()).submit(recovered, lane="realtime")

    assert store.schedules == [(3, 5002, 4, 16)]
    assert gateway.calls == 1


@pytest.mark.asyncio
async def test_terminal_vendor_error_is_reported_but_transport_unknown_is_not() -> None:
    monitor = FakeVendorMonitor()
    store = FakeStore()
    await SendWorker(
        FakeGateway([VendorApiError(1000, "auth")]),
        store,
        FakeBucket(),
        monitor=monitor,
    ).submit(chunk(), lane="realtime")

    assert monitor.events == [("failure", (1000, 3, 2))]

    uncertain_monitor = FakeVendorMonitor()
    await SendWorker(
        FakeGateway([VendorTransportError("timeout")]),
        FakeStore(),
        FakeBucket(),
        monitor=uncertain_monitor,
    ).submit(chunk(), lane="realtime")
    assert uncertain_monitor.events == []


@pytest.mark.asyncio
async def test_vendor_success_resets_consecutive_failure_monitor() -> None:
    monitor = FakeVendorMonitor()
    await SendWorker(
        FakeGateway(["task-ok"]),
        FakeStore(),
        FakeBucket(),
        monitor=monitor,
    ).submit(chunk(), lane="realtime")
    assert monitor.events == [("success", None)]


@pytest.mark.asyncio
async def test_successful_vendor_call_with_writeback_failure_is_never_retried() -> None:
    class WritebackFailureStore(FakeStore):
        async def mark_submitted(self, chunk_id: int, task_id: str) -> None:
            raise RuntimeError("database unavailable")

    gateway = FakeGateway(["task-ok", "must-not-retry"])
    store = WritebackFailureStore()

    outcome = await SendWorker(gateway, store, FakeBucket()).submit(
        chunk(),
        lane="realtime",
    )

    assert outcome.value == "uncertain"
    assert gateway.calls == 1
    assert public_events(store) == [("submitting", 3), ("uncertain", 3)]


@pytest.mark.asyncio
async def test_paused_lane_skips_token_claim_and_vendor() -> None:
    store = FakeStore()
    store.paused = True
    gateway = FakeGateway(["must-not-send"])
    bucket = FakeBucket()

    await SendWorker(gateway, store, bucket).submit(chunk(), lane="realtime")

    assert store.events == []
    assert bucket.acquires == 0
    assert gateway.calls == 0


@pytest.mark.asyncio
async def test_unexpected_error_after_vendor_starts_marks_uncertain() -> None:
    store = FakeStore()
    with pytest.raises(RuntimeError, match="vendor exploded"):
        await SendWorker(
            FakeGateway([RuntimeError("vendor exploded")]),
            store,
            FakeBucket(),
        ).submit(chunk(), lane="realtime")

    assert public_events(store) == [("submitting", 3), ("uncertain", 3)]
    assert not any(event[0] == "release_unsent" for event in store.events)


@pytest.mark.asyncio
async def test_token_wait_aborts_when_lane_pauses_mid_wait() -> None:
    class StarvingBucket(FakeBucket):
        async def acquire(self, **kwargs: Any) -> int | None:
            self.acquires += 1
            return None

    class PauseDuringWaitStore(FakeStore):
        def __init__(self) -> None:
            super().__init__()
            self.checks = 0

        async def is_paused(self, lane: str) -> bool:
            self.checks += 1
            return self.checks >= 2

    store = PauseDuringWaitStore()
    gateway = FakeGateway(["must-not-send"])
    await SendWorker(
        gateway,
        store,
        StarvingBucket(),
    ).submit(chunk(), lane="realtime")

    assert gateway.calls == 0
    assert store.events == []
    assert store.checks >= 2


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_paused_history_retries_same_vendor_after_resume() -> None:
    store = HistoryStore([VendorAttempt(PRIMARY_VENDOR_ID, 1, "paused", False, 999)])
    gateway = FakeGateway(["task-ok"])
    await SendWorker(gateway, store, FakeBucket()).submit(chunk(), lane="realtime")
    assert store.begun == [(PRIMARY_VENDOR_ID, 2)]
    assert gateway.calls == 1
    assert ("attempt", (2, "submitted")) in store.events


@pytest.mark.asyncio
async def test_retry_task_loads_history_and_allocates_new_generation() -> None:
    store = HistoryStore([VendorAttempt(PRIMARY_VENDOR_ID, 1, "retry_scheduled", False, 5002)])
    gateway = FakeGateway(["task-ok"])
    await SendWorker(gateway, store, FakeBucket()).submit(chunk(), lane="realtime")
    assert store.begun == [(PRIMARY_VENDOR_ID, 2)]
    assert gateway.calls == 1
    assert ("attempt", (2, "submitted")) in store.events


@pytest.mark.asyncio
async def test_invoking_history_does_not_call_vendor() -> None:
    store = HistoryStore([VendorAttempt(PRIMARY_VENDOR_ID, 1, "invoking", False)])
    gateway = FakeGateway(["must-not-send"])
    outcome = await SendWorker(gateway, store, FakeBucket()).submit(chunk(), lane="realtime")
    assert outcome.value == "uncertain"
    assert gateway.calls == 0


async def _vendor_health(*pairs: tuple[str, bool]) -> tuple[Any, ...]:
    from app.vendor.routing import VendorHealth

    return tuple(VendorHealth(vendor_id, available) for vendor_id, available in pairs)


@pytest.mark.asyncio
async def test_unregistered_adapter_is_fail_closed_before_http() -> None:
    store = HistoryStore()
    primary = FakeGateway(["must-not-send"])

    async def health() -> tuple[Any, ...]:
        return await _vendor_health((PRIMARY_VENDOR_ID, False), ("secondary", True))

    outcome = await SendWorker(
        primary,
        store,
        FakeBucket(),
        router=VendorRouter((PRIMARY_VENDOR_ID, "secondary")),
        health=health,
        gateways={PRIMARY_VENDOR_ID: primary},
    ).submit(chunk(), lane="realtime")
    assert outcome.value == "failed"
    assert primary.calls == 0
    assert store.begun == []


@pytest.mark.asyncio
async def test_safe_failover_does_not_refund_token_after_invoke() -> None:
    store = HistoryStore()
    store.failover_vendor = "secondary"
    primary = FakeGateway([VendorApiError(1002, "format")])
    secondary = FakeGateway(["task-b"])
    bucket = FakeBucket()

    async def health() -> tuple[Any, ...]:
        return await _vendor_health((PRIMARY_VENDOR_ID, True), ("secondary", True))

    await SendWorker(
        primary,
        store,
        bucket,
        registry=two_vendor_registry(),
        router=VendorRouter((PRIMARY_VENDOR_ID, "secondary")),
        health=health,
        gateways={PRIMARY_VENDOR_ID: primary, "secondary": secondary},
    ).submit(chunk(), lane="realtime")
    assert primary.calls == 1
    assert secondary.calls == 1
    assert bucket.refunds == 0
    assert bucket.acquires == 2
