"""realtime/bulk 共用的厂商提交状态机。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import UUID

from app.core.ratelimit import TokenBucket
from app.core.runtime_resources import redis_client
from app.core.worker_runtime import run_worker_async
from app.services.alert_repository import SqlAlertService
from app.services.category import DEFAULT_MARKET_WINDOW, coerce_market_dispatch
from app.services.crypto import CryptoService
from app.services.dispatch_blacklist import DispatchAction, phones_for_invoke
from app.services.outbox import OutboxClaim, OutboxDeferred, OutboxExecutor
from app.services.outbox_repository import SqlOutboxRepository
from app.services.vendor_alert import RedisVendorAlertMonitor, VendorAlertRedis
from app.settings import Settings, get_settings
from app.tasks import celery_app
from app.tasks.send.contracts import (
    SUBMIT_OUTCOME_LABELS,
    Bucket,
    ChunkPayload,
    ChunkStore,
    ChunkTaskResult,
    FinalizeKind,
    FinalizeReport,
    Gateway,
    NoopVendorAlertMonitor,
    SendQueuePaused,
    SubmissionClaim,
    SubmissionClaimStatus,
    SubmitOutcome,
    VendorAlertMonitor,
    batch_plan_metrics,
    chunk_result_metrics,
    classify_finalize_conflict,
    followup_allowed,
    submit_outcome_from_finalize,
)
from app.tasks.send.error_handling import _SendErrorAndFailoverMixin
from app.vendor.failover import (
    InvokeClaimKind,
    NextAction,
    vendor_matches_route,
)
from app.vendor.routing import (
    PRIMARY_VENDOR_ID,
    ROUTE_POLICY_VERSION,
    VendorAttempt,
    VendorHealth,
    VendorRecord,
    VendorRouter,
    default_vendor_registry,
)
from app.vendor.zhihui import (
    VendorApiError,
    VendorProtocolError,
    VendorTransportError,
    ZhihuiClient,
)

LOGGER = logging.getLogger(__name__)

__all__ = [
    "PRIMARY_VENDOR_ID",
    "ROUTE_POLICY_VERSION",
    "SUBMIT_OUTCOME_LABELS",
    "Bucket",
    "ChunkPayload",
    "ChunkStore",
    "ChunkTaskResult",
    "FinalizeKind",
    "FinalizeReport",
    "Gateway",
    "NoopVendorAlertMonitor",
    "SendQueuePaused",
    "SendWorker",
    "SubmissionClaim",
    "SubmissionClaimStatus",
    "SubmitOutcome",
    "VendorAlertMonitor",
    "batch_plan_metrics",
    "chunk_result_metrics",
    "classify_finalize_conflict",
    "followup_allowed",
    "process_batch",
    "process_chunk",
    "submit_outcome_from_finalize",
]


class SendWorker(_SendErrorAndFailoverMixin):
    """执行单分片提交；transport 异常永不进入任何自动重试分支。"""

    def __init__(
        self,
        gateway: Gateway,
        store: ChunkStore,
        bucket: Bucket,
        *,
        monitor: VendorAlertMonitor | None = None,
        vendor_qps: int = 5,
        reserved_realtime_qps: int = 2,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
        gateways: Mapping[str, Gateway] | None = None,
        router: VendorRouter | None = None,
        health: Callable[[], Awaitable[tuple[VendorHealth, ...]]] | None = None,
        registry: tuple[VendorRecord, ...] | None = None,
        market_window: Callable[[], Awaitable[str]] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.gateway = gateway
        self.store = store
        self.bucket = bucket
        self.gateways = dict(gateways or {})
        self.router = router or VendorRouter()
        self.health = health
        self.registry = registry or default_vendor_registry()
        self.monitor = monitor or NoopVendorAlertMonitor()
        self.vendor_qps = vendor_qps
        self.reserved_realtime_qps = reserved_realtime_qps
        self.sleeper = sleeper
        self.market_window = market_window
        self.clock = clock
        self.market_defer_until: datetime | None = None

    async def _record_failure(self, chunk: ChunkPayload, code: int) -> None:
        try:
            await self.monitor.record_failure(
                code=code,
                chunk_id=chunk.chunk_id,
                batch_id=chunk.batch_id,
            )
        except Exception as exc:
            LOGGER.error(
                "vendor failure monitor unavailable",
                extra={"error_type": type(exc).__name__, "vendor_code": code},
            )

    async def _record_success(self) -> None:
        try:
            await self.monitor.record_success()
        except Exception as exc:
            LOGGER.error(
                "vendor success monitor unavailable",
                extra={"error_type": type(exc).__name__},
            )

    async def _token(
        self,
        lane: Literal["realtime", "bulk"],
        vendor_id: str = PRIMARY_VENDOR_ID,
    ) -> int | None:
        while True:
            lease_epoch = await self.bucket.acquire(
                lane=lane,
                vendor_qps=self.vendor_qps,
                reserved_realtime_qps=self.reserved_realtime_qps,
                vendor_id=vendor_id,
            )
            if lease_epoch is not None:
                return lease_epoch
            # 等令牌期间可能发生熔断暂停；每轮复查，暂停即停发（#349）。
            if await self.store.is_paused(lane):
                return None
            await self.sleeper(0.05)

    async def _refund_token(
        self,
        lease_epoch: int,
        vendor_id: str = PRIMARY_VENDOR_ID,
    ) -> None:
        try:
            await self.bucket.refund(
                vendor_qps=self.vendor_qps,
                lease_epoch=lease_epoch,
                vendor_id=vendor_id,
            )
        except Exception as exc:
            LOGGER.error(
                "vendor token refund unavailable",
                extra={"error_type": type(exc).__name__},
            )

    async def _preflight_before_invoke(
        self,
        chunk: ChunkPayload,
        lane: Literal["realtime", "bulk"],
        vendor_id: str,
    ) -> SubmitOutcome | None:
        """初次、重试和备用外呼共用检查；令牌等待后必须重新执行。"""

        if await self.store.is_paused(lane):
            return SubmitOutcome.PAUSED
        try:
            self._gateway_for(vendor_id)
        except LookupError:
            return SubmitOutcome.PAUSED
        record = next((item for item in self.registry if item.vendor_id == vendor_id), None)
        adapters = frozenset((*self.gateways, PRIMARY_VENDOR_ID))
        if record is None or not vendor_matches_route(
            record, category=chunk.category, adapter_ids=adapters
        ):
            return SubmitOutcome.PAUSED
        health = await self._health_snapshot(platform_paused=False)
        if not any(item.vendor_id == vendor_id and item.available for item in health):
            return SubmitOutcome.PAUSED
        if chunk.category == "market" and not chunk.is_test:
            window = await self.market_window() if self.market_window else DEFAULT_MARKET_WINDOW
            state, _, self.market_defer_until = coerce_market_dispatch(self.clock(), window, None)
            if state != "queued":
                return SubmitOutcome.PAUSED
        return None

    async def _claim_after_token(
        self,
        chunk: ChunkPayload,
        lane: Literal["realtime", "bulk"],
        retry_index: int,
        lease_epoch: int,
        vendor_id: str = PRIMARY_VENDOR_ID,
    ) -> SubmissionClaimStatus:
        decision = await phones_for_invoke(self.store, chunk)
        if decision.action is not DispatchAction.SEND or not decision.eligible_phones:
            return SubmissionClaimStatus.STALE
        claim = await self.store.claim_submission(chunk.chunk_id, retry_index)
        return claim.status

    def _gateway_for(self, vendor_id: str) -> Gateway:
        mapped = self.gateways.get(vendor_id)
        if mapped is not None:
            return mapped
        if vendor_id == PRIMARY_VENDOR_ID:
            return self.gateway
        raise LookupError(vendor_id)

    async def _load_attempts(self, chunk: ChunkPayload) -> tuple[VendorAttempt, ...]:
        loader = getattr(self.store, "list_vendor_attempts", None)
        if loader is None:
            return ()
        return tuple(await loader(chunk.chunk_id))

    async def _health_snapshot(self, *, platform_paused: bool) -> tuple[VendorHealth, ...]:
        if self.health is not None:
            snapshot = await self.health()
        else:
            snapshot = tuple(
                VendorHealth(vendor_id, available=True)
                for vendor_id in self.router.registered_ids()
            )
        if not platform_paused:
            return snapshot
        return tuple(
            VendorHealth(
                item.vendor_id,
                available=item.available and item.vendor_id != PRIMARY_VENDOR_ID,
                pause_reason="platform_paused"
                if item.vendor_id == PRIMARY_VENDOR_ID
                else item.pause_reason,
            )
            for item in snapshot
        )

    async def _record_attempt(
        self,
        chunk: ChunkPayload,
        *,
        vendor_id: str,
        generation: int,
        outcome: str,
        safe_to_failover: bool = False,
        vendor_code: int | None = None,
    ) -> None:
        recorder = getattr(self.store, "record_vendor_attempt", None)
        if recorder is None:
            return
        await recorder(
            chunk.chunk_id,
            vendor_id=vendor_id,
            generation=generation,
            outcome=outcome,
            safe_to_failover=safe_to_failover,
            vendor_code=vendor_code,
        )

    async def _finalize_invoke(
        self,
        chunk: ChunkPayload,
        *,
        vendor_id: str,
        generation: int,
        attempt_id: int | None,
        result: str,
        vendor_task_id: str | None = None,
        vendor_code: int | None = None,
        safe_to_failover: bool = False,
        retry_delay_s: int | None = None,
        expected_retry_count: int | None = None,
        balance_blocked: bool = False,
    ) -> FinalizeReport | None:
        """有 invoking 行时走原子终结；COMMIT 不确定时回读数据库事实。"""

        if attempt_id is None:
            return None
        try:
            return await self.store.finalize_vendor_attempt(
                attempt_id,
                chunk.chunk_id,
                expected_generation=generation,
                result=result,
                vendor_task_id=vendor_task_id,
                vendor_code=vendor_code,
                safe_to_failover=safe_to_failover,
                retry_delay_s=retry_delay_s,
                expected_retry_count=expected_retry_count,
                batch_id=chunk.batch_id,
                balance_blocked=balance_blocked,
            )
        except Exception:
            loader = getattr(self.store, "load_authoritative_next_action", None)
            if loader is None:
                raise
            reloaded = await loader(
                chunk.chunk_id,
                attempt_id=attempt_id,
                expected_generation=generation,
            )
            if reloaded is None:
                return None
            if not isinstance(reloaded, FinalizeReport):
                raise
            return reloaded

    async def submit(
        self,
        chunk: ChunkPayload,
        *,
        lane: Literal["realtime", "bulk"],
        allow_split: bool = True,
    ) -> SubmitOutcome:
        self.market_defer_until = None
        retry_index = chunk.retry_count
        attempts = list(await self._load_attempts(chunk))
        claimed = False
        lease_epoch: int | None = None
        if chunk.status == "failover_pending":
            report = FinalizeReport(
                FinalizeKind.APPLIED,
                "rejected",
                next_action=NextAction.FAILOVER_PENDING.value,
                next_vendor=chunk.next_vendor,
                route_generation=chunk.route_generation,
                previous_attempt_id=chunk.failover_from_attempt_id,
                route_policy_version=chunk.route_policy_version,
                chunk_status="failover_pending",
            )
            claim, next_vendor, lease_epoch = await self._claim_persisted_failover(
                chunk,
                lane=lane,
                report=report,
            )
            if claim.kind is InvokeClaimKind.DENIED and claim.reason in {
                "token_unavailable",
                "preflight_paused",
            }:
                return SubmitOutcome.PAUSED
            if claim.kind is InvokeClaimKind.DENIED and claim.reason == "preflight_rejected":
                return SubmitOutcome.REJECTED
            if claim.kind is InvokeClaimKind.ALREADY_HANDLED:
                return SubmitOutcome.STALE
            if claim.kind is not InvokeClaimKind.AUTHORIZED or claim.authorization is None:
                return SubmitOutcome.UNCERTAIN
            return await self._invoke_authorized(
                chunk,
                lane=lane,
                vendor_id=claim.authorization.vendor_id,
                generation=claim.authorization.generation,
                attempt_id=claim.authorization.attempt_id,
                allow_split=allow_split,
                retry_index=retry_index,
                lease_epoch=lease_epoch,
            )
        while True:
            platform_paused = await self.store.is_paused(lane)
            if platform_paused:
                return SubmitOutcome.PAUSED
            health = await self._health_snapshot(platform_paused=platform_paused)
            decision = self.router.decide(self._route_request(chunk, tuple(attempts), health))
            if decision.action == "terminal_uncertain":
                return SubmitOutcome.UNCERTAIN
            if decision.action != "invoke" or decision.vendor_id is None:
                if not claimed:
                    if platform_paused or decision.action in {"hold", "exhausted"}:
                        return SubmitOutcome.PAUSED
                    return SubmitOutcome.FAILED
                return SubmitOutcome.FAILED
            vendor_id = decision.vendor_id
            generation = decision.generation
            try:
                self._gateway_for(vendor_id)
            except LookupError:
                await self._record_attempt(
                    chunk,
                    vendor_id=vendor_id,
                    generation=generation,
                    outcome="cancelled_before_invoke",
                )
                return SubmitOutcome.FAILED
            if not claimed:
                preflight = await self._preflight_before_invoke(chunk, lane, vendor_id)
                if preflight is not None:
                    return preflight
                lease_epoch = await self._token(lane, vendor_id)
                if lease_epoch is None:
                    return SubmitOutcome.PAUSED
                submission_claimed = False
                try:
                    preflight = await self._preflight_before_invoke(chunk, lane, vendor_id)
                    if preflight is not None:
                        return preflight
                    claim_status = await self._claim_after_token(
                        chunk,
                        lane,
                        retry_index,
                        lease_epoch,
                        vendor_id,
                    )
                    submission_claimed = claim_status is SubmissionClaimStatus.CLAIMED
                finally:
                    if not submission_claimed:
                        await self._refund_token(lease_epoch, vendor_id)
                if claim_status is not SubmissionClaimStatus.CLAIMED:
                    return SubmitOutcome.STALE
                claimed = True
            begin = getattr(self.store, "begin_vendor_invoke", None)
            attempt_id: int | None = None
            if begin is not None:
                try:
                    started = await begin(
                        chunk.chunk_id,
                        vendor_id=vendor_id,
                        adapter_id=vendor_id,
                        reason=decision.reason,
                    )
                except RuntimeError:
                    return SubmitOutcome.UNCERTAIN
                attempt_id = int(started["id"]) if isinstance(started, dict) else int(started.id)
                generation = (
                    int(started["generation"])
                    if isinstance(started, dict)
                    else int(started.generation)
                )
            return await self._invoke_authorized(
                chunk,
                lane=lane,
                vendor_id=vendor_id,
                generation=generation,
                attempt_id=attempt_id,
                allow_split=allow_split,
                retry_index=retry_index,
                lease_epoch=lease_epoch,
            )

    async def _invoke_authorized(
        self,
        chunk: ChunkPayload,
        *,
        lane: Literal["realtime", "bulk"],
        vendor_id: str,
        generation: int,
        attempt_id: int | None,
        allow_split: bool,
        retry_index: int,
        lease_epoch: int | None = None,
    ) -> SubmitOutcome:
        try:
            preflight = await self._preflight_before_invoke(chunk, lane, vendor_id)
        except (Exception, asyncio.CancelledError):
            try:
                await self._abort_before_http(
                    chunk, vendor_id, generation, attempt_id, lease_epoch, SubmitOutcome.PAUSED
                )
            except (Exception, asyncio.CancelledError) as cleanup_error:
                LOGGER.error(
                    "pre-invoke cleanup unavailable",
                    extra={"error_type": type(cleanup_error).__name__},
                )
            raise
        if preflight is not None:
            return await self._abort_before_http(
                chunk, vendor_id, generation, attempt_id, lease_epoch, preflight
            )
        try:
            gateway = self._gateway_for(vendor_id)
        except LookupError:
            report = await self._finalize_invoke(
                chunk,
                vendor_id=vendor_id,
                generation=generation,
                attempt_id=attempt_id,
                result="failed",
            )
            if lease_epoch is not None:
                await self._refund_token(lease_epoch, vendor_id)
            return (
                submit_outcome_from_finalize(report, SubmitOutcome.FAILED)
                if report is not None
                else SubmitOutcome.FAILED
            )
        vendor_invoked = False
        try:
            decision = await phones_for_invoke(self.store, chunk)
            if decision.action is DispatchAction.FROZEN:
                return SubmitOutcome.STALE
            if decision.action is not DispatchAction.SEND or not decision.eligible_phones:
                outcome = (
                    SubmitOutcome.REJECTED
                    if decision.action is DispatchAction.EMPTY
                    else SubmitOutcome.PAUSED
                )
                return await self._abort_before_http(
                    chunk, vendor_id, generation, attempt_id, lease_epoch, outcome
                )
            # 厂商拒绝时也只能拆分本次实际获准下发的号码。
            if decision.eligible_phones != chunk.phones:
                chunk = replace(chunk, phones=decision.eligible_phones)
            vendor_invoked = True
            task_id = await gateway.send(
                chunk.phones,
                chunk.content,
                template_id=chunk.template_id,
                sign_name=chunk.sign_name,
                custom_id=chunk.custom_id,
            )
        except (VendorTransportError, VendorProtocolError):
            report = await self._finalize_invoke(
                chunk,
                vendor_id=vendor_id,
                generation=generation,
                attempt_id=attempt_id,
                result="uncertain",
            )
            if report is None:
                await self._persist_attempt(
                    chunk,
                    vendor_id=vendor_id,
                    generation=generation,
                    outcome="uncertain",
                    attempt_id=attempt_id,
                )
                await self.store.mark_uncertain(chunk.chunk_id)
                return SubmitOutcome.UNCERTAIN
            return submit_outcome_from_finalize(report, SubmitOutcome.UNCERTAIN)
        except VendorApiError as error:
            return await self._handle_terminal_api_error(
                chunk,
                error,
                lane=lane,
                vendor_id=vendor_id,
                generation=generation,
                attempt_id=attempt_id,
                allow_split=allow_split,
                retry_index=retry_index,
            )
        except (Exception, asyncio.CancelledError):
            if vendor_invoked:
                report = await self._finalize_invoke(
                    chunk,
                    vendor_id=vendor_id,
                    generation=generation,
                    attempt_id=attempt_id,
                    result="uncertain",
                )
                if report is None:
                    await self._persist_attempt(
                        chunk,
                        vendor_id=vendor_id,
                        generation=generation,
                        outcome="uncertain",
                        attempt_id=attempt_id,
                    )
                    await self.store.mark_uncertain(chunk.chunk_id)
            raise
        else:
            report = await self._finalize_invoke(
                chunk,
                vendor_id=vendor_id,
                generation=generation,
                attempt_id=attempt_id,
                result="submitted",
                vendor_task_id=task_id,
            )
            if report is not None:
                outcome = submit_outcome_from_finalize(report, SubmitOutcome.SUBMITTED)
                if outcome is SubmitOutcome.SUBMITTED:
                    await self._record_success()
                return outcome
            try:
                await self.store.mark_submitted(chunk.chunk_id, task_id)
            except Exception:
                await self._persist_attempt(
                    chunk,
                    vendor_id=vendor_id,
                    generation=generation,
                    outcome="uncertain",
                    attempt_id=attempt_id,
                )
                await self.store.mark_uncertain(chunk.chunk_id)
                return SubmitOutcome.UNCERTAIN
            await self._persist_attempt(
                chunk,
                vendor_id=vendor_id,
                generation=generation,
                outcome="submitted",
                attempt_id=attempt_id,
            )
            await self._record_success()
            return SubmitOutcome.SUBMITTED


if TYPE_CHECKING:
    from app.tasks.send_repository import ChunkControlRedis, SqlChunkStore

    class _SendControlRedis(ChunkControlRedis, VendorAlertRedis, Protocol):
        pass


async def _store_components() -> tuple[
    Settings,
    _SendControlRedis,
    SqlChunkStore,
    int,
    int,
    int,
]:
    """准备和发送共用当前存储配置；准备分片不构造厂商连接。"""
    from app.tasks.send_repository import SqlChunkStore

    settings = get_settings()
    crypto = CryptoService.from_settings(settings)
    redis: _SendControlRedis = redis_client(settings.redis_control_url)
    store = SqlChunkStore(crypto, settings, redis)
    batch_size, vendor_qps, reserved = await store.load_worker_config()
    return settings, redis, store, batch_size, vendor_qps, reserved


async def _components() -> tuple[SendWorker, SqlChunkStore, ZhihuiClient, int]:
    """按任务重读凭据及控制配置，仅复用本进程常驻 loop 的 HTTP 连接池。"""

    settings, redis, store, batch_size, vendor_qps, reserved = await _store_components()
    gateway = ZhihuiClient.from_settings(settings, shared_http=True)
    worker = SendWorker(
        gateway,
        store,
        TokenBucket(redis),
        monitor=RedisVendorAlertMonitor(redis, SqlAlertService(settings)),
        vendor_qps=vendor_qps,
        reserved_realtime_qps=reserved,
        gateways={PRIMARY_VENDOR_ID: gateway},
        market_window=store.load_market_window,
    )
    return worker, store, gateway, batch_size


async def _process_batch(batch_no: str) -> int:
    _settings, _redis, store, batch_size, _qps, _reserved = await _store_components()
    chunk_ids, _lane = await store.prepare_chunks(batch_no, batch_size)
    return len(chunk_ids)


async def _process_batch_event(batch_no: str, event_id: str) -> int:
    async def effect(claim: OutboxClaim) -> int:
        if claim.args != (batch_no,):
            raise ValueError("batch outbox args mismatch")
        return await _process_batch(batch_no)

    return await OutboxExecutor(SqlOutboxRepository()).run(
        UUID(event_id),
        expected_type="batch.ready",
        effect=effect,
    )


async def _run_chunk(
    chunk_id: int,
    *,
    fail_closed_on_pause: bool = False,
) -> ChunkTaskResult:
    worker, store, gateway, _ = await _components()
    try:
        loaded = await store.load_chunk(chunk_id)
        if loaded is None:
            return ChunkTaskResult(0, SubmitOutcome.NO_OP_ALREADY_TERMINAL)
        chunk, raw_lane = loaded
        lane: Literal["realtime", "bulk"] = "bulk" if raw_lane == "bulk" else "realtime"
        from app.services.runtime_heartbeat import touch_runtime_heartbeat

        await touch_runtime_heartbeat("send-bulk" if lane == "bulk" else "send-realtime")
        if await store.is_paused(lane):
            if fail_closed_on_pause:
                raise SendQueuePaused("send queue is paused")
            return ChunkTaskResult(0, SubmitOutcome.PAUSED)
        outcome = await worker.submit(chunk, lane=lane)
        if outcome is SubmitOutcome.SUBMITTED:
            await touch_runtime_heartbeat(
                "send-bulk" if lane == "bulk" else "send-realtime",
                success=True,
            )
        return ChunkTaskResult(
            1,
            outcome,
            worker.market_defer_until if outcome is SubmitOutcome.PAUSED else None,
        )
    finally:
        await gateway.aclose()


async def _process_chunk(chunk_id: int, *, fail_closed_on_pause: bool = False) -> ChunkTaskResult:
    result = await _run_chunk(chunk_id, fail_closed_on_pause=fail_closed_on_pause)
    if fail_closed_on_pause and result.outcome is SubmitOutcome.PAUSED:
        if result.next_attempt_at is not None:
            raise OutboxDeferred(result.next_attempt_at)
        raise SendQueuePaused("send queue is paused")
    return result


async def _process_chunk_event(chunk_id: int, event_id: str) -> ChunkTaskResult:
    async def effect(claim: OutboxClaim) -> ChunkTaskResult:
        if claim.args != (chunk_id,):
            raise ValueError("chunk outbox args mismatch")
        return await _process_chunk(chunk_id, fail_closed_on_pause=True)

    raw = await OutboxExecutor(SqlOutboxRepository()).run(
        UUID(event_id),
        expected_type="chunk.ready",
        effect=effect,
    )
    if isinstance(raw, ChunkTaskResult):
        return raw
    return ChunkTaskResult(1, SubmitOutcome.NO_OP_ALREADY_TERMINAL)


@celery_app.task(name="app.tasks.send.process_batch")  # type: ignore[untyped-decorator]
def process_batch(batch_no: str, outbox_event_id: str | None = None) -> dict[str, int]:
    """批次任务返回规划计数；不得把规划数解释为供应商 submitted。"""

    if outbox_event_id is None:
        planned = run_worker_async(_process_batch(batch_no))
    else:
        planned = run_worker_async(_process_batch_event(batch_no, outbox_event_id))
    return batch_plan_metrics(planned)


@celery_app.task(name="app.tasks.send.process_chunk")  # type: ignore[untyped-decorator]
def process_chunk(chunk_id: int, outbox_event_id: str | None = None) -> dict[str, int]:
    """chunk 任务返回诊断计数；Outbox 完成数仍由内部 int 效果决定。"""

    if outbox_event_id is None:
        result = run_worker_async(_run_chunk(chunk_id))
        return chunk_result_metrics(result)
    result = run_worker_async(_process_chunk_event(chunk_id, outbox_event_id))
    return chunk_result_metrics(result)
