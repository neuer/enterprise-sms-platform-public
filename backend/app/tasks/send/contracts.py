"""发送任务的数据契约、状态枚举、CAS 冲突分类与端口协议。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Protocol

from app.vendor.failover import InvokeClaim, NextAction
from app.vendor.routing import PRIMARY_VENDOR_ID, ROUTE_POLICY_VERSION


class SendQueuePaused(RuntimeError):
    """发送队列已暂停；child Outbox 必须失败重试，不得 complete。"""


class SubmitOutcome(StrEnum):
    """单次 submit() 的诊断结果；权威业务量仍以 PostgreSQL 状态为准。"""

    SUBMITTED = "submitted"
    RETRY_SCHEDULED = "retry_scheduled"
    DELAYED = "delayed"
    PAUSED = "paused"
    REJECTED = "rejected"
    STALE = "stale"
    FAILED = "failed"
    UNCERTAIN = "uncertain"
    SPLIT = "split"
    NO_OP_ALREADY_TERMINAL = "no_op_already_terminal"


class FinalizeKind(StrEnum):
    """供应商原子终结的 CAS 分类；调用方不得忽略。"""

    APPLIED = "applied"
    ALREADY_FINALIZED_SAME_RESULT = "already_finalized_same_result"
    FINALIZED_DIFFERENT_RESULT = "finalized_different_result"
    RECOVERY_MARKED_UNCERTAIN = "recovery_marked_uncertain"
    STATE_CORRUPTION = "state_corruption"
    LOST_CAS = "lost_cas"


@dataclass(frozen=True, slots=True)
class FinalizeReport:
    """finalize_vendor_attempt 的权威结果；后续动作只以仓储返回为准。"""

    kind: FinalizeKind
    result: str
    next_action: str | None = None
    next_vendor: str | None = None
    route_generation: int | None = None
    previous_attempt_id: int | None = None
    route_policy_version: int | None = None
    chunk_status: str | None = None


SUBMIT_OUTCOME_LABELS = tuple(item.value for item in SubmitOutcome)


def classify_finalize_conflict(
    *,
    attempt_outcome: str,
    chunk_status: str,
    requested: str,
) -> FinalizeKind:
    """CAS 未更新 invoking 时，按权威组合分类，禁止把不同结果报成成功。"""

    if attempt_outcome == requested:
        if requested == "submitted" and chunk_status == "submitted":
            return FinalizeKind.ALREADY_FINALIZED_SAME_RESULT
        if requested == "uncertain" and chunk_status == "uncertain":
            return FinalizeKind.ALREADY_FINALIZED_SAME_RESULT
        if requested in {"retry_scheduled", "delayed", "paused"} and chunk_status == "retrying":
            return FinalizeKind.ALREADY_FINALIZED_SAME_RESULT
        if requested in {"rejected", "failed"} and chunk_status == "failed":
            return FinalizeKind.ALREADY_FINALIZED_SAME_RESULT
        if requested == "rejected" and chunk_status == "failover_pending":
            return FinalizeKind.ALREADY_FINALIZED_SAME_RESULT
        return FinalizeKind.STATE_CORRUPTION
    if attempt_outcome == "uncertain" or chunk_status == "uncertain":
        return FinalizeKind.RECOVERY_MARKED_UNCERTAIN
    if requested == "submitted" and chunk_status == "submitted":
        return FinalizeKind.STATE_CORRUPTION
    if attempt_outcome in {"submitted", "uncertain", "failed", "inconsistent"}:
        return FinalizeKind.FINALIZED_DIFFERENT_RESULT
    return FinalizeKind.STATE_CORRUPTION


def submit_outcome_from_finalize(
    report: FinalizeReport,
    requested: SubmitOutcome,
) -> SubmitOutcome:
    """CAS 失败时不得报告 SUBMITTED。"""

    if report.kind in {
        FinalizeKind.APPLIED,
        FinalizeKind.ALREADY_FINALIZED_SAME_RESULT,
    }:
        try:
            return SubmitOutcome(report.result)
        except ValueError:
            return SubmitOutcome.UNCERTAIN
    if report.kind is FinalizeKind.RECOVERY_MARKED_UNCERTAIN:
        return SubmitOutcome.UNCERTAIN
    if requested is SubmitOutcome.RETRY_SCHEDULED:
        return SubmitOutcome.STALE
    return SubmitOutcome.UNCERTAIN


def followup_allowed(report: FinalizeReport) -> bool:
    """只有 APPLIED 或同一 attempt/generation/后续动作的 SAME_RESULT 才可继续。"""

    if report.kind is FinalizeKind.APPLIED:
        return True
    if report.kind is FinalizeKind.ALREADY_FINALIZED_SAME_RESULT:
        return report.next_action in {
            NextAction.FAILOVER_PENDING.value,
            NextAction.RETRYING.value,
            NextAction.BALANCE_BLOCKED.value,
            NextAction.FAILED.value,
            None,
        }
    return False


@dataclass(frozen=True, slots=True)
class ChunkTaskResult:
    """chunk 任务诊断；processed 只表示 Outbox 是否完成这次执行。"""

    processed: int
    outcome: SubmitOutcome | None


def chunk_result_metrics(result: ChunkTaskResult) -> dict[str, int]:
    """Celery 诊断计数；submitted 仅在 mark_submitted 完成后为 1。"""

    payload = {label: 0 for label in SUBMIT_OUTCOME_LABELS}
    payload["processed_chunks"] = result.processed
    payload["planned_chunks"] = 0
    payload["submitted"] = 1 if result.outcome is SubmitOutcome.SUBMITTED else 0
    if result.outcome is not None:
        payload[result.outcome.value] = 1
    return payload


def batch_plan_metrics(planned_chunks: int) -> dict[str, int]:
    """批次任务只报告规划数，不得把规划数叫成 submitted。"""

    payload = {label: 0 for label in SUBMIT_OUTCOME_LABELS}
    payload["processed_chunks"] = 0
    payload["planned_chunks"] = planned_chunks
    payload["submitted"] = 0
    return payload


@dataclass(frozen=True, slots=True)
class ChunkPayload:
    """仅存在于 worker 内存的受控明文提交载荷。"""

    chunk_id: int
    batch_id: int
    custom_id: str
    phones: tuple[str, ...]
    content: str
    template_id: str
    sign_name: str
    retry_count: int = 0
    selected_vendor: str = PRIMARY_VENDOR_ID
    route_generation: int = 1
    category: str = "notice"
    status: str = "pending"
    next_vendor: str | None = None
    route_policy_version: int = ROUTE_POLICY_VERSION
    failover_from_attempt_id: int | None = None
    is_test: bool = False
    parent_chunk_id: int | None = None


class Gateway(Protocol):
    async def send(
        self,
        mobiles: tuple[str, ...],
        content: str,
        *,
        template_id: str,
        sign_name: str,
        custom_id: str,
    ) -> str: ...


class Bucket(Protocol):
    async def acquire(
        self,
        *,
        lane: Literal["realtime", "bulk"] | str,
        vendor_qps: int,
        reserved_realtime_qps: int,
        vendor_id: str | None = None,
    ) -> int | None: ...

    async def refund(
        self,
        *,
        vendor_qps: int,
        lease_epoch: int,
        vendor_id: str | None = None,
    ) -> None: ...


class SubmissionClaimStatus(StrEnum):
    """发送前原子认领结果。"""

    CLAIMED = "claimed"
    STALE = "stale"


@dataclass(frozen=True)
class SubmissionClaim:
    status: SubmissionClaimStatus


class ChunkStore(Protocol):
    async def claim_submission(
        self,
        chunk_id: int,
        expected_retry_count: int,
    ) -> SubmissionClaim: ...

    async def mark_submitted(self, chunk_id: int, task_id: str) -> None: ...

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
    ) -> FinalizeReport: ...

    async def final_invoke_allowed(
        self, chunk_id: int, vendor_id: str, attempt_id: int | None, generation: int
    ) -> bool: ...

    async def claim_next_vendor_invoke(
        self,
        chunk_id: int,
        *,
        expected_route_generation: int,
        previous_attempt_id: int,
        expected_next_vendor: str,
        expected_route_policy_version: int,
    ) -> InvokeClaim: ...

    async def load_authoritative_next_action(
        self,
        chunk_id: int,
        *,
        attempt_id: int,
        expected_generation: int,
    ) -> FinalizeReport | None: ...

    async def mark_failed(self, chunk_id: int, code: int, message: str) -> None: ...

    async def mark_uncertain(self, chunk_id: int) -> None: ...

    async def schedule_retry(
        self,
        chunk_id: int,
        code: int,
        expected_retry_count: int,
        delay_s: int,
    ) -> bool: ...

    async def delay(self, chunk_id: int, code: int, delay_s: int) -> None: ...

    async def balance_blocked(self, batch_id: int, chunk_id: int) -> None: ...

    async def pause_blocked(self, chunk_id: int, code: int) -> None: ...

    async def pause_queues(self, code: int) -> None: ...

    async def split_once(self, chunk: ChunkPayload) -> list[ChunkPayload]: ...

    async def release_control_claim(self, chunk_id: int) -> None: ...

    async def release_unsent(self, chunk_id: int) -> None: ...

    async def is_paused(self, lane: str) -> bool: ...


class VendorAlertMonitor(Protocol):
    async def record_failure(self, *, code: int, chunk_id: int, batch_id: int) -> None: ...

    async def record_success(self) -> None: ...


class NoopVendorAlertMonitor:
    async def record_failure(self, *, code: int, chunk_id: int, batch_id: int) -> None:
        return None

    async def record_success(self) -> None:
        return None
