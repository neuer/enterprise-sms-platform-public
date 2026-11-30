"""状态报告原始密文落地、解析回写与 unmatched 保留。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from app.services.alert import alert_reference, emit_alert_best_effort
from app.services.crypto import CryptoService, EncryptionContext
from app.services.raw_lease import (
    MarkProcessedOptions,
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
from app.services.report_ingest_alerts import _ReportIngestAlertsMixin
from app.services.report_ingest_contracts import (
    SHANGHAI_TIMEZONE,
    VENDOR_LOCAL_TIME,
    AlertEmitter,
    FailureRateAlert,
    ProtectedReport,
    ReportApplyResult,
    ReportGateway,
    ReportRepository,
    _collect_vendor_custom_ids,
    _discard_unused_stream,
    _message_status,
    _normalized,
    _report_event_key,
    parse_report_item,
)
from app.vendor.zhihui import (
    VendorProtocolError,
    VendorResponseTooLarge,
    decode_pulled_payload,
)

if TYPE_CHECKING:
    from app.services.raw_spill_stream import RawSpillStream

__all__ = [
    "SHANGHAI_TIMEZONE",
    "VENDOR_LOCAL_TIME",
    "AlertEmitter",
    "FailureRateAlert",
    "ProtectedReport",
    "ReportApplyResult",
    "ReportGateway",
    "ReportIngestService",
    "ReportRepository",
    "_collect_vendor_custom_ids",
    "_discard_unused_stream",
    "_message_status",
    "_normalized",
    "_report_event_key",
]

LOGGER = logging.getLogger(__name__)


class ReportIngestService(_ReportIngestAlertsMixin):
    """先提交 raw 密文，再解析；任何解析错误保留 processed=false。"""

    def __init__(
        self,
        gateway: ReportGateway | None,
        repository: ReportRepository,
        crypto: CryptoService,
        *,
        alerts: AlertEmitter | None = None,
        spill: RawSpillStore | None = None,
    ) -> None:
        self.gateway = gateway
        self.repository = repository
        self.crypto = crypto
        self.alerts = alerts
        self.spill = spill
        self._spill_degraded = False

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

    async def _persist_lost_payload(
        self,
        source: str,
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
        payload_sha256 = hashlib.sha256(raw_payload).hexdigest()
        encrypted = self.crypto.encrypt_bound_bytes(
            raw_payload,
            EncryptionContext(
                domain="vendor-raw",
                table="raw_vendor_log",
                column="payload_enc",
                object_id=f"{source}:{payload_sha256}",
            ),
        )
        raw_id = await self._commit_raw(
            source=source,
            payload_sha256=payload_sha256,
            key_version=encrypted.key_version,
            http_status=status_code,
            content_encoding="identity",
            payload_enc=encrypted.payload,
            capture_state=capture_state,
            stream=stream,
        )
        if complete:
            await self.repository.mark_error(
                raw_id, f"{source} oversized payload persisted after consume gap"
            )
            await self._alert_oversized_complete(source)
        else:
            await self.repository.mark_error(
                raw_id, f"{source} truncated vendor response beyond recovery limit"
            )
            await self._alert_truncated(source)

    async def _spill_write(
        self,
        *,
        source: str,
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
                source=source,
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
            await self._alert_spill_quota(source)
            return None
        except Exception as exc:
            self._spill_degraded = True
            LOGGER.error(
                "raw spill write failed",
                extra={"source": source, "error_type": type(exc).__name__},
            )
            await emit_alert_best_effort(
                self.alerts,
                logger=LOGGER,
                log_message="raw spill alert unavailable",
                log_extra={"source": source},
                alert_type="vendor_raw_spill_failed",
                level="crit",
                title="raw spill 写盘失败，崩溃兜底暂不可用",
                detail={"source": source, "error_type": type(exc).__name__},
                dedup_key=f"vendor_raw_spill_failed:{source}",
            )
            return None

    async def _commit_raw(
        self,
        *,
        source: str,
        payload_sha256: str,
        key_version: int,
        http_status: int,
        content_encoding: str,
        payload_enc: bytes,
        capture_state: str,
        stream: RawSpillStream | None,
    ) -> int:
        """PostgreSQL 提交成功前不得删除 stream，除非 secondary spill 已 fsync。"""

        spill_path = await self._spill_write(
            source=source,
            payload_sha256=payload_sha256,
            key_version=key_version,
            http_status=http_status,
            content_encoding=content_encoding,
            payload_enc=payload_enc,
            capture_state=capture_state,
        )
        if spill_path is not None and stream is not None:
            stream.discard()
        try:
            raw_id = await self.repository.persist_raw(
                payload_enc=payload_enc,
                payload_sha256=payload_sha256,
                key_version=key_version,
                http_status=http_status,
                content_encoding=content_encoding,
                custom_ids=[],
                item_count=0,
                capture_state=capture_state,
            )
        except Exception as error:
            await self._alert_consume_gap(source, type(error).__name__)
            raise
        if stream is not None:
            stream.discard()
        if spill_path is not None:
            spill_path.unlink(missing_ok=True)
        self._spill_remove(source, payload_sha256)
        return raw_id

    def _spill_remove(self, source: str, payload_sha256: str) -> None:
        """DB 已落库后清理 spill；清理失败无害，只记日志。"""

        if self.spill is None:
            return
        try:
            self.spill.remove(source, payload_sha256)
        except Exception as exc:
            LOGGER.warning(
                "raw spill cleanup failed",
                extra={"source": source, "error_type": type(exc).__name__},
            )

    def validate_existing(self, data: object) -> None:
        """重评估复用当前逐项解析器，只在内存校验，不写业务事实。"""

        if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
            raise VendorProtocolError("GetReport.data must be an object array")
        for item in data:
            try:
                self._parse(item)
            except (ValueError, KeyError, TypeError):
                raise VendorProtocolError("vendor report item parsing failed") from None

    def _parse(self, item: Mapping[str, object]) -> ProtectedReport:
        return parse_report_item(self.crypto, item)

    async def recover_spills(self) -> int:
        """把落库前崩溃留下的加密 spill 恢复进 raw_vendor_log。"""

        if self.spill is None:
            return 0
        reclaim = getattr(self.spill, "reclaim_idle", None)
        if callable(reclaim):
            result = await asyncio.to_thread(reclaim, "report", self.crypto)
            if result:
                await self._alert_header_only("report", result)
            await self._alert_artifact_quarantine("report", result)
            await self._alert_cipherq_manifest_only("report", result)
        recovered = 0
        attempted = 0
        used_bytes = 0
        started_at = time.monotonic()
        budget = getattr(self.spill, "recover_budget", None) or RecoverRoundBudget()
        for record in iter_records_for_recover(self.spill, self.crypto, "report"):
            if budget.exhausted(recovered=attempted, used_bytes=used_bytes, started_at=started_at):
                break
            size = int(getattr(record, "recover_weight_bytes", 0) or len(record.payload_enc))
            if not spill_file_identity_matches(record):
                LOGGER.warning(
                    "raw spill recover skipped identity mismatch",
                    extra={"source": "report", "kind": "spill"},
                )
                attempted += 1
                used_bytes += size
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
                await self._alert_consume_gap("report", type(error).__name__)
                attempted += 1
                used_bytes += size
                continue
            if capture_state == CAPTURE_TRUNCATED:
                await self.repository.mark_error(
                    raw_id, "report truncated vendor response beyond recovery limit"
                )
                await self._alert_truncated("report")
            elif capture_state == CAPTURE_PROTOCOL_INVALID:
                await self.repository.mark_error(raw_id, "report protocol-invalid vendor response")
                await self._alert_protocol_invalid("report")
            elif capture_state == CAPTURE_COMPLETE_TOO_LARGE:
                await self.repository.mark_error(
                    raw_id, "report oversized payload persisted after consume gap"
                )
                await self._alert_oversized_complete("report")
            elif capture_state == CAPTURE_UNKNOWN_LEGACY:
                await self.repository.mark_error(
                    raw_id, "report unknown-legacy unauthenticated spill"
                )
                await self._alert_unknown_legacy("report")
            if record.quarantined:
                await self._alert_quarantine("report", record.stream_id)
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
            attempted += 1
            used_bytes += size
            recovered += 1
        await self._alert_artifact_quarantine("report", getattr(self.spill, "last_reclaim", None))
        await self._alert_cipherq_manifest_only("report", getattr(self.spill, "last_reclaim", None))
        return recovered

    async def poll_once(self, *, check_lease: Callable[[], None] | None = None) -> int:
        if self.gateway is None:
            raise RuntimeError("report gateway is not configured")
        self._spill_degraded = False
        await self.recover_spills()
        if check_lease is not None:
            check_lease()
        stream = None
        if self.spill is not None:
            try:
                stream = self.spill.open_stream("report", self.crypto)
            except SpillQuotaExceeded:
                await self._alert_spill_quota("report")
                raise
        try:
            with manage_raw_spill_stream(stream):
                pulled = await self.gateway.get_report_raw(body_sink=stream)
        except VendorResponseTooLarge as error:
            if error.raw_body:
                await self._persist_lost_payload(
                    "report",
                    error.raw_body,
                    status_code=error.status_code if error.status_code is not None else 0,
                    complete=error.complete,
                    stream=stream,
                )
            else:
                await self._alert_consume_gap("report", type(error).__name__)
            raise
        except Exception as error:
            await self._alert_consume_gap("report", type(error).__name__)
            raise
        payload_sha256 = hashlib.sha256(pulled.raw_payload).hexdigest()
        encrypted = self.crypto.encrypt_bound_bytes(
            pulled.raw_payload,
            EncryptionContext(
                domain="vendor-raw",
                table="raw_vendor_log",
                column="payload_enc",
                object_id=f"report:{payload_sha256}",
            ),
        )
        capture_state = CAPTURE_PROTOCOL_INVALID if pulled.protocol_invalid else CAPTURE_COMPLETE
        raw_id = await self._commit_raw(
            source="report",
            payload_sha256=payload_sha256,
            key_version=encrypted.key_version,
            http_status=pulled.status_code,
            content_encoding=pulled.content_encoding,
            payload_enc=encrypted.payload,
            capture_state=capture_state,
            stream=stream,
        )
        if check_lease is not None:
            check_lease()
        if is_non_replayable_capture(capture_state):
            await self.repository.mark_error(raw_id, "report protocol-invalid vendor response")
            await self._alert_protocol_invalid("report")
            raise RuntimeError("report vendor response protocol-invalid")
        try:
            data = decode_pulled_payload(pulled, "GetReport")
        except Exception as error:
            await self.repository.mark_error(
                raw_id,
                f"{type(error).__name__}: vendor response parsing failed",
                exc=error,
            )
            raise
        processed = await self.process_existing(raw_id, data)
        if self._spill_degraded:
            raise RawSpillDegraded("report raw spill write degraded")
        return processed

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
                if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
                    raise ValueError("GetReport.data must be an object array")
                # custom_ids 索引元数据在共享路径重建：spill 恢复与人工/自动重放
                # 落库的 raw 同样要对 uncertain 定位可见（规则 4 数据源）。
                custom_ids = await self.repository.filter_known_custom_ids(
                    _collect_vendor_custom_ids(data)
                )
                await self.repository.update_metadata(
                    raw_id,
                    custom_ids=custom_ids,
                    item_count=len(data),
                    **({} if lease is None else {"lease": lease}),
                )
                skipped = 0
                for index, item in enumerate(data):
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
            if skipped:
                await self.repository.mark_error(
                    raw_id,
                    f"skipped {skipped} invalid report items",
                    lease=lease,
                )
                await self._alert_skipped(raw_id, skipped, source="report")
                return len(data)
            mark_kwargs: MarkProcessedOptions = {}
            if lease is not None:
                mark_kwargs["lease"] = lease
            if system_audit_intent:
                mark_kwargs["system_audit_intent"] = True
            if beat is not None:
                beat.raise_if_lost()
            await self.repository.mark_processed(raw_id, **mark_kwargs)
            return len(data)
