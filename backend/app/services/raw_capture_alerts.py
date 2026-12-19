"""GetReport 和 GetReply 采集告警。只允许来源、计数、异常类型与安全引用。"""

from __future__ import annotations

import logging
from typing import Literal

from app.services.alert import AlertSink, alert_reference, emit_alert_best_effort

RawSource = Literal["report", "reply"]


class RawCaptureAlerts:
    """同类告警按来源去重，流隔离告警另按安全的 stream_id 引用区分。"""

    def __init__(self, source: RawSource, alerts: AlertSink | None, logger: logging.Logger) -> None:
        self.source = source
        self.alerts = alerts
        self.logger = logger

    async def _emit(
        self,
        alert_type: str,
        title: str,
        *,
        log_message: str = "vendor raw capture alert unavailable",
        detail: dict[str, object] | None = None,
        reference: str | None = None,
    ) -> None:
        key = f"{alert_type}:{self.source}"
        extra: dict[str, str] = {"source": self.source}
        if detail is None:
            extra["alert_type"] = alert_type
        await emit_alert_best_effort(
            self.alerts,
            logger=self.logger,
            log_message=log_message,
            log_extra=extra,
            alert_type=alert_type,
            level="crit",
            title=title,
            detail={"source": self.source, **(detail or {})},
            dedup_key=key if reference is None else f"{key}:{reference}",
        )

    async def skipped(self, raw_id: int, skipped: int) -> None:
        kind = "回执" if self.source == "report" else "上行回复"
        await emit_alert_best_effort(
            self.alerts,
            logger=self.logger,
            log_message="raw skip alert unavailable",
            log_extra={"raw_id": raw_id},
            alert_type="raw_item_skipped",
            level="crit",
            title=f"厂商{kind}存在无法解析的条目，raw 保持可重放",
            detail={"raw_id": raw_id, "skipped_count": skipped, "source": self.source},
            dedup_key=f"raw_item_skipped:{self.source}:{raw_id}",
        )

    async def consume_gap(self, error_type: str) -> None:
        await self._emit(
            "vendor_raw_persist_failed",
            "厂商拉走即消费响应未能落库，需人工介入",
            log_message="vendor raw persist alert unavailable",
            detail={"error_type": error_type},
        )

    async def spill_failed(self, error_type: str) -> None:
        await self._emit(
            "vendor_raw_spill_failed",
            "raw spill 写盘失败，崩溃兜底暂不可用",
            log_message="raw spill alert unavailable",
            detail={"error_type": error_type},
        )

    async def spill_quota(self) -> None:
        await self._emit(
            "vendor_raw_spill_quota_exceeded",
            "raw spill 配额已满，已停止继续拉取以防消费缺口",
        )

    async def truncated(self) -> None:
        await self._emit(
            "vendor_raw_truncated",
            "厂商拉走即消费响应被截断，不得当作正常可重放 raw",
        )

    async def protocol_invalid(self) -> None:
        await self._emit(
            "vendor_raw_protocol_invalid",
            "厂商拉走即消费响应协议异常，不得当作正常可重放 raw",
        )

    async def oversized_complete(self) -> None:
        await self._emit(
            "vendor_raw_oversized_complete",
            "厂商拉走即消费响应完整但超过自动解析上限",
        )

    async def unknown_legacy(self) -> None:
        await self._emit(
            "vendor_raw_unknown_legacy",
            "未认证 raw spill 已进入人工盘点，不得默认 complete 或自动重放",
        )

    async def quarantine(self, stream_id: str) -> None:
        if self.alerts is None:
            self.logger.error(
                "vendor raw stream quarantined without alert sink",
                extra={"source": self.source},
            )
            return
        reference, detail = alert_reference("stream_id", stream_id)
        await self._emit(
            "vendor_raw_stream_quarantined",
            "raw spill terminal 不完整，已认证 chunk 已隔离为截断事实",
            log_message="vendor raw quarantine alert unavailable",
            detail=detail,
            reference=reference,
        )

    def _count(self, result: object, name: str) -> int:
        value = getattr(result, name, 0)
        if self.source == "reply":
            return int(value or 0)
        return int(value) if isinstance(value, (int, str)) and value else 0

    async def header_only(self, result: object) -> None:
        """超龄 header-only 回收必须可观测，避免配额耗尽后静默停轮询。"""

        raw = getattr(result, "header_cleaned", getattr(result, "total", result))
        if not isinstance(raw, (int, str)):
            return
        if self.source == "reply":
            cleaned = 0 if isinstance(raw, bool) else int(raw)
        else:
            cleaned = int(raw or 0)
        if cleaned < 1 or self.alerts is None:
            return
        await self._emit(
            "vendor_raw_header_only",
            "raw spill 存在超龄 header-only 残留，已回收以免耗尽拉取配额",
            log_message="vendor raw header-only alert unavailable",
            detail={
                "cleaned": cleaned,
                "header_only": self._count(result, "header_only"),
                "partial_header": self._count(result, "partial_header"),
                "corrupt_header": self._count(result, "corrupt_header"),
                "incomplete_frames": self._count(result, "incomplete_frames"),
            },
        )

    async def recovered(self, result: object) -> None:
        """不可认证或损坏的对象离开活动配额必须有记录，清单缺密文另行告警。"""

        await self._artifact_quarantine(result)
        dropped = self._count(result, "cipherq_manifest_only")
        if dropped > 0 and self.alerts is not None:
            await self._emit(
                "vendor_raw_cipherq_manifest_only",
                "raw spill cipherq 清单缺少密文，已记确定终态",
                log_message="vendor raw cipherq manifest-only alert unavailable",
                detail={"dropped": dropped},
            )

    async def _artifact_quarantine(self, result: object) -> None:
        counts = {
            name: self._count(result, name)
            for name in (
                "isolated",
                "temps_reclaimed",
                "quarantine_expired",
                "quarantine_capacity_dropped",
                "key_unavailable",
                "transient_io",
            )
        }
        auth_failed = self._count(result, "auth_failed")
        if max(counts.values()) < 1:
            return
        if self.alerts is None:
            self.logger.error(
                "vendor raw nonactive quarantine without alert sink",
                extra={"source": self.source},
            )
            return
        await self._emit(
            "vendor_raw_nonactive_quarantine",
            "raw spill 不可恢复对象已隔离到非活动配额，活动拉取容量已释放",
            log_message="vendor raw nonactive quarantine alert unavailable",
            detail={
                **counts,
                "unauthenticated_partial": self._count(result, "unauthenticated_partial"),
                "orphans": self._count(result, "orphans"),
                "auth_failed": auth_failed,
            },
        )
        dropped = counts["quarantine_capacity_dropped"]
        if dropped > 0:
            await self._emit(
                "vendor_raw_quarantine_capacity",
                "raw spill 非活动隔离已达容量，已丢弃最旧无 PII 证据",
                log_message="vendor raw quarantine capacity alert unavailable",
                detail={"dropped": dropped},
            )
