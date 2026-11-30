"""状态报告 raw 捕获异常、spill 隔离与跳过条目的无 PII 告警辅助。"""

from __future__ import annotations

import logging

from app.services.alert import alert_reference, emit_alert_best_effort
from app.services.report_ingest_contracts import AlertEmitter

LOGGER = logging.getLogger("app.services.report_ingest")


def _as_int(value: object) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value:
        return int(value)
    return 0


def _attr_int(target: object, name: str) -> int:
    return _as_int(getattr(target, name, 0))


class _ReportIngestAlertsMixin:
    """封装 GetReport 捕获与 spill 恢复告警，载荷绝不含明文号码或磁盘路径。"""

    alerts: AlertEmitter | None

    async def _alert_consume_gap(self, source: str, error_type: str) -> None:
        await emit_alert_best_effort(
            self.alerts,
            logger=LOGGER,
            log_message="vendor raw persist alert unavailable",
            log_extra={"source": source},
            alert_type="vendor_raw_persist_failed",
            level="crit",
            title="厂商拉走即消费响应未能落库，需人工介入",
            detail={"source": source, "error_type": error_type},
            dedup_key=f"vendor_raw_persist_failed:{source}",
        )

    async def _alert_truncated(self, source: str) -> None:
        await self._emit_capture_alert(
            source,
            alert_type="vendor_raw_truncated",
            title="厂商拉走即消费响应被截断，不得当作正常可重放 raw",
        )

    async def _alert_protocol_invalid(self, source: str) -> None:
        await self._emit_capture_alert(
            source,
            alert_type="vendor_raw_protocol_invalid",
            title="厂商拉走即消费响应协议异常，不得当作正常可重放 raw",
        )

    async def _alert_unknown_legacy(self, source: str) -> None:
        await self._emit_capture_alert(
            source,
            alert_type="vendor_raw_unknown_legacy",
            title="未认证 raw spill 已进入人工盘点，不得默认 complete 或自动重放",
        )

    async def _alert_quarantine(self, source: str, stream_id: str) -> None:
        """terminal 失败的 quarantine 告警不可被恢复路径静默吞掉。"""

        if self.alerts is None:
            LOGGER.error(
                "vendor raw stream quarantined without alert sink",
                extra={"source": source},
            )
            return
        reference, reference_detail = alert_reference("stream_id", stream_id)
        await emit_alert_best_effort(
            self.alerts,
            logger=LOGGER,
            log_message="vendor raw quarantine alert unavailable",
            log_extra={"source": source},
            alert_type="vendor_raw_stream_quarantined",
            level="crit",
            title="raw spill terminal 不完整，已认证 chunk 已隔离为截断事实",
            detail={"source": source, **reference_detail},
            dedup_key=f"vendor_raw_stream_quarantined:{source}:{reference}",
        )

    async def _alert_oversized_complete(self, source: str) -> None:
        await self._emit_capture_alert(
            source,
            alert_type="vendor_raw_oversized_complete",
            title="厂商拉走即消费响应完整但超过自动解析上限",
        )

    async def _alert_spill_quota(self, source: str) -> None:
        await self._emit_capture_alert(
            source,
            alert_type="vendor_raw_spill_quota_exceeded",
            title="raw spill 配额已满，已停止继续拉取以防消费缺口",
        )

    async def _alert_artifact_quarantine(self, source: str, result: object) -> None:
        """不可认证/损坏/孤儿对象离开活动配额必须可观测；载荷不含 PII 或路径。"""

        isolated = _attr_int(result, "isolated")
        temps = _attr_int(result, "temps_reclaimed")
        expired = _attr_int(result, "quarantine_expired")
        dropped = _attr_int(result, "quarantine_capacity_dropped")
        key_unavailable = _attr_int(result, "key_unavailable")
        transient_io = _attr_int(result, "transient_io")
        auth_failed = _attr_int(result, "auth_failed")
        if (
            isolated < 1
            and temps < 1
            and expired < 1
            and dropped < 1
            and key_unavailable < 1
            and transient_io < 1
        ):
            return
        if self.alerts is None:
            LOGGER.error(
                "vendor raw nonactive quarantine without alert sink",
                extra={"source": source},
            )
            return
        await emit_alert_best_effort(
            self.alerts,
            logger=LOGGER,
            log_message="vendor raw nonactive quarantine alert unavailable",
            log_extra={"source": source},
            alert_type="vendor_raw_nonactive_quarantine",
            level="crit",
            title="raw spill 不可恢复对象已隔离到非活动配额，活动拉取容量已释放",
            detail={
                "source": source,
                "isolated": isolated,
                "temps_reclaimed": temps,
                "unauthenticated_partial": _attr_int(result, "unauthenticated_partial"),
                "orphans": _attr_int(result, "orphans"),
                "quarantine_expired": expired,
                "quarantine_capacity_dropped": dropped,
                "key_unavailable": key_unavailable,
                "transient_io": transient_io,
                "auth_failed": auth_failed,
            },
            dedup_key=f"vendor_raw_nonactive_quarantine:{source}",
        )
        if dropped < 1:
            return
        await emit_alert_best_effort(
            self.alerts,
            logger=LOGGER,
            log_message="vendor raw quarantine capacity alert unavailable",
            log_extra={"source": source},
            alert_type="vendor_raw_quarantine_capacity",
            level="crit",
            title="raw spill 非活动隔离已达容量，已丢弃最旧无 PII 证据",
            detail={"source": source, "dropped": dropped},
            dedup_key=f"vendor_raw_quarantine_capacity:{source}",
        )

    async def _alert_cipherq_manifest_only(self, source: str, result: object) -> None:
        """清单无密文必须有确定终态告警；载荷不含路径或密文。"""

        dropped = _attr_int(result, "cipherq_manifest_only")
        if dropped < 1 or self.alerts is None:
            return
        await emit_alert_best_effort(
            self.alerts,
            logger=LOGGER,
            log_message="vendor raw cipherq manifest-only alert unavailable",
            log_extra={"source": source},
            alert_type="vendor_raw_cipherq_manifest_only",
            level="crit",
            title="raw spill cipherq 清单缺少密文，已记确定终态",
            detail={"source": source, "dropped": dropped},
            dedup_key=f"vendor_raw_cipherq_manifest_only:{source}",
        )

    async def _alert_header_only(self, source: str, result: object) -> None:
        """超龄 header-only 回收必须可观测，避免配额耗尽后静默停轮询。"""

        cleaned = _as_int(getattr(result, "header_cleaned", getattr(result, "total", result)))
        if cleaned < 1 or self.alerts is None:
            return
        await emit_alert_best_effort(
            self.alerts,
            logger=LOGGER,
            log_message="vendor raw header-only alert unavailable",
            log_extra={"source": source},
            alert_type="vendor_raw_header_only",
            level="crit",
            title="raw spill 存在超龄 header-only 残留，已回收以免耗尽拉取配额",
            detail={
                "source": source,
                "cleaned": cleaned,
                "header_only": _attr_int(result, "header_only"),
                "partial_header": _attr_int(result, "partial_header"),
                "corrupt_header": _attr_int(result, "corrupt_header"),
                "incomplete_frames": _attr_int(result, "incomplete_frames"),
            },
            dedup_key=f"vendor_raw_header_only:{source}",
        )

    async def _emit_capture_alert(self, source: str, *, alert_type: str, title: str) -> None:
        await emit_alert_best_effort(
            self.alerts,
            logger=LOGGER,
            log_message="vendor raw capture alert unavailable",
            log_extra={"source": source, "alert_type": alert_type},
            alert_type=alert_type,
            level="crit",
            title=title,
            detail={"source": source},
            dedup_key=f"{alert_type}:{source}",
        )

    async def _alert_skipped(self, raw_id: int, skipped: int, *, source: str) -> None:
        await emit_alert_best_effort(
            self.alerts,
            logger=LOGGER,
            log_message="raw skip alert unavailable",
            log_extra={"raw_id": raw_id},
            alert_type="raw_item_skipped",
            level="crit",
            title="厂商回执存在无法解析的条目，raw 保持可重放",
            detail={"raw_id": raw_id, "skipped_count": skipped, "source": source},
            dedup_key=f"raw_item_skipped:{source}:{raw_id}",
        )
