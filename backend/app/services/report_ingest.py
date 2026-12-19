"""回执和上行回复共用的原报文采集流程，以及回执解析和业务回写。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Protocol
from zoneinfo import ZoneInfo

from app.services.alert import AlertSink, alert_reference
from app.services.crypto import CryptoService, EncryptionContext
from app.services.masking import mask_phone_text
from app.services.raw_capture_alerts import RawCaptureAlerts, RawSource
from app.services.raw_lease import (
    MarkProcessedOptions,
    RawLeaseHeartbeat,
    RawLeaseLost,
    RawProcessingLease,
    bind_raw_lease_heartbeat,
    remember_if_supported,
)
from app.services.raw_spill import (
    CAPTURE_COMPLETE,
    CAPTURE_COMPLETE_TOO_LARGE,
    CAPTURE_PROTOCOL_INVALID,
    CAPTURE_TRUNCATED,
    CAPTURE_UNKNOWN_LEGACY,
    RawSpillDegraded,
    RawSpillStore,
    RecoverRoundBudget,
    SpillQuotaExceeded,
    durable_persist_capture_state,
    is_non_replayable_capture,
    iter_records_for_recover,
    manage_raw_spill_stream,
    spill_file_identity_matches,
)
from app.vendor.identifiers import (
    degrade_vendor_identifier,
    protect_vendor_custom_id,
    protect_vendor_task_id,
    validate_vendor_custom_id,
)
from app.vendor.zhihui import (
    RawPulledPayload,
    VendorProtocolError,
    VendorResponseTooLarge,
    decode_pulled_payload,
)

if TYPE_CHECKING:
    from app.services.raw_spill_stream import RawSpillStream

VENDOR_LOCAL_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?")
SHANGHAI_TIMEZONE = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True, slots=True)
class ProtectedReport:
    event_key: str
    vendor_task_id: str
    custom_id: str
    match_custom_id: str
    phone_enc: bytes
    phone_hmac: str
    phone_mask: str
    key_version: int
    report_status: int
    message_status: str
    report_desc: str
    report_time: datetime
    phone_hmacs: tuple[str, ...]
    vendor_id: str = "zhihui"


@dataclass(frozen=True, slots=True)
class FailureRateAlert:
    batch_id: int
    batch_no: str
    delivered: int
    failed: int
    threshold: int


@dataclass(frozen=True, slots=True)
class ReportApplyResult:
    """报告已匹配的投影结果；仅 changed=true 允许派生统计与回调。"""

    batch_id: int
    changed: bool


class ReportGateway(Protocol):
    async def get_report_raw(self, body_sink: object | None = None) -> RawPulledPayload: ...


class RawRepository(Protocol):
    async def persist_raw(self, **values: object) -> int: ...

    async def update_metadata(
        self,
        raw_id: int,
        *,
        custom_ids: list[str],
        item_count: int,
        lease: RawProcessingLease | None = None,
    ) -> None: ...

    async def filter_known_custom_ids(self, custom_ids: list[str]) -> list[str]: ...

    async def mark_processed(
        self,
        raw_id: int,
        *,
        lease: RawProcessingLease | None = None,
        system_audit_intent: bool = False,
    ) -> None: ...

    async def mark_error(
        self,
        raw_id: int,
        error: str,
        *,
        lease: RawProcessingLease | None = None,
        exc: BaseException | None = None,
    ) -> None: ...


class ReportRepository(RawRepository, Protocol):
    async def apply_report(
        self,
        raw_id: int,
        report: ProtectedReport,
    ) -> ReportApplyResult | None: ...

    async def failure_rate_candidate(self, batch_id: int) -> FailureRateAlert | None: ...

    async def persist_unmatched(self, raw_id: int, report: ProtectedReport) -> None: ...


def normalize_vendor_item(item: Mapping[str, object]) -> dict[str, object]:
    return {str(key).strip(): value for key, value in item.items()}


def collect_vendor_custom_ids(data: Sequence[Mapping[str, object]]) -> list[str]:
    """逐条校验 customId；非法或空值跳过，避免一条坏数据打断整批索引。"""

    collected: set[str] = set()
    for item in data:
        # 与逐条解析的键名去空白规则一致，后者覆盖前者，索引阶段无须复制整条记录。
        raw = None
        for key, value in item.items():
            if str(key).strip() == "customId":
                raw = value
        if not isinstance(raw, str):
            continue
        try:
            normalized = validate_vendor_custom_id(raw)
        except ValueError:
            continue
        if normalized:
            collected.add(normalized)
    return sorted(collected)


def parse_vendor_time(raw: str, field: str) -> datetime:
    """保留厂商显式时区；只允许规定的无时区格式按上海时间解释。"""

    try:
        timestamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{field} format is invalid") from None
    if timestamp.tzinfo is None:
        if VENDOR_LOCAL_TIME.fullmatch(raw) is None:
            raise ValueError(f"{field} must include timezone")
        timestamp = timestamp.replace(tzinfo=SHANGHAI_TIMEZONE)
    if timestamp.utcoffset() is None:
        raise ValueError(f"{field} timezone must define an offset")
    return timestamp


def inbound_task_id(crypto: CryptoService, value: object) -> tuple[str, str]:
    """空或非法 taskId 仍保留事件；原值仅在内存参与去重，持久化只用伪标识。"""

    if not isinstance(value, str):
        raise ValueError("taskId must be a string")
    normalized = value.strip()
    try:
        return protect_vendor_task_id(crypto, normalized)
    except ValueError:
        return normalized, degrade_vendor_identifier(crypto, normalized, domain="vendor-task-id")


def _message_status(report_status: int) -> str:
    if report_status == 1:
        return "delivered"
    if report_status in {2, 99}:
        return "failed"
    if report_status == 0:
        return "unknown"
    return "other"


def _report_event_key(
    *,
    vendor_task_id: str,
    custom_id: str,
    canonical_phone_hmac: str,
    report_status: int,
    report_desc: str,
    report_time: datetime,
) -> str:
    """生成不含明文 PII、跨活动密钥切换稳定的报告事实键。"""

    timestamp = report_time.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    values = (
        vendor_task_id,
        custom_id,
        canonical_phone_hmac,
        str(report_status),
        report_desc,
        timestamp,
    )
    canonical = "".join(f"{len(value.encode('utf-8'))}:{value}" for value in values)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def parse_report_item(crypto: CryptoService, item: Mapping[str, object]) -> ProtectedReport:
    """将单条 GetReport 明文项立即保护为无明文手机号的报告事实对象。"""

    value = normalize_vendor_item(item)
    required = {
        "taskId",
        "customId",
        "phone",
        "reportStatus",
        "reportDescription",
        "reportTime",
    }
    if not required.issubset(value):
        raise ValueError("report fields are incomplete")
    status = value["reportStatus"]
    if not isinstance(status, int) or isinstance(status, bool):
        raise ValueError("reportStatus must be an integer")
    if status not in {0, 1, 2, 3, 99}:
        raise ValueError("reportStatus is outside the vendor contract")
    raw_report_time = value["reportTime"]
    if not isinstance(raw_report_time, str):
        raise ValueError("reportTime must be a string")
    report_time = parse_vendor_time(raw_report_time, "reportTime")
    phone = str(value["phone"])
    # 报告携带的号码密文只在 unmatched_report 的授权导出边界解密；
    # 匹配报告使用 sms_message 原始四元组，不解密该副本。
    protected = crypto.protect_phone(phone, table="unmatched_report")
    hmac_candidates = crypto.hmac_candidates(phone)
    phone_hmacs = tuple(hmac_candidates.values())
    report_desc = mask_phone_text(str(value["reportDescription"]))[:128]
    raw_task_id, vendor_task_id = inbound_task_id(crypto, value["taskId"])
    raw_custom_value = value["customId"]
    if not isinstance(raw_custom_value, str):
        raise ValueError("customId must be a string")
    normalized_custom = raw_custom_value.strip()
    match_custom_id = ""
    try:
        if not normalized_custom:
            raise ValueError("customId is empty")
        match_custom_id, custom_id = protect_vendor_custom_id(
            crypto,
            normalized_custom,
        )
    except ValueError:
        # 空/非法 customId 必非本平台在途消息：跳过批次匹配、直接落
        # unmatched_report 保留事实，不再把整个 raw 钉死在重放循环。
        custom_id = degrade_vendor_identifier(
            crypto,
            normalized_custom,
            domain="vendor-custom-id",
        )
    return ProtectedReport(
        event_key=_report_event_key(
            vendor_task_id=raw_task_id,
            custom_id=normalized_custom,
            canonical_phone_hmac=hmac_candidates[min(hmac_candidates)],
            report_status=status,
            report_desc=report_desc,
            report_time=report_time,
        ),
        vendor_task_id=vendor_task_id,
        custom_id=custom_id,
        match_custom_id=match_custom_id,
        phone_enc=protected.phone_enc,
        phone_hmac=protected.phone_hmac,
        phone_mask=protected.phone_mask,
        key_version=protected.key_version,
        report_status=status,
        message_status=_message_status(status),
        report_desc=report_desc,
        report_time=report_time,
        phone_hmacs=phone_hmacs,
    )


LOGGER = logging.getLogger(__name__)


class RawIngestService[Gateway, Repository: RawRepository](ABC):
    """按来源隔离采集和恢复。加密落库成功后，才把解析交给对应的业务处理器。"""

    _source: ClassVar[RawSource]
    _operation: ClassVar[str]
    _logger: ClassVar[logging.Logger]

    def __init__(
        self,
        gateway: Gateway | None,
        repository: Repository,
        crypto: CryptoService,
        *,
        alerts: AlertSink | None = None,
        spill: RawSpillStore | None = None,
    ) -> None:
        self.gateway = gateway
        self.repository = repository
        self.crypto = crypto
        self.alerts = alerts
        self.capture_alerts = RawCaptureAlerts(self._source, alerts, self._logger)
        self.spill = spill
        self._spill_degraded = False

    @abstractmethod
    def _pull(self, gateway: Gateway, stream: RawSpillStream | None) -> Awaitable[RawPulledPayload]:
        """只向当前来源的厂商接口拉取一次。"""

    @abstractmethod
    async def process_existing(self, raw_id: int, data: object) -> int:
        """解析已独立提交的原报文。"""

    @abstractmethod
    def _parse(self, item: Mapping[str, object]) -> object:
        """按来源进行单条解析和敏感数据保护。"""

    def validate_existing(self, data: object) -> None:
        """重评估复用当前逐项解析器，只在内存校验，不写业务事实。"""

        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise VendorProtocolError(f"{self._operation}.data must be an object array")
        for item in data:
            try:
                self._parse(item)
            except (ValueError, KeyError, TypeError):
                raise VendorProtocolError(f"vendor {self._source} item parsing failed") from None

    async def _index_items(
        self, raw_id: int, data: object, lease: RawProcessingLease | None
    ) -> list[dict[str, object]]:
        """轮询、恢复和重放都重建索引，使已知 customId 可供核对未知发送结果。"""

        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise ValueError(f"{self._operation}.data must be an object array")
        custom_ids = await self.repository.filter_known_custom_ids(collect_vendor_custom_ids(data))
        await self.repository.update_metadata(
            raw_id,
            custom_ids=custom_ids,
            item_count=len(data),
            **({} if lease is None else {"lease": lease}),
        )
        return data

    async def _finish_raw(
        self,
        raw_id: int,
        skipped: int,
        *,
        beat: RawLeaseHeartbeat | None,
        lease: RawProcessingLease | None,
        system_audit_intent: bool,
    ) -> None:
        """有坏条目时保留原报文待重放，全部完成才在有效租约下写成功终态。"""

        if skipped:
            await self.repository.mark_error(
                raw_id, f"skipped {skipped} invalid {self._source} items", lease=lease
            )
            await self.capture_alerts.skipped(raw_id, skipped)
            return
        options: MarkProcessedOptions = {}
        if lease is not None:
            options["lease"] = lease
        if system_audit_intent:
            options["system_audit_intent"] = True
        if beat is not None:
            beat.raise_if_lost()
        await self.repository.mark_processed(raw_id, **options)

    async def _persist_lost_payload(
        self,
        raw_payload: bytes,
        *,
        status_code: int,
        complete: bool,
        stream: RawSpillStream | None = None,
    ) -> None:
        # raw_vendor_log.http_status 约束为 100..599；异常路径缺失或越界时
        # 记 200（响应体已被读到才可能超限），否则兜底落库必然违约失败。
        if not 100 <= status_code <= 599:
            status_code = 200
        capture_state = CAPTURE_COMPLETE_TOO_LARGE if complete else CAPTURE_TRUNCATED
        raw_id = await self._commit_raw(
            raw_payload,
            http_status=status_code,
            content_encoding="identity",
            capture_state=capture_state,
            stream=stream,
        )
        await self._mark_capture_error(raw_id, capture_state)

    async def _mark_capture_error(self, raw_id: int, capture_state: str) -> None:
        """当轮拉取与崩溃恢复对同一类异常保留相同的失败原因和告警。"""

        if capture_state == CAPTURE_TRUNCATED:
            await self.repository.mark_error(
                raw_id, f"{self._source} truncated vendor response beyond recovery limit"
            )
            await self.capture_alerts.truncated()
        elif capture_state == CAPTURE_PROTOCOL_INVALID:
            await self.repository.mark_error(
                raw_id, f"{self._source} protocol-invalid vendor response"
            )
            await self.capture_alerts.protocol_invalid()
        elif capture_state == CAPTURE_COMPLETE_TOO_LARGE:
            await self.repository.mark_error(
                raw_id, f"{self._source} oversized payload persisted after consume gap"
            )
            await self.capture_alerts.oversized_complete()
        elif capture_state == CAPTURE_UNKNOWN_LEGACY:
            await self.repository.mark_error(
                raw_id, f"{self._source} unknown-legacy unauthenticated spill"
            )
            await self.capture_alerts.unknown_legacy()

    async def _spill_write(
        self,
        *,
        payload_sha256: str,
        key_version: int,
        http_status: int,
        content_encoding: str,
        payload_enc: bytes,
        capture_state: str = CAPTURE_COMPLETE,
    ) -> Path | None:
        """secondary spill 必须回报成败；失败只告警，不得当作已形成持久副本。"""

        if self.spill is None:
            return None
        try:
            return self.spill.write(
                source=self._source,
                payload_sha256=payload_sha256,
                key_version=key_version,
                http_status=http_status,
                content_encoding=content_encoding,
                payload_enc=payload_enc,
                crypto=self.crypto,
                capture_state=capture_state,
            )
        except SpillQuotaExceeded:
            self._spill_degraded = True
            await self.capture_alerts.spill_quota()
            return None
        except Exception as exc:
            self._spill_degraded = True
            self._logger.error(
                "raw spill write failed",
                extra={"source": self._source, "error_type": type(exc).__name__},
            )
            await self.capture_alerts.spill_failed(type(exc).__name__)
            return None

    async def _commit_raw(
        self,
        raw_payload: bytes,
        *,
        http_status: int,
        content_encoding: str,
        capture_state: str,
        stream: RawSpillStream | None,
    ) -> int:
        """PostgreSQL 提交成功前不得删除 stream，除非 secondary spill 已 fsync。"""

        payload_sha256 = hashlib.sha256(raw_payload).hexdigest()
        encrypted = self.crypto.encrypt_bound_bytes(
            raw_payload,
            EncryptionContext(
                domain="vendor-raw",
                table="raw_vendor_log",
                column="payload_enc",
                object_id=f"{self._source}:{payload_sha256}",
            ),
        )
        spill_path = await self._spill_write(
            payload_sha256=payload_sha256,
            key_version=encrypted.key_version,
            http_status=http_status,
            content_encoding=content_encoding,
            payload_enc=encrypted.payload,
            capture_state=capture_state,
        )
        if spill_path is not None and stream is not None:
            stream.discard()
        try:
            raw_id = await self.repository.persist_raw(
                payload_enc=encrypted.payload,
                payload_sha256=payload_sha256,
                key_version=encrypted.key_version,
                http_status=http_status,
                content_encoding=content_encoding,
                custom_ids=[],
                item_count=0,
                capture_state=capture_state,
            )
        except Exception as error:
            await self.capture_alerts.consume_gap(type(error).__name__)
            raise
        if stream is not None:
            stream.discard()
        if spill_path is not None:
            spill_path.unlink(missing_ok=True)
        self._spill_remove(self._source, payload_sha256)
        return raw_id

    def _spill_remove(self, source: str, payload_sha256: str) -> None:
        """DB 已落库后清理 spill；清理失败无害，只记日志。"""

        if self.spill is None:
            return
        try:
            self.spill.remove(source, payload_sha256)
        except OSError as exc:
            self._logger.warning(
                "raw spill cleanup failed",
                extra={"source": source, "error_type": type(exc).__name__},
            )

    async def recover_spills(self) -> int:
        """把落库前崩溃留下的加密 spill 恢复进 raw_vendor_log。"""

        if self.spill is None:
            return 0
        reclaim = getattr(self.spill, "reclaim_idle", None)
        if callable(reclaim):
            result = await asyncio.to_thread(reclaim, self._source, self.crypto)
            if result:
                await self.capture_alerts.header_only(result)
            await self.capture_alerts.recovered(result)
        recovered = 0
        attempted = 0
        used_bytes = 0
        started_at = time.monotonic()
        budget = getattr(self.spill, "recover_budget", None) or RecoverRoundBudget()
        for record in iter_records_for_recover(self.spill, self.crypto, self._source):
            if budget.exhausted(recovered=attempted, used_bytes=used_bytes, started_at=started_at):
                break
            attempted += 1
            used_bytes += int(getattr(record, "recover_weight_bytes", 0) or len(record.payload_enc))
            if not spill_file_identity_matches(record):
                self._logger.warning(
                    "raw spill recover skipped identity mismatch",
                    extra={"source": self._source, "kind": "spill"},
                )
                continue
            capture_state = durable_persist_capture_state(record)
            try:
                raw_id = await self.repository.persist_raw(
                    payload_enc=record.payload_enc,
                    payload_sha256=record.payload_sha256,
                    key_version=record.key_version,
                    http_status=record.http_status,
                    content_encoding=record.content_encoding,
                    custom_ids=[],
                    item_count=0,
                    capture_state=capture_state,
                    acquire_processing_lease=capture_state != CAPTURE_COMPLETE,
                )
            except Exception as error:
                await self.capture_alerts.consume_gap(type(error).__name__)
                continue
            if capture_state != CAPTURE_COMPLETE:
                await self._mark_capture_error(raw_id, capture_state)
            if record.quarantined:
                await self.capture_alerts.quarantine(record.stream_id)
            if record.path.name.endswith((".cq", ".cq.wip")):
                remover = getattr(self.spill, "remove_claimed_cipherq", None)
                if callable(remover):
                    remover(record.path)
                else:
                    record.path.unlink(missing_ok=True)
            else:
                record.path.unlink(missing_ok=True)
                self._spill_remove(record.source, record.payload_sha256)
            if record.stream_id:
                self.spill.remove_stream(record.source, record.stream_id)
            recovered += 1
        await self.capture_alerts.recovered(getattr(self.spill, "last_reclaim", None))
        return recovered

    async def poll_once(self, *, check_lease: Callable[[], None] | None = None) -> int:
        if self.gateway is None:
            raise RuntimeError(f"{self._source} gateway is not configured")
        self._spill_degraded = False
        await self.recover_spills()
        if check_lease is not None:
            check_lease()
        stream = None
        if self.spill is not None:
            try:
                stream = self.spill.open_stream(self._source, self.crypto)
            except SpillQuotaExceeded:
                await self.capture_alerts.spill_quota()
                raise
        try:
            with manage_raw_spill_stream(stream):
                pulled = await self._pull(self.gateway, stream)
        except VendorResponseTooLarge as error:
            if error.raw_body:
                await self._persist_lost_payload(
                    error.raw_body,
                    status_code=error.status_code if error.status_code is not None else 0,
                    complete=error.complete,
                    stream=stream,
                )
            else:
                await self.capture_alerts.consume_gap(type(error).__name__)
            raise
        except Exception as error:
            await self.capture_alerts.consume_gap(type(error).__name__)
            raise
        capture_state = CAPTURE_PROTOCOL_INVALID if pulled.protocol_invalid else CAPTURE_COMPLETE
        raw_id = await self._commit_raw(
            pulled.raw_payload,
            http_status=pulled.status_code,
            content_encoding=pulled.content_encoding,
            capture_state=capture_state,
            stream=stream,
        )
        if check_lease is not None:
            check_lease()
        if is_non_replayable_capture(capture_state):
            await self._mark_capture_error(raw_id, capture_state)
            raise RuntimeError(f"{self._source} vendor response protocol-invalid")
        try:
            data = decode_pulled_payload(pulled, self._operation)
        except Exception as error:
            await self.repository.mark_error(
                raw_id,
                f"{type(error).__name__}: vendor response parsing failed",
                exc=error,
            )
            raise
        processed = await self.process_existing(raw_id, data)
        if self._spill_degraded:
            raise RawSpillDegraded(f"{self._source} raw spill write degraded")
        return processed


class ReportIngestService(RawIngestService[ReportGateway, ReportRepository]):
    """先提交 raw 密文，再解析；任何解析错误保留 processed=false。"""

    _source = "report"
    _operation = "GetReport"
    _logger = LOGGER

    def _pull(
        self, gateway: ReportGateway, stream: RawSpillStream | None
    ) -> Awaitable[RawPulledPayload]:
        return gateway.get_report_raw(body_sink=stream)

    async def _alert_failure_rate(self, batch_id: int) -> None:
        if self.alerts is None:
            return
        try:
            candidate = await self.repository.failure_rate_candidate(batch_id)
            if candidate is None:
                return
            denominator = candidate.delivered + candidate.failed
            reference, reference_detail = alert_reference("batch_no", candidate.batch_no)
            await self.alerts.emit(
                alert_type="failure_rate",
                level="warn",
                title="批次失败率超过阈值",
                detail={
                    **reference_detail,
                    "delivered": candidate.delivered,
                    "failed": candidate.failed,
                    "failure_rate_percent": round(candidate.failed * 100 / denominator, 2),
                    "threshold_percent": candidate.threshold,
                },
                dedup_key=f"failure_rate:{reference}",
            )
        except Exception as exc:
            LOGGER.error(
                "failure rate alert unavailable",
                extra={"batch_id": batch_id, "error_type": type(exc).__name__},
            )

    def _parse(self, item: Mapping[str, object]) -> ProtectedReport:
        return parse_report_item(self.crypto, item)

    async def process_existing(
        self,
        raw_id: int,
        data: object,
        *,
        lease: RawProcessingLease | None = None,
        system_audit_intent: bool = False,
    ) -> int:
        """解析已独立提交的 raw；供轮询、spill 恢复与受控重放共用。"""

        remember_if_supported(self.repository, lease)
        token = lease or getattr(self.repository, "_leases", {}).get(raw_id)
        async with bind_raw_lease_heartbeat(self.repository, token) as beat:
            # 事件仍逐条短事务提交；告警候选按 100 行/1 秒片段合并同批查询。
            changed_batches: set[int] = set()
            alert_deadline = time.monotonic() + 1.0

            async def flush_failure_rates() -> None:
                for batch_id in sorted(changed_batches):
                    await self._alert_failure_rate(batch_id)
                changed_batches.clear()

            try:
                items = await self._index_items(raw_id, data, lease)
                skipped = 0
                for index, item in enumerate(items):
                    if beat is not None:
                        beat.raise_if_lost()
                    if index and (index % 100 == 0 or time.monotonic() >= alert_deadline):
                        await flush_failure_rates()
                        alert_deadline = time.monotonic() + 1.0
                    try:
                        report = self._parse(item)
                    except (ValueError, KeyError, TypeError) as error:
                        skipped += 1
                        LOGGER.warning(
                            "skipping invalid report item",
                            extra={
                                "raw_id": raw_id,
                                "item_index": index,
                                "error_type": type(error).__name__,
                            },
                        )
                        continue
                    if report.match_custom_id:
                        applied = await self.repository.apply_report(raw_id, report)
                    else:
                        # 空/非法 customId 无可匹配的平台批次；空串匹配可能
                        # 误连旧发送的空 custom_id 分片，必须直接落 unmatched。
                        applied = None
                    if applied is None:
                        await self.repository.persist_unmatched(raw_id, report)
                    elif applied.changed:
                        changed_batches.add(applied.batch_id)
                    if beat is not None:
                        beat.raise_if_lost()
            except RawLeaseLost:
                raise
            except Exception as error:
                await flush_failure_rates()
                await self.repository.mark_error(
                    raw_id,
                    f"{type(error).__name__}: report persistence failed",
                    exc=error,
                    lease=lease,
                )
                raise
            await flush_failure_rates()
            await self._finish_raw(
                raw_id, skipped, beat=beat, lease=lease, system_audit_intent=system_audit_intent
            )
            return len(items)
