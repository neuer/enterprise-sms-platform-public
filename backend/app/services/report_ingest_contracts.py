"""GetReport 数据契约、协议定义与受保护状态报告逐项解析辅助。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from zoneinfo import ZoneInfo

from app.services.crypto import CryptoService
from app.services.masking import mask_phone_text
from app.services.raw_lease import RawProcessingLease
from app.services.raw_spill import discard_header_only_stream
from app.vendor.identifiers import (
    degrade_vendor_identifier,
    protect_vendor_custom_id,
    protect_vendor_task_id,
    validate_vendor_custom_id,
)
from app.vendor.zhihui import RawPulledPayload

VENDOR_LOCAL_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?")
SHANGHAI_TIMEZONE = ZoneInfo("Asia/Shanghai")


def _discard_unused_stream(stream: object) -> None:
    """仅释放 announce 前的 header-only 租约；已 announce 的捕获留给恢复。"""

    discard_header_only_stream(stream)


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


class ReportRepository(Protocol):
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

    async def apply_report(
        self,
        raw_id: int,
        report: ProtectedReport,
    ) -> ReportApplyResult | None: ...

    async def failure_rate_candidate(self, batch_id: int) -> FailureRateAlert | None: ...

    async def persist_unmatched(self, raw_id: int, report: ProtectedReport) -> None: ...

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


class AlertEmitter(Protocol):
    async def emit(
        self,
        *,
        alert_type: str,
        level: str,
        title: str,
        detail: dict[str, object],
        dedup_key: str,
    ) -> None: ...


def _normalized(item: Mapping[str, object]) -> dict[str, object]:
    return {str(key).strip(): value for key, value in item.items()}


def _collect_vendor_custom_ids(data: Sequence[Mapping[str, object]]) -> list[str]:
    """逐条校验 customId；非法或空值跳过，避免一条坏数据打断整批索引。"""

    collected: set[str] = set()
    for item in data:
        raw = _normalized(item).get("customId")
        if not isinstance(raw, str):
            continue
        try:
            normalized = validate_vendor_custom_id(raw)
        except ValueError:
            continue
        if normalized:
            collected.add(normalized)
    return sorted(collected)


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

    value = _normalized(item)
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
    try:
        report_time = datetime.fromisoformat(raw_report_time.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("reportTime format is invalid") from None
    if report_time.tzinfo is None:
        if VENDOR_LOCAL_TIME.fullmatch(raw_report_time) is None:
            raise ValueError("reportTime must include timezone")
        report_time = report_time.replace(tzinfo=SHANGHAI_TIMEZONE)
    if report_time.utcoffset() is None:
        raise ValueError("reportTime timezone must define an offset")
    phone = str(value["phone"])
    # 报告携带的号码密文只在 unmatched_report 的授权导出边界解密；
    # 匹配报告使用 sms_message 原始四元组，不解密该副本。
    protected = crypto.protect_phone(phone, table="unmatched_report")
    hmac_candidates = crypto.hmac_candidates(phone)
    phone_hmacs = tuple(hmac_candidates.values())
    report_desc = mask_phone_text(str(value["reportDescription"]))[:128]
    raw_task_value = value["taskId"]
    if not isinstance(raw_task_value, str):
        raise ValueError("taskId must be a string")
    normalized_task = raw_task_value.strip()
    try:
        raw_task_id, vendor_task_id = protect_vendor_task_id(
            crypto,
            normalized_task,
        )
    except ValueError:
        # 空/非法 taskId 不再整条丢弃：匹配不依赖 taskId，原值只进入
        # 事件摘要与 HMAC 伪标识，报告事实照常保留。
        raw_task_id = normalized_task
        vendor_task_id = degrade_vendor_identifier(
            crypto,
            normalized_task,
            domain="vendor-task-id",
        )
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
