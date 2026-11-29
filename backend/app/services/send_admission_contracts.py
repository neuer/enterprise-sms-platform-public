"""发送积压准入的状态枚举、保护上限、积压事实数据契约与异常定义。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, NamedTuple

AdmissionState = Literal["open", "degraded", "closed"]
BudgetMode = Literal["normal", "degraded", "recovery", "closed"]
ADMISSION_STATES: tuple[AdmissionState, ...] = ("open", "degraded", "closed")


class CapacityEvaluation(NamedTuple):
    """容量原因与滞回事实独立于定时保持和请求预算。"""

    state: AdmissionState
    capacity_reason: str
    hysteresis_active: bool = False


class AdmissionControlState(NamedTuple):
    """一次权威状态转换的完整结果，CAS 胜者也必须重建此结果。"""

    state: AdmissionState
    reason: str
    state_epoch: int
    budget_mode: BudgetMode
    hold_until: datetime | None


def _budget_mode(
    state: AdmissionState,
    *,
    active_hold: bool,
    hysteresis_active: bool,
) -> BudgetMode:
    if state == "closed":
        return "closed"
    if state == "open":
        return "normal"
    return "recovery" if active_hold or hysteresis_active else "degraded"


def _aware_datetime(value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise SendAdmissionUnavailable()
    return value


class SendAdmissionRejected(RuntimeError):
    """新发送被积压准入拒绝，对应 503 DEPENDENCY_UNAVAILABLE。"""

    def __init__(self, state: AdmissionState, reason: str, retry_after_s: int) -> None:
        self.state = state
        self.reason = reason
        self.retry_after_s = retry_after_s
        super().__init__("发送通道暂时不可用，请稍后重试")


class SendAdmissionUnavailable(SendAdmissionRejected):
    """准入快照过期或控制面不可用，必须失败关闭。"""

    def __init__(self) -> None:
        super().__init__("closed", "snapshot_unavailable", 5)


_STATE_RANK = {"open": 0, "degraded": 1, "closed": 2}
_CONTROL_CAS_ATTEMPTS = 4


def _state_rank(state: str) -> int:
    return _STATE_RANK.get(state, -1)


@dataclass(frozen=True, slots=True)
class SendAdmissionFacts:
    """发送准入所需的无 PII 积压事实；broker 健康只由 Outbox 是否排空推断。"""

    outbox_active: int
    outbox_oldest_age_s: int
    outbox_dead: int
    uncertain_overdue: int
    callback_dead: int
    realtime_paused: bool
    bulk_paused: bool
    vendor_failures: int
    realtime_heartbeat_stale: bool = False
    bulk_heartbeat_stale: bool = False
    dispatcher_heartbeat_stale: bool = False
    outbox_shared_active: int | None = None


@dataclass(frozen=True, slots=True)
class AppCallbackFacts:
    """应用回调事实涵盖尚未分发、合法未来重试和 dead，不读取投递正文。"""

    active: int
    dead: int

    def __post_init__(self) -> None:
        if any(type(value) is not int or value < 0 for value in (self.active, self.dead)):
            raise ValueError("callback admission counts must be non-negative integers")


@dataclass(frozen=True, slots=True)
class SendAdmissionLimits:
    """固定安全保护上限；应用回调限制低于全局硬容量，不扩大动态配置面。"""

    degraded_outbox_active: int = 200
    closed_outbox_active: int = 2000
    degraded_oldest_s: int = 300
    closed_oldest_s: int = 600
    degraded_outbox_dead: int = 10
    closed_outbox_dead: int = 50
    degraded_uncertain: int = 20
    app_callback_active: int = 200
    app_callback_dead: int = 20
    closed_callback_dead: int = 200
    degraded_vendor_failures: int = 3
    degraded_max_recipients: int = 20
    recovery_max_recipients: int = 20
    recovery_max_segments: int = 20
    recovery_max_chunks: int = 1
    recovery_accept_batches_per_second: int = 5
    recovery_accept_recipients_per_second: int = 20
    recovery_accept_segments_per_second: int = 20
    snapshot_ttl_s: float = 5.0

    def __post_init__(self) -> None:
        if not 0 < self.app_callback_active < self.closed_outbox_active:
            raise ValueError("application callback active cap must be below the global hard cap")
        if not 0 < self.app_callback_dead < self.closed_callback_dead:
            raise ValueError("application callback dead cap must be below the global hard cap")
        if self.degraded_max_recipients < 1 or self.recovery_max_recipients < 1:
            raise ValueError("recipient caps must be positive")
        if self.recovery_max_recipients > self.degraded_max_recipients:
            raise ValueError("recovery_max_recipients cannot exceed degraded_max_recipients")
        if (
            self.recovery_max_segments < 1
            or self.recovery_max_chunks < 1
            or self.recovery_accept_batches_per_second < 1
            or self.recovery_accept_recipients_per_second < 1
            or self.recovery_accept_segments_per_second < 1
        ):
            raise ValueError("recovery limits must be positive")


@dataclass(frozen=True, slots=True)
class SendAdmissionDecision:
    """容量带与单次请求是否放行。"""

    state: AdmissionState
    reason: str
    allowed: bool
    retry_after_s: int


@dataclass(frozen=True, slots=True)
class SendAdmissionSnapshot:
    """带版本与单调时钟的进程内准入快照。"""

    version: int
    loaded_at: float
    facts: SendAdmissionFacts
    state: AdmissionState
    reason: str
    budget_mode: BudgetMode
    state_epoch: int = 1
    hold_until: datetime | None = None
