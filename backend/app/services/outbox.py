"""事务性 Outbox 的无 PII 事件合同、dispatcher 与执行租约。"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, TypeVar, cast
from uuid import UUID

from app.core.correlation import correlation_scope

T = TypeVar("T")

LOGGER = logging.getLogger(__name__)

# 数量保护保留未到期回调；只有合法业务等待不提前贡献处理积压年龄。
# 独立锚点不会被 dispatcher 的基础设施重试时钟向后推迟。
OUTBOX_CAPACITY_ACTIVE_SQL = """
state IN ('pending','leased','published','processing')
AND NOT (state='pending' AND event_type='chunk.ready'
         AND last_error IS NOT DISTINCT FROM 'MarketWindowDeferred'
         AND COALESCE(capacity_eligible_at,next_attempt_at)>now())
"""
OUTBOX_CAPACITY_AGE_SQL = """
COALESCE(capacity_eligible_at,created_at)
"""
OUTBOX_CAPACITY_AGE_ELIGIBLE_SQL = f"""
({OUTBOX_CAPACITY_ACTIVE_SQL})
AND (state<>'pending' OR {OUTBOX_CAPACITY_AGE_SQL}<=now())
"""

OUTBOX_BACKLOG_ALERT_SECONDS = 300
SAFE_ERROR = re.compile(r"^[A-Za-z][A-Za-z0-9_.]{0,63}$")
PHONE_IN_TEXT = re.compile(r"(?<!\d)1\d{10}(?!\d)")


def _safe_error(value: str, *, default: str = "OutboxError") -> str:
    return value if SAFE_ERROR.fullmatch(value) else default
BATCH_REFERENCE = re.compile(r"^[0-9a-f]{32}$")
UUID_REFERENCE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-"
    r"[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
STRUCTURED_REFERENCE = re.compile(
    r"^(?:"
    r"batch[.]ready:[0-9a-f]{32}|"
    r"chunk[.]ready:[1-9][0-9]*|"
    r"scheduled:[0-9a-f]{32}:ready|"
    r"batch:[0-9a-f]{32}:cancelled|"
    r"approval:[1-9][0-9]*:(?:approved|rejected|expired)|"
    r"callback:[1-9][0-9]*:attempt:[0-9]+|"
    r"callback:[1-9][0-9]*:authority-busy:[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-"
    r"[89ab][0-9a-f]{3}-[0-9a-f]{12}|"
    r"alert:[1-9][0-9]*:(?:wecom|smtp)|"
    r"template[.]sync:[1-9][0-9]*:[1-9][0-9]*|"
    r"usage[.]release:[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-"
    r"[89ab][0-9a-f]{3}-[0-9a-f]{12}|"
    r"uncertain[.]effect:[1-9][0-9]*:[1-9][0-9]*"
    r")$"
)
TASK_NAMES = {
    "app.tasks.adopt_sign",
    "app.tasks.bind_sign",
    "app.tasks.bind_template",
    "app.tasks.sync_template",
    "app.tasks.process_import",
    "app.tasks.send.process_batch",
    "app.tasks.send.process_chunk",
    "app.tasks.deliver_callback",
    "app.tasks.outbox.compensate_quota",
    "app.tasks.outbox.deliver_alert",
    "app.tasks.outbox.release_usage",
    "app.tasks.outbox.publish_usage_projection",
    "app.tasks.outbox.trigger_job",
    "app.tasks.outbox.apply_uncertain_effect",
}
MANUAL_JOB_TASK_NAMES = frozenset(
    {
        "app.tasks.poll_report",
        "app.tasks.expire_report_timeouts",
        "app.tasks.poll_reply",
        "app.tasks.reconcile",
        "app.tasks.expire_approvals",
        "app.tasks.dispatch_scheduled",
        "app.tasks.sync_templates",
        "app.tasks.sync_signs",
        "app.tasks.poll_balance",
        "app.tasks.anomaly_scan",
        "app.tasks.dispatch_callbacks",
        "app.tasks.dispatch_exports",
        "app.tasks.dispatch_imports",
        "app.tasks.cleanup_exports",
        "app.tasks.aggregate_stats",
        "app.tasks.housekeeping",
        "app.tasks.reconcile_usage_projection",
        "app.tasks.security_daily_generate",
    }
)
FORBIDDEN_KEYS = {
    "phone",
    "phones",
    "mobile",
    "mobiles",
    "phone_enc",
    "phone_hmac",
    "content",
    "body",
    "secret",
    "password",
}
ALLOWED_QUEUES = {"realtime", "realtime-report", "bulk", "callback"}


class OutboxLeaseLost(RuntimeError):
    """租约或 fencing token 已失效，禁止继续更新事件。"""


class OutboxContractConflict(RuntimeError):
    """同一 dedup_key 对应了不同事件合同。"""


@dataclass(frozen=True, slots=True)
class OutboxEventSpec:
    event_type: str
    aggregate_type: str
    aggregate_id: str
    task_name: str
    queue: str
    args: tuple[str | int, ...]
    dedup_key: str
    max_attempts: int = 12
    correlation_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class OutboxLease:
    event_id: UUID
    lease_id: UUID
    event_type: str
    task_name: str
    queue: str
    args: tuple[str | int, ...]
    attempts: int
    correlation_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class OutboxClaim:
    event_id: UUID
    lease_id: UUID
    event_type: str
    args: tuple[str | int, ...]
    correlation_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class OutboxStats:
    pending: int
    published: int
    processing: int
    dead: int
    failed_attempts: int
    oldest_age_seconds: int


@dataclass(frozen=True, slots=True)
class OutboxEventRecord:
    """运维中心用无 PII 事件元数据；args/dedup_key/correlation_id 不对外。"""

    id: UUID
    event_type: str
    aggregate_type: str
    aggregate_id: str
    task_name: str
    queue: str
    state: str
    attempts: int
    max_attempts: int
    failure_count: int
    last_error: str | None
    next_attempt_at: datetime
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class OutboxEventPage:
    """事件分页结果；字段与 ops.OpsPage 对齐但不引入其 jobtrack 依赖。"""

    items: tuple[OutboxEventRecord, ...]
    total: int
    page: int
    page_size: int


def _assert_safe(value: object, *, key: str | None = None) -> None:
    if key is not None and key.casefold() in FORBIDDEN_KEYS:
        raise ValueError("outbox args contain a forbidden field")
    if isinstance(value, dict):
        for nested_key, nested_value in value.items():
            _assert_safe(nested_value, key=str(nested_key))
        return
    if isinstance(value, (list, tuple)):
        for nested_value in value:
            _assert_safe(nested_value)
        return
    if isinstance(value, str):
        if BATCH_REFERENCE.fullmatch(value) or STRUCTURED_REFERENCE.fullmatch(value):
            return
        if PHONE_IN_TEXT.search(value):
            raise ValueError("outbox args contain a phone number")
    if not isinstance(value, (str, int, bool, type(None))):
        raise ValueError("outbox args must be JSON scalar references")


def _usage_projection_reference(spec: OutboxEventSpec) -> bool:
    """部分释放后的绝对值投影。参数只有预留 UUID，代际和分片只在 dedup。"""

    prefix = f"usage.projection:{spec.aggregate_id}:"
    tail = spec.dedup_key.removeprefix(prefix)
    generation, separator, chunk_id = tail.partition(":")
    return (
        spec.task_name == "app.tasks.outbox.publish_usage_projection"
        and spec.event_type == "usage.projection"
        and spec.aggregate_type == "usage_reservation"
        and spec.queue == "realtime"
        and UUID_REFERENCE.fullmatch(spec.aggregate_id) is not None
        and spec.args == (spec.aggregate_id,)
        and separator == ":"
        and generation.isdecimal()
        and not generation.startswith("0")
        and chunk_id.isdecimal()
        and not chunk_id.startswith("0")
    )


def validate_spec(spec: OutboxEventSpec) -> None:
    """验证稳定引用合同；拒绝 PII、正文、凭据和任意队列/任务注入。"""

    if spec.correlation_id is not None and (
        not isinstance(spec.correlation_id, UUID) or spec.correlation_id.int == 0
    ):
        raise ValueError("invalid outbox correlation_id")
    if not 1 <= len(spec.event_type) <= 64:
        raise ValueError("invalid outbox event_type")
    if not 1 <= len(spec.aggregate_type) <= 32:
        raise ValueError("invalid outbox aggregate_type")
    if not 1 <= len(spec.aggregate_id) <= 128:
        raise ValueError("invalid outbox aggregate_id")
    if spec.task_name not in TASK_NAMES:
        raise ValueError("invalid outbox task_name")
    if spec.queue not in ALLOWED_QUEUES:
        raise ValueError("invalid outbox queue")
    if not 1 <= len(spec.dedup_key) <= 192:
        raise ValueError("invalid outbox dedup_key")
    if not 1 <= spec.max_attempts <= 100:
        raise ValueError("invalid outbox max_attempts")
    usage_release_reference = (
        spec.task_name == "app.tasks.outbox.release_usage"
        and spec.event_type == "usage.release"
        and spec.aggregate_type == "usage_reservation"
        and UUID_REFERENCE.fullmatch(spec.aggregate_id) is not None
        and spec.args == (spec.aggregate_id,)
        and spec.dedup_key == f"usage.release:{spec.aggregate_id}"
    )
    import_parse_reference = (
        spec.task_name == "app.tasks.process_import"
        and spec.event_type == "import.ready"
        and spec.aggregate_type == "import_task"
        and spec.queue == "bulk"
        and UUID_REFERENCE.fullmatch(spec.aggregate_id) is not None
        and spec.args == (spec.aggregate_id,)
        and spec.dedup_key == f"import.parse:{spec.aggregate_id}"
    )
    uncertain_effect_reference = (
        spec.task_name == "app.tasks.outbox.apply_uncertain_effect"
        and spec.event_type == "uncertain.effect"
        and spec.aggregate_type == "sms_uncertain_resolution"
        and spec.queue == "realtime"
        and spec.aggregate_id.isdecimal()
        and not spec.aggregate_id.startswith("0")
        and spec.args == (int(spec.aggregate_id),)
        and spec.dedup_key.startswith(f"uncertain.effect:{spec.aggregate_id}:")
        and spec.dedup_key.rsplit(":", 1)[-1].isdecimal()
    )
    chunk_ready_reference = (
        spec.task_name == "app.tasks.send.process_chunk"
        and spec.event_type == "chunk.ready"
        and spec.aggregate_type == "sms_chunk"
        and spec.queue in {"realtime", "bulk"}
        and spec.aggregate_id.isdecimal()
        and not spec.aggregate_id.startswith("0")
        and len(spec.args) == 1
        and spec.args[0] == int(spec.aggregate_id)
        and isinstance(spec.args[0], int)
        and not isinstance(spec.args[0], bool)
        and spec.dedup_key == f"chunk.ready:{spec.aggregate_id}"
    )
    manual_job_reference = (
        spec.task_name == "app.tasks.outbox.trigger_job"
        and spec.event_type == "job.trigger"
        and spec.aggregate_type == "job"
        and spec.aggregate_id == spec.args[0].rsplit(".", 1)[-1]
        and spec.dedup_key.startswith(f"job.trigger:{spec.aggregate_id}:")
        and UUID_REFERENCE.fullmatch(spec.dedup_key.rsplit(":", 1)[-1]) is not None
        if len(spec.args) == 1
        and isinstance(spec.args[0], str)
        and spec.args[0] in MANUAL_JOB_TASK_NAMES
        else False
    )
    exact_sign_sync_reference = (
        spec.task_name == "app.tasks.outbox.trigger_job"
        and spec.event_type == "job.trigger"
        and spec.aggregate_type == "sms_sign"
        and spec.queue == "realtime"
        and spec.max_attempts == 3
        and spec.aggregate_id.isdecimal()
        and not spec.aggregate_id.startswith("0")
        and int(spec.aggregate_id) <= 2_147_483_647
        and spec.args == ("app.tasks.sync_signs", int(spec.aggregate_id))
        and spec.dedup_key.startswith(f"job.trigger:sync_signs:{spec.aggregate_id}:")
        and spec.dedup_key.removeprefix(f"job.trigger:sync_signs:{spec.aggregate_id}:").isdecimal()
        and not spec.dedup_key.removeprefix(
            f"job.trigger:sync_signs:{spec.aggregate_id}:"
        ).startswith("0")
    )
    vendor_binding_reference = (
        spec.task_name in {"app.tasks.bind_template", "app.tasks.bind_sign"}
        and spec.event_type
        == ("template.bind" if spec.task_name.endswith("bind_template") else "sign.bind")
        and spec.aggregate_type
        == ("sms_template" if spec.task_name.endswith("bind_template") else "sms_sign")
        and spec.queue == "realtime"
        and spec.max_attempts == 1
        and spec.aggregate_id.isdecimal()
        and not spec.aggregate_id.startswith("0")
        and spec.args == (int(spec.aggregate_id),)
        and spec.dedup_key.startswith(f"{spec.event_type}:{spec.aggregate_id}:")
        and UUID_REFERENCE.fullmatch(spec.dedup_key.rsplit(":", 1)[-1]) is not None
    )
    template_sync_reference = (
        spec.task_name == "app.tasks.sync_template"
        and spec.event_type == "template.sync"
        and spec.aggregate_type == "sms_template"
        and spec.queue == "realtime"
        and spec.max_attempts == 3
        and spec.aggregate_id.isdecimal()
        and not spec.aggregate_id.startswith("0")
        and spec.args == (int(spec.aggregate_id),)
        and spec.dedup_key.startswith(f"template.sync:{spec.aggregate_id}:")
        and spec.dedup_key.rsplit(":", 1)[-1].isdecimal()
        and not spec.dedup_key.rsplit(":", 1)[-1].startswith("0")
    )
    sign_adoption_reference = (
        spec.task_name == "app.tasks.adopt_sign"
        and spec.event_type == "sign.adopt"
        and spec.aggregate_type == "sms_sign"
        and spec.queue == "realtime"
        and spec.max_attempts == 3
        and spec.aggregate_id.isdecimal()
        and not spec.aggregate_id.startswith("0")
        and len(spec.args) == 2
        and spec.args[0] == int(spec.aggregate_id)
        and isinstance(spec.args[1], int)
        and not isinstance(spec.args[1], bool)
        and spec.args[1] > 0
        and spec.args[1] <= 2_147_483_647
        and spec.dedup_key.startswith(f"sign.adopt:{spec.aggregate_id}:")
        and UUID_REFERENCE.fullmatch(spec.dedup_key.rsplit(":", 1)[-1]) is not None
    )
    usage_projection_reference = _usage_projection_reference(spec)
    if spec.task_name == "app.tasks.outbox.release_usage" and not usage_release_reference:
        raise ValueError("invalid usage release outbox contract")
    if spec.task_name == "app.tasks.process_import" and not import_parse_reference:
        raise ValueError("invalid import parse outbox contract")
    if spec.task_name == "app.tasks.outbox.publish_usage_projection" and not (
        usage_projection_reference
    ):
        raise ValueError("invalid usage projection outbox contract")
    if spec.task_name == "app.tasks.send.process_chunk" and not chunk_ready_reference:
        raise ValueError("invalid chunk ready outbox contract")
    if (
        spec.task_name == "app.tasks.outbox.apply_uncertain_effect"
        and not uncertain_effect_reference
    ):
        raise ValueError("invalid uncertain effect outbox contract")
    if spec.task_name == "app.tasks.outbox.trigger_job" and not (
        manual_job_reference or exact_sign_sync_reference
    ):
        raise ValueError("invalid manual job outbox contract")
    if spec.task_name in {"app.tasks.bind_template", "app.tasks.bind_sign"} and not (
        vendor_binding_reference
    ):
        raise ValueError("invalid vendor binding outbox contract")
    if spec.task_name == "app.tasks.sync_template" and not template_sync_reference:
        raise ValueError("invalid template sync outbox contract")
    if spec.task_name == "app.tasks.adopt_sign" and not sign_adoption_reference:
        raise ValueError("invalid sign adoption outbox contract")
    if (
        not usage_release_reference
        and not import_parse_reference
        and not usage_projection_reference
        and not chunk_ready_reference
        and not uncertain_effect_reference
        and not manual_job_reference
        and not exact_sign_sync_reference
        and not vendor_binding_reference
        and not template_sync_reference
        and not sign_adoption_reference
    ):
        integer_aggregate_reference = (
            spec.task_name in {"app.tasks.deliver_callback", "app.tasks.outbox.deliver_alert"}
            and spec.aggregate_id.isdecimal()
            and not spec.aggregate_id.startswith("0")
            and len(spec.args) >= 1
            and isinstance(spec.args[0], int)
            and not isinstance(spec.args[0], bool)
            and spec.args[0] == int(spec.aggregate_id)
        )
        if not integer_aggregate_reference:
            _assert_safe(spec.aggregate_id)
        _assert_safe(spec.args)
        _assert_safe(spec.dedup_key)
    if not isinstance(spec.args, tuple) or any(
        isinstance(item, bool) or not isinstance(item, (str, int)) for item in spec.args
    ):
        raise ValueError("outbox args must be string or integer references")


class OutboxRepository(Protocol):
    async def lease_due(self, *, limit: int, lease_seconds: int) -> list[OutboxLease]: ...

    async def mark_published(self, event_id: UUID, lease_id: UUID) -> None: ...

    async def mark_publish_failed(
        self,
        event_id: UUID,
        lease_id: UUID,
        error_type: str,
    ) -> None: ...

    async def claim_execution(
        self,
        event_id: UUID,
        *,
        lease_seconds: int,
    ) -> OutboxClaim | None: ...

    async def heartbeat(self, event_id: UUID, lease_id: UUID, *, lease_seconds: int) -> bool: ...

    async def complete(self, event_id: UUID, lease_id: UUID) -> None: ...

    async def defer_execution(
        self,
        event_id: UUID,
        lease_id: UUID,
        next_attempt_at: datetime,
        *,
        reason: str = "MarketWindowDeferred",
    ) -> None: ...

    async def fail_execution(
        self,
        event_id: UUID,
        lease_id: UUID,
        error_type: str,
    ) -> None: ...


class OutboxPublisher(Protocol):
    async def publish(self, event: OutboxLease) -> None: ...


class OutboxDispatcher:
    """以数据库租约领取事件；publish 结果只通过 fencing CAS 回写。"""

    def __init__(
        self,
        repository: OutboxRepository,
        publisher: OutboxPublisher,
        *,
        lease_seconds: int = 60,
        batch_size: int = 100,
        publish_concurrency: int = 4,
    ) -> None:
        if lease_seconds < 5 or not 1 <= batch_size <= 1000 or not 1 <= publish_concurrency <= 16:
            raise ValueError("invalid outbox dispatcher settings")
        self.repository = repository
        self.publisher = publisher
        self.lease_seconds = lease_seconds
        self.batch_size = batch_size
        self.publish_concurrency = publish_concurrency

    async def dispatch_once(self, *, stop: asyncio.Event | None = None) -> int:
        """收到停机请求后停止新领取，已开始的领取、发布和租约回写继续完成。"""
        from app.services.runtime_heartbeat import touch_runtime_heartbeat

        await touch_runtime_heartbeat("outbox-dispatcher")
        # 只有取得发布槽的 worker 才领取下一条；慢 broker 不再消耗整批尾部租约。
        # 总领取预算仍由 batch_size 约束，future 数量只与发布并发有关。
        budget = iter(range(self.batch_size))

        async def publish_one(event: OutboxLease) -> int:
            try:
                await self.publisher.publish(event)
            except Exception as exc:
                LOGGER.error(
                    "outbox_publish_failed",
                    extra={
                        "correlation_id": str(event.correlation_id or event.event_id),
                        "outbox_event_id": str(event.event_id),
                        "task_name": event.task_name,
                        "error_type": type(exc).__name__,
                    },
                    exc_info=(type(exc), exc, exc.__traceback__),
                )
                await self.repository.mark_publish_failed(
                    event.event_id,
                    event.lease_id,
                    type(exc).__name__,
                )
                return 0
            await self.repository.mark_published(event.event_id, event.lease_id)
            return 1

        async def publish_worker() -> int:
            count = 0
            for _ in budget:
                if stop is not None and stop.is_set():
                    break
                leases = await self.repository.lease_due(
                    limit=1,
                    lease_seconds=self.lease_seconds,
                )
                if not leases:
                    break
                count += await publish_one(leases[0])
            return count

        workers = [
            asyncio.create_task(publish_worker())
            for _ in range(min(self.batch_size, self.publish_concurrency))
        ]
        try:
            published = sum(await asyncio.gather(*workers))
        finally:
            # 取消或单个回写失败时收拢同轮任务；已发布未回写的事实由租约回收兜底。
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
        if published:
            await touch_runtime_heartbeat("outbox-dispatcher", success=True)
        return published


class OutboxDeferred(RuntimeError):
    """业务日历或资源准入尚未到期；保留事件和失败预算，稍后重新检查权威策略。"""

    def __init__(
        self,
        next_attempt_at: datetime,
        reason: str = "MarketWindowDeferred",
    ) -> None:
        if next_attempt_at.tzinfo is None or next_attempt_at.utcoffset() is None:
            raise ValueError("deferred time must include timezone")
        super().__init__("business window deferred")
        self.next_attempt_at = next_attempt_at
        self.reason = _safe_error(reason)


class OutboxExecutor:
    """消费者按 event ID 领取执行租约并周期续租；重复投递只执行一次。"""

    def __init__(
        self,
        repository: OutboxRepository,
        *,
        lease_seconds: int = 300,
    ) -> None:
        if lease_seconds < 15:
            raise ValueError("invalid outbox execution lease")
        self.repository = repository
        self.lease_seconds = lease_seconds

    async def run(
        self,
        event_id: UUID,
        *,
        expected_type: str,
        effect: Callable[[OutboxClaim], Awaitable[T]],
    ) -> T:
        claim = await self.repository.claim_execution(
            event_id,
            lease_seconds=self.lease_seconds,
        )
        if claim is None:
            return cast(T, 0)
        if claim.event_type != expected_type:
            await self.repository.fail_execution(
                claim.event_id,
                claim.lease_id,
                "OutboxEventTypeMismatch",
            )
            return cast(T, 0)
        correlation_id = claim.correlation_id or claim.event_id
        heartbeat_stopped = asyncio.Event()
        lease_lost = asyncio.Event()

        async def maintain_lease() -> None:
            heartbeat_interval = max(5.0, self.lease_seconds / 3)
            while not heartbeat_stopped.is_set():
                try:
                    await asyncio.wait_for(
                        heartbeat_stopped.wait(),
                        timeout=heartbeat_interval,
                    )
                    return
                except TimeoutError:
                    pass
                try:
                    renewed = await self.repository.heartbeat(
                        claim.event_id,
                        claim.lease_id,
                        lease_seconds=self.lease_seconds,
                    )
                except Exception:
                    lease_lost.set()
                    return
                if not renewed:
                    lease_lost.set()
                    return

        heartbeat_task = asyncio.create_task(maintain_lease())
        try:
            with correlation_scope(correlation_id):
                result = await effect(claim)
            if lease_lost.is_set():
                raise OutboxLeaseLost("outbox execution lease was lost")
        except OutboxDeferred as deferred:
            if lease_lost.is_set():
                raise OutboxLeaseLost("outbox execution lease was lost") from None
            if expected_type not in {"chunk.ready", "import.ready"}:
                await self.repository.fail_execution(
                    claim.event_id, claim.lease_id, "InvalidDeferral"
                )
                raise
            await self.repository.defer_execution(
                claim.event_id,
                claim.lease_id,
                deferred.next_attempt_at,
                reason=deferred.reason,
            )
            return cast(T, 0)
        except Exception as exc:
            if not lease_lost.is_set():
                await self.repository.fail_execution(
                    claim.event_id,
                    claim.lease_id,
                    type(exc).__name__,
                )
            raise
        finally:
            heartbeat_stopped.set()
            heartbeat_task.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat_task
        await self.repository.complete(claim.event_id, claim.lease_id)
        return result
