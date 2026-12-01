"""SendWorker 的确定性厂商错误处置、故障切换认领与外呼前中止结算。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from app.tasks.send.contracts import (
    ChunkPayload,
    ChunkStore,
    FinalizeReport,
    SubmitOutcome,
    followup_allowed,
    submit_outcome_from_finalize,
)
from app.vendor.failover import (
    InvokeClaim,
    InvokeClaimKind,
    NextAction,
    followup_for_policy,
)
from app.vendor.routing import (
    PRIMARY_VENDOR_ID,
    RouteRequest,
    VendorAttempt,
    VendorHealth,
    VendorRouter,
)
from app.vendor.zhihui import VendorApiError


class _SendErrorAndFailoverMixin:
    """承载确定性 API 错误策略、安全拒绝切换认领与外呼前中止恢复。"""

    store: ChunkStore
    router: VendorRouter

    if TYPE_CHECKING:
        async def _record_failure(self, chunk: ChunkPayload, code: int) -> None: ...

        async def _record_attempt(
            self,
            chunk: ChunkPayload,
            *,
            vendor_id: str,
            generation: int,
            outcome: str,
            safe_to_failover: bool = False,
            vendor_code: int | None = None,
        ) -> None: ...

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
        ) -> FinalizeReport | None: ...

        async def _preflight_before_invoke(
            self,
            chunk: ChunkPayload,
            lane: Literal["realtime", "bulk"],
            vendor_id: str,
        ) -> SubmitOutcome | None: ...

        async def _token(
            self,
            lane: Literal["realtime", "bulk"],
            vendor_id: str = PRIMARY_VENDOR_ID,
        ) -> int | None: ...

        async def _refund_token(
            self,
            lease_epoch: int,
            vendor_id: str = PRIMARY_VENDOR_ID,
        ) -> None: ...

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
        ) -> SubmitOutcome: ...

        async def submit(
            self,
            chunk: ChunkPayload,
            *,
            lane: Literal["realtime", "bulk"],
            allow_split: bool = True,
        ) -> SubmitOutcome: ...

    async def _apply_terminal_api_error(
        self,
        chunk: ChunkPayload,
        error: VendorApiError,
        *,
        persist_chunk: bool = True,
    ) -> SubmitOutcome:
        policy = error.policy
        if policy.balance_blocked:
            if persist_chunk:
                await self.store.balance_blocked(chunk.batch_id, chunk.chunk_id)
            await self.store.pause_queues(error.code)
            await self._record_failure(chunk, error.code)
            return SubmitOutcome.PAUSED
        if policy.delay_s is not None:
            if persist_chunk:
                await self.store.delay(chunk.chunk_id, error.code, policy.delay_s)
            return SubmitOutcome.DELAYED
        if policy.pause_queues:
            if persist_chunk:
                await self.store.pause_blocked(chunk.chunk_id, error.code)
            await self.store.pause_queues(error.code)
            await self._record_failure(chunk, error.code)
            return SubmitOutcome.PAUSED
        if persist_chunk:
            await self.store.mark_failed(
                chunk.chunk_id,
                error.code,
                error.safe_message,
            )
        await self._record_failure(chunk, error.code)
        return SubmitOutcome.FAILED

    async def _persist_attempt(
        self,
        chunk: ChunkPayload,
        *,
        vendor_id: str,
        generation: int,
        outcome: str,
        attempt_id: int | None = None,
        safe_to_failover: bool = False,
        vendor_code: int | None = None,
    ) -> None:
        completer = getattr(self.store, "complete_vendor_attempt", None)
        if attempt_id is not None and completer is not None:
            await completer(
                attempt_id,
                outcome=outcome,
                safe_to_failover=safe_to_failover,
                vendor_code=vendor_code,
            )
            return
        await self._record_attempt(
            chunk,
            vendor_id=vendor_id,
            generation=generation,
            outcome=outcome,
            safe_to_failover=safe_to_failover,
            vendor_code=vendor_code,
        )

    def _route_request(
        self,
        chunk: ChunkPayload,
        attempts: tuple[VendorAttempt, ...],
        health: tuple[VendorHealth, ...],
    ) -> RouteRequest:
        return RouteRequest(
            registered=self.router.registered_ids(),
            attempts=attempts,
            health=health,
            category=chunk.category,
            policy_version=chunk.route_policy_version,
        )

    async def _handle_terminal_api_error(
        self,
        chunk: ChunkPayload,
        error: VendorApiError,
        *,
        lane: Literal["realtime", "bulk"],
        vendor_id: str,
        generation: int,
        attempt_id: int | None,
        allow_split: bool,
        retry_index: int,
    ) -> SubmitOutcome:
        policy = error.policy
        if policy.retry_delays_s and retry_index < len(policy.retry_delays_s):
            delay = policy.retry_delays_s[retry_index]
            report = await self._finalize_invoke(
                chunk,
                vendor_id=vendor_id,
                generation=generation,
                attempt_id=attempt_id,
                result="retry_scheduled",
                vendor_code=error.code,
                retry_delay_s=delay,
                expected_retry_count=retry_index,
            )
            if report is not None:
                return submit_outcome_from_finalize(report, SubmitOutcome.RETRY_SCHEDULED)
            if not await self.store.schedule_retry(
                chunk.chunk_id,
                error.code,
                retry_index,
                delay,
            ):
                return SubmitOutcome.STALE
            await self._persist_attempt(
                chunk,
                vendor_id=vendor_id,
                generation=generation,
                outcome="retry_scheduled",
                attempt_id=attempt_id,
                vendor_code=error.code,
            )
            return SubmitOutcome.RETRY_SCHEDULED
        if (
            policy.shrink_batch_once
            and allow_split
            and len(chunk.phones) > 1
            and chunk.parent_chunk_id is None
        ):
            children = await self.store.split_once(chunk)
            if children:
                for child in children:
                    await self.submit(child, lane=lane, allow_split=False)
                return SubmitOutcome.SPLIT
            return SubmitOutcome.STALE
        if policy.delay_s is not None:
            report = await self._finalize_invoke(
                chunk,
                vendor_id=vendor_id,
                generation=generation,
                attempt_id=attempt_id,
                result="delayed",
                vendor_code=error.code,
                retry_delay_s=policy.delay_s,
            )
            if report is not None:
                return submit_outcome_from_finalize(report, SubmitOutcome.DELAYED)
            await self.store.delay(chunk.chunk_id, error.code, policy.delay_s)
            await self._persist_attempt(
                chunk,
                vendor_id=vendor_id,
                generation=generation,
                outcome="delayed",
                attempt_id=attempt_id,
                vendor_code=error.code,
            )
            return SubmitOutcome.DELAYED
        hold_like = followup_for_policy(policy, vendor_code=error.code) == "hold"
        report = await self._finalize_invoke(
            chunk,
            vendor_id=vendor_id,
            generation=generation,
            attempt_id=attempt_id,
            result="paused" if hold_like else "rejected",
            vendor_code=error.code,
            safe_to_failover=policy.safe_to_failover,
            balance_blocked=policy.balance_blocked,
        )
        if report is None:
            await self._persist_attempt(
                chunk,
                vendor_id=vendor_id,
                generation=generation,
                outcome="paused" if hold_like else "rejected",
                attempt_id=attempt_id,
                safe_to_failover=policy.safe_to_failover,
                vendor_code=error.code,
            )
            return await self._apply_terminal_api_error(chunk, error, persist_chunk=True)
        if not followup_allowed(report):
            return submit_outcome_from_finalize(
                report,
                SubmitOutcome.PAUSED if hold_like else SubmitOutcome.FAILED,
            )
        if hold_like or report.next_action in {
            NextAction.RETRYING.value,
            NextAction.BALANCE_BLOCKED.value,
        }:
            await self.store.pause_queues(error.code)
            await self._record_failure(chunk, error.code)
            return SubmitOutcome.PAUSED
        if report.next_action == NextAction.FAILOVER_PENDING.value:
            claim, _next_vendor, lease_epoch = await self._claim_persisted_failover(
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
        if report.next_action == NextAction.FAILED.value:
            await self._record_failure(chunk, error.code)
            return SubmitOutcome.FAILED
        return await self._apply_terminal_api_error(chunk, error, persist_chunk=False)

    async def _claim_persisted_failover(
        self,
        chunk: ChunkPayload,
        *,
        lane: Literal["realtime", "bulk"],
        report: FinalizeReport,
    ) -> tuple[InvokeClaim, str, int | None]:
        """令牌之后才 CAS；拒绝时必须尚未外呼。"""

        vendor_id = report.next_vendor
        if vendor_id is None or report.previous_attempt_id is None:
            return (
                InvokeClaim(InvokeClaimKind.DENIED, reason="missing_next_action"),
                PRIMARY_VENDOR_ID,
                None,
            )
        preflight = await self._preflight_before_invoke(chunk, lane, vendor_id)
        if preflight is not None:
            return (
                InvokeClaim(InvokeClaimKind.DENIED, reason=f"preflight_{preflight.value}"),
                vendor_id,
                None,
            )
        lease_epoch = await self._token(lane, vendor_id)
        if lease_epoch is None:
            return InvokeClaim(InvokeClaimKind.DENIED, reason="token_unavailable"), vendor_id, None
        authorized = False
        try:
            preflight = await self._preflight_before_invoke(chunk, lane, vendor_id)
            if preflight is not None:
                claim = InvokeClaim(InvokeClaimKind.DENIED, reason=f"preflight_{preflight.value}")
            else:
                claim = await self.store.claim_next_vendor_invoke(
                    chunk.chunk_id,
                    expected_route_generation=int(
                        report.route_generation or chunk.route_generation
                    ),
                    previous_attempt_id=int(report.previous_attempt_id),
                    expected_next_vendor=vendor_id,
                    expected_route_policy_version=int(
                        report.route_policy_version or chunk.route_policy_version
                    ),
                )
            authorized = claim.kind is InvokeClaimKind.AUTHORIZED
        finally:
            if not authorized:
                await self._refund_token(lease_epoch, vendor_id)
        return claim, vendor_id, lease_epoch

    async def _abort_before_http(
        self,
        chunk: ChunkPayload,
        vendor_id: str,
        generation: int,
        attempt_id: int | None,
        lease_epoch: int | None,
        outcome: SubmitOutcome,
    ) -> SubmitOutcome:
        """已获授权但尚未外呼：按 attempt/generation 原子结算，再返还未用令牌。"""

        try:
            report = await self._finalize_invoke(
                chunk,
                vendor_id=vendor_id,
                generation=generation,
                attempt_id=attempt_id,
                result="rejected" if outcome is SubmitOutcome.REJECTED else "paused",
            )
            if report is not None:
                return submit_outcome_from_finalize(report, outcome)
            if attempt_id is not None:
                return SubmitOutcome.UNCERTAIN
            await self.store.release_control_claim(chunk.chunk_id)
            return outcome
        finally:
            if lease_epoch is not None:
                await self._refund_token(lease_epoch, vendor_id)
