"""发送 worker 单测共享的分片、网关、令牌桶与提交记录。"""

from __future__ import annotations

from typing import Any

from app.tasks.send import (
    ChunkPayload,
    FinalizeKind,
    FinalizeReport,
    SubmissionClaim,
    SubmissionClaimStatus,
)
from app.vendor.failover import InvokeAuthorization, InvokeClaim, InvokeClaimKind, NextAction
from app.vendor.routing import VendorAttempt


class FakeGateway:
    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = iter(outcomes)
        self.calls = 0

    async def send(self, *args: Any, **kwargs: Any) -> str:
        self.calls += 1
        outcome = next(self.outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return str(outcome)


class FakeBucket:
    def __init__(self) -> None:
        self.acquires = 0
        self.refunds = 0
        self.refund_epochs: list[int] = []

    async def acquire(self, **kwargs: Any) -> int | None:
        self.acquires += 1
        return 1000

    async def refund(self, *, lease_epoch: int, **kwargs: Any) -> None:
        self.refunds += 1
        self.refund_epochs.append(lease_epoch)


class FakeStore:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []
        self.failed_messages: list[str] = []
        self.split_chunks: list[ChunkPayload] = []
        self.claimed = True
        self.claim_counts: list[int] = []
        self.claim_result = SubmissionClaim(SubmissionClaimStatus.CLAIMED)
        self.paused = False
        self.attempt_seq = 0
        self.chunk_status = "submitting"
        self.failover_vendor: str | None = None
        self.claim_gate = None
        self.force_uncertain = False

    async def claim_submission(
        self,
        chunk_id: int,
        expected_retry_count: int,
    ) -> SubmissionClaim:
        self.claim_counts.append(expected_retry_count)
        self.events.append(("submitting", chunk_id))
        if not self.claimed:
            return SubmissionClaim(SubmissionClaimStatus.STALE)
        return self.claim_result

    async def mark_submitting(self, chunk_id: int, expected_retry_count: int) -> bool:
        self.claim_counts.append(expected_retry_count)
        self.events.append(("submitting", chunk_id))
        return self.claimed

    async def mark_submitted(self, chunk_id: int, task_id: str) -> None:
        self.events.append(("submitted", (chunk_id, task_id)))

    async def complete_vendor_attempt(
        self,
        attempt_id: int,
        *,
        outcome: str,
        safe_to_failover: bool = False,
        vendor_code: int | None = None,
    ) -> bool:
        self.events.append(("attempt", (attempt_id, outcome)))
        return True

    async def finalize_vendor_attempt(
        self,
        attempt_id: int,
        chunk_id: int,
        *,
        expected_generation: int,
        result: str,
        vendor_task_id: str | None = None,
        vendor_code: int | None = None,
        safe_to_failover: bool = False,
        retry_delay_s: int | None = None,
        expected_retry_count: int | None = None,
        batch_id: int | None = None,
        balance_blocked: bool = False,
    ) -> FinalizeReport:
        if result == "submitted":
            await self.mark_submitted(chunk_id, vendor_task_id or "")
        elif result == "uncertain":
            await self.mark_uncertain(chunk_id)
        elif result == "retry_scheduled":
            scheduled = await self.schedule_retry(
                chunk_id,
                vendor_code or 0,
                expected_retry_count or 0,
                retry_delay_s or 1,
            )
            if not scheduled:
                return FinalizeReport(FinalizeKind.LOST_CAS, result)
        elif result == "delayed":
            await self.delay(chunk_id, vendor_code or 0, retry_delay_s or 1)
        elif result == "paused":
            if balance_blocked:
                await self.balance_blocked(batch_id or 0, chunk_id)
            else:
                await self.pause_blocked(chunk_id, vendor_code or 0)
        elif result in {"rejected", "failed"}:
            if result == "rejected" and safe_to_failover and self.failover_vendor:
                self.chunk_status = "failover_pending"
                self.events.append(("failover_pending", (chunk_id, self.failover_vendor)))
                await self.complete_vendor_attempt(
                    attempt_id,
                    outcome=result,
                    safe_to_failover=safe_to_failover,
                    vendor_code=vendor_code,
                )
                return FinalizeReport(
                    FinalizeKind.APPLIED,
                    result,
                    next_action=NextAction.FAILOVER_PENDING.value,
                    next_vendor=self.failover_vendor,
                    route_generation=expected_generation,
                    previous_attempt_id=attempt_id,
                    route_policy_version=1,
                    chunk_status="failover_pending",
                )
            await self.mark_failed(chunk_id, vendor_code or 0, result)
            self.chunk_status = "failed"
            await self.complete_vendor_attempt(
                attempt_id,
                outcome=result,
                safe_to_failover=safe_to_failover,
                vendor_code=vendor_code,
            )
            return FinalizeReport(
                FinalizeKind.APPLIED,
                result,
                next_action=NextAction.FAILED.value,
                route_generation=expected_generation,
                previous_attempt_id=attempt_id,
                chunk_status="failed",
            )
        await self.complete_vendor_attempt(
            attempt_id,
            outcome=result,
            safe_to_failover=safe_to_failover,
            vendor_code=vendor_code,
        )
        return FinalizeReport(FinalizeKind.APPLIED, result)

    async def final_invoke_allowed(
        self, chunk_id: int, vendor_id: str, attempt_id: int | None, generation: int
    ) -> bool:
        return True

    async def begin_vendor_invoke(
        self,
        chunk_id: int,
        *,
        vendor_id: str,
        adapter_id: str,
        reason: str,
    ) -> Any:
        if self.force_uncertain or self.chunk_status in {
            "uncertain",
            "unknown_terminal",
            "inconsistent",
            "failed",
            "submitted",
            "failover_pending",
        }:
            raise RuntimeError("vendor attempt blocked by terminal chunk")
        self.attempt_seq += 1
        return type("Row", (), {"id": self.attempt_seq, "generation": self.attempt_seq})()

    async def claim_next_vendor_invoke(
        self,
        chunk_id: int,
        *,
        expected_route_generation: int,
        previous_attempt_id: int,
        expected_next_vendor: str,
        expected_route_policy_version: int,
    ) -> InvokeClaim:
        if self.claim_gate is not None:
            await self.claim_gate.wait()
        if self.force_uncertain or self.chunk_status in {
            "uncertain",
            "unknown_terminal",
            "inconsistent",
            "failed",
            "submitted",
        }:
            return InvokeClaim(InvokeClaimKind.DENIED, reason="chunk_uncertain")
        if self.chunk_status != "failover_pending":
            return InvokeClaim(InvokeClaimKind.DENIED, reason="chunk_not_claimable")
        self.attempt_seq += 1
        self.chunk_status = "submitting"
        return InvokeClaim(
            InvokeClaimKind.AUTHORIZED,
            authorization=InvokeAuthorization(
                self.attempt_seq,
                expected_route_generation + 1,
                expected_next_vendor,
                expected_next_vendor,
                expected_route_policy_version,
            ),
            reason="authorized",
        )

    async def mark_failed(self, chunk_id: int, code: int, message: str) -> None:
        self.failed_messages.append(message)
        self.events.append(("failed", (chunk_id, code)))

    async def mark_uncertain(self, chunk_id: int) -> None:
        self.events.append(("uncertain", chunk_id))

    async def schedule_retry(
        self,
        chunk_id: int,
        code: int,
        expected_retry_count: int,
        delay_s: int,
    ) -> bool:
        self.events.append(("retrying", (chunk_id, code)))
        return True

    async def delay(self, chunk_id: int, code: int, delay_s: int) -> None:
        self.events.append(("delay", (chunk_id, code, delay_s)))

    async def balance_blocked(self, batch_id: int, chunk_id: int) -> None:
        self.events.append(("balance", (batch_id, chunk_id)))

    async def pause_blocked(self, chunk_id: int, code: int) -> None:
        self.events.append(("pause_blocked", (chunk_id, code)))

    async def pause_queues(self, code: int) -> None:
        self.events.append(("pause", code))

    async def split_once(self, chunk: ChunkPayload) -> list[ChunkPayload]:
        self.events.append(("split", chunk.chunk_id))
        return self.split_chunks

    async def release_control_claim(self, chunk_id: int) -> None:
        self.events.append(("control_release", chunk_id))

    async def release_unsent(self, chunk_id: int) -> None:
        self.events.append(("release_unsent", chunk_id))

    async def is_paused(self, lane: str) -> bool:
        return self.paused

    async def load_authoritative_next_action(
        self,
        chunk_id: int,
        *,
        attempt_id: int,
        expected_generation: int,
    ) -> FinalizeReport | None:
        if self.chunk_status == "failover_pending" and self.failover_vendor:
            return FinalizeReport(
                FinalizeKind.ALREADY_FINALIZED_SAME_RESULT,
                "rejected",
                next_action=NextAction.FAILOVER_PENDING.value,
                next_vendor=self.failover_vendor,
                route_generation=expected_generation,
                previous_attempt_id=attempt_id,
                route_policy_version=1,
                chunk_status="failover_pending",
            )
        if self.chunk_status == "failed":
            return FinalizeReport(
                FinalizeKind.ALREADY_FINALIZED_SAME_RESULT,
                "rejected",
                next_action=NextAction.FAILED.value,
                route_generation=expected_generation,
                previous_attempt_id=attempt_id,
                chunk_status="failed",
            )
        return None


class HistoryStore(FakeStore):
    def __init__(self, attempts: list[VendorAttempt] | None = None) -> None:
        super().__init__()
        self.attempts = list(attempts or [])
        self.begun: list[tuple[str, int]] = []

    async def list_vendor_attempts(self, chunk_id: int) -> tuple[VendorAttempt, ...]:
        return tuple(self.attempts)

    async def begin_vendor_invoke(
        self,
        chunk_id: int,
        *,
        vendor_id: str,
        adapter_id: str,
        reason: str,
    ) -> Any:
        if self.force_uncertain or self.chunk_status in {
            "uncertain",
            "unknown_terminal",
            "inconsistent",
            "failed",
            "submitted",
            "failover_pending",
        }:
            raise RuntimeError("vendor attempt blocked by terminal chunk")
        generation = max((item.generation for item in self.attempts), default=0) + 1
        self.begun.append((vendor_id, generation))
        self.attempts.append(VendorAttempt(vendor_id, generation, "invoking", False))
        return type("Row", (), {"id": generation, "generation": generation})()

    async def complete_vendor_attempt(
        self,
        attempt_id: int,
        *,
        outcome: str,
        safe_to_failover: bool = False,
        vendor_code: int | None = None,
    ) -> bool:
        self.events.append(("attempt", (attempt_id, outcome)))
        return True


def chunk() -> ChunkPayload:
    return ChunkPayload(
        chunk_id=3,
        batch_id=2,
        custom_id="a" * 32,
        phones=("13800138000",),
        content="验证码123456",
        template_id="",
        sign_name="【青鸾】",
    )
