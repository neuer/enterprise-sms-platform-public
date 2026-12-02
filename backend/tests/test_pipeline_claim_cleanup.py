"""Owner 取得后的拒绝、取消与清理异常必须收敛自己的租约。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.core.apikey import ApiAppContext
from app.services.app_ratelimit import ApplicationRateLimitExceeded
from app.services.pipeline import PipelineConfig, SendPipeline, SendRequest
from app.services.send_admission import SendAdmissionRejected
from tests.test_send_pipeline import (
    FakeIdempotency,
    FakePublisher,
    FakeStore,
    FakeUsageLedger,
    crypto,
)


def pipeline(idem: Any, **kwargs: Any) -> SendPipeline:
    return SendPipeline(usage_ledger=FakeUsageLedger(),
        store=FakeStore(),
        idempotency=idem,
        crypto=crypto(),


        publisher=FakePublisher(),
        config=PipelineConfig(),
        **kwargs,
    )


APP = ApiAppContext(7, "app", "研发部", frozenset({"notice"}))
REQUEST = SendRequest("notice", ("13800138000",), content="通知", biz_id="cleanup")


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["admission", "limit", "cancel", "create"])
async def test_pre_heartbeat_failure_releases_owner(
    stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    idem = FakeIdempotency()
    service = pipeline(idem)
    error: BaseException
    if stage == "admission":
        error = SendAdmissionRejected("closed", "test", 30)
    elif stage == "limit":
        error = ApplicationRateLimitExceeded("rate limited")
    elif stage == "cancel":
        error = asyncio.CancelledError()
    else:
        error = RuntimeError("task creation failed")

    async def fail(*_args: Any, **_kwargs: Any) -> None:
        raise error

    if stage == "create":
        captured = []

        def fail_create(coro: Any) -> None:
            captured.append(coro)
            raise error

        monkeypatch.setattr(asyncio, "create_task", fail_create)
    else:
        monkeypatch.setattr(
            service, "_consume_request_limit" if stage == "limit" else "_authorize_new_send", fail
        )
    with pytest.raises(type(error)) as raised:
        await service.accept(APP, REQUEST)
    assert raised.value is error
    assert idem.released == ["claim-token"]
    if stage == "create":
        assert len(captured) == 1 and captured[0].cr_frame is None


@pytest.mark.asyncio
async def test_heartbeat_and_release_errors_preserve_original(
    caplog: pytest.LogCaptureFixture,
) -> None:
    entered = asyncio.Event()
    stopped = asyncio.Event()
    error = ValueError("original business error")

    class BrokenCleanup(FakeIdempotency):
        async def heartbeat(self, *_args: Any) -> None:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
                raise RuntimeError("sensitive heartbeat detail")

        async def release(self, *_args: Any) -> None:
            assert stopped.is_set()
            self.released.append("attempted")
            raise RuntimeError("sensitive release detail")

    idem = BrokenCleanup()
    service = pipeline(idem)

    async def business(*_args: Any, **_kwargs: Any) -> None:
        await entered.wait()
        raise error

    service._accept_claimed = business
    with pytest.raises(ValueError) as raised:
        await service.accept(APP, REQUEST)
    assert raised.value is error
    assert idem.released == ["attempted"]
    assert "heartbeat stop unavailable" in caplog.text
    assert "claim release unavailable" in caplog.text
    assert "sensitive" not in caplog.text


@pytest.mark.asyncio
async def test_cancellation_during_release_waits_for_owned_cleanup() -> None:
    release_entered, finish = asyncio.Event(), asyncio.Event()

    class BlockingRelease(FakeIdempotency):
        async def release(self, *_args: Any) -> None:
            release_entered.set()
            await finish.wait()
            self.released.append("finished")

    idem = BlockingRelease()
    owner = asyncio.create_task(pipeline(idem).accept(APP, REQUEST))
    await release_entered.wait()
    owner.cancel()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert idem.released == ["finished"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["frequency", "quota"])
async def test_cancellation_in_frequency_or_quota_releases_usage_and_inflight(
    stage: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from uuid import UUID

    from app.services.usage_ledger import UsageReservation

    reservation_id = UUID("11111111-2222-4333-8444-555555555555")
    release_entered = asyncio.Event()
    finish_release = asyncio.Event()
    usage_releases: list[tuple[UUID, str]] = []
    inflight_releases: list[tuple[int, int, int]] = []

    class TrackingLedger(FakeUsageLedger):
        async def start_reservation(self, **_kwargs: Any) -> UsageReservation:
            return UsageReservation(reservation_id, reused=False)

        async def allow_frequency_many(self, *_args: Any, **kwargs: Any) -> list[bool]:
            if stage == "frequency":
                raise asyncio.CancelledError
            return [True] * len(kwargs["items"])

        async def reserve_quota(self, *_args: Any, **_kwargs: Any) -> None:
            if stage == "quota":
                raise asyncio.CancelledError

        async def request_unlinked_release(
            self, reservation_id: UUID, *, event_id: str
        ) -> bool:
            release_entered.set()
            await finish_release.wait()
            usage_releases.append((reservation_id, event_id))
            return True

    class TrackingStore(FakeStore):
        async def release_unbound_acceptance_reservation(
            self, reservation_id: int, generation: int, app_id: int
        ) -> bool:
            inflight_releases.append((reservation_id, generation, app_id))
            return True

    idem = FakeIdempotency()
    service = SendPipeline(
        usage_ledger=TrackingLedger(),
        store=TrackingStore(),
        idempotency=idem,
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )

    async def fake_inflight(*_args: Any, **_kwargs: Any) -> object:
        return SimpleNamespace(id=42, generation=3)

    monkeypatch.setattr(service, "_enforce_in_flight", fake_inflight)
    verify_app = ApiAppContext(7, "app", "研发部", frozenset({"verify"}))
    verify_req = SendRequest("verify", ("13800138000",), content="验证码123456", biz_id="cancel-1")

    task = asyncio.create_task(service.accept(verify_app, verify_req))
    await release_entered.wait()
    # 清理过程中再次注入取消，shield 仍必须保住释放完成。
    task.cancel()
    finish_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert usage_releases == [(reservation_id, f"usage:{reservation_id}:acceptance-failed")]
    assert inflight_releases == [(42, 3, 7)]
    assert idem.released == ["claim-token"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "reused", "existing_batch", "expected_usage", "expected_inflight"),
    [
        ("UNKNOWN", False, None, [], []),
        ("BOUND_TO_CONFLICTING_BATCH", False, None, [], []),
        (
            "BOUND_TO_EXPECTED_BATCH",
            False,
            None,
            ["idempotent-reuse"],
            [],
        ),
        ("BOUND_TO_EXPECTED_BATCH", True, None, [], []),
        (
            "UNBOUND",
            False,
            None,
            ["acceptance-failed"],
            [(42, 3, 7)],
        ),
        (
            "UNBOUND",
            False,
            "existing-batch-001",
            ["idempotent-reuse"],
            [(42, 3, 7)],
        ),
    ],
)
async def test_cancelled_save_arbitrates_before_deciding_release(
    kind: str,
    reused: bool,
    existing_batch: str | None,
    expected_usage: list[str],
    expected_inflight: list[tuple[int, int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from uuid import UUID

    from app.services.usage_ledger import UsageReservation

    reservation_uuid = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
    usage_releases: list[str] = []
    inflight_releases: list[tuple[int, int, int]] = []
    arbitrating = asyncio.Event()
    finish_arbitration = asyncio.Event()

    class TrackingLedger(FakeUsageLedger):
        async def start_reservation(self, **_kwargs: Any) -> UsageReservation:
            return UsageReservation(reservation_uuid, reused=reused)

        async def request_unlinked_release(
            self, reservation_id: UUID, *, event_id: str
        ) -> bool:
            assert reservation_id == reservation_uuid
            usage_releases.append(event_id.rsplit(":", 1)[-1])
            return True

    class CancellingStore(FakeStore):
        async def save(self, _command: Any) -> Any:
            raise asyncio.CancelledError

        async def release_unbound_acceptance_reservation(
            self, reservation_id: int, generation: int, app_id: int
        ) -> bool:
            inflight_releases.append((reservation_id, generation, app_id))
            return True

    class LookupAfterSaveIdempotency(FakeIdempotency):
        def __init__(self) -> None:
            super().__init__()
            self.save_lookup = False

        async def lookup(self, scope: Any, biz_id: str) -> str | None:
            if self.save_lookup:
                return existing_batch
            return await super().lookup(scope, biz_id)

    idem = LookupAfterSaveIdempotency()
    service = SendPipeline(
        usage_ledger=TrackingLedger(),
        store=CancellingStore(),
        idempotency=idem,
        crypto=crypto(),
        publisher=FakePublisher(),
        config=PipelineConfig(),
    )

    async def fake_inflight(*_args: Any, **_kwargs: Any) -> object:
        return SimpleNamespace(id=42, generation=3)

    async def fake_resolve(**_kwargs: Any) -> object:
        idem.save_lookup = True
        arbitrating.set()
        await finish_arbitration.wait()
        return SimpleNamespace(kind=kind, batch_no="expected-batch")

    async def fake_same_request(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(service, "_enforce_in_flight", fake_inflight)
    monkeypatch.setattr(service, "_resolve_acceptance_commit", fake_resolve)
    monkeypatch.setattr(service, "ensure_same_request", fake_same_request)

    task = asyncio.create_task(service.accept(APP, REQUEST))
    await arbitrating.wait()
    task.cancel()
    finish_arbitration.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert usage_releases == expected_usage
    assert inflight_releases == expected_inflight
    assert idem.released == ["claim-token"]
