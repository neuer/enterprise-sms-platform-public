"""GetReply 数据契约、协议定义与受保护上行回复逐项解析辅助。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from zoneinfo import ZoneInfo

from app.services.crypto import CryptoService, EncryptionContext
from app.services.masking import mask_phone_text
from app.services.raw_lease import RawProcessingLease
from app.services.raw_spill import discard_header_only_stream
from app.vendor.identifiers import (
    degrade_vendor_identifier,
    protect_vendor_custom_id,
    protect_vendor_task_id,
    validate_vendor_custom_id,
    validate_vendor_ext_code,
)
from app.vendor.zhihui import RawPulledPayload

VENDOR_LOCAL_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?")

# 退订语判定与前端 ReplyView 的 OPT_OUT_RE 同规则；在打码后内容上判定，
# 打码只替换数字，不影响 TD/T/退订 识别。
OPT_OUT_CONTENT = re.compile(r"(?:TD|T|退订)", re.IGNORECASE)
SHANGHAI_TIMEZONE = ZoneInfo("Asia/Shanghai")


def _discard_unused_stream(stream: object) -> None:
    """仅释放 announce 前的 header-only 租约；已 announce 的捕获留给恢复。"""

    discard_header_only_stream(stream)


@dataclass(frozen=True, slots=True)
class ProtectedReply:
    vendor_task_id: str
    custom_id: str | None
    match_custom_id: str | None
    phone_enc: bytes
    phone_hmac: str
    phone_mask: str
    key_version: int
    phone_hmacs: tuple[str, ...]
    ext_code: str
    content_enc: bytes
    is_optout: bool
    reply_time: datetime
    dedup_hash: str
    dedup_key_version: int


class ReplyGateway(Protocol):
    async def get_reply_raw(self, body_sink: object | None = None) -> RawPulledPayload: ...


class ReplyRepository(Protocol):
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

    async def store_reply(self, raw_id: int, reply: ProtectedReply) -> None: ...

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


def parse_reply_item(crypto: CryptoService, item: Mapping[str, object]) -> ProtectedReply:
    """将单条 GetReply 明文项立即保护为四列密文与绑定内容密文。"""

    value = _normalized(item)
    required = {"taskId", "phone", "contents", "replyTime"}
    if not required.issubset(value):
        raise ValueError("reply fields are incomplete")
    raw_task_value = value["taskId"]
    if not isinstance(raw_task_value, str):
        raise ValueError("taskId must be a string")
    normalized_task = raw_task_value.strip()
    try:
        raw_task_id, task_id = protect_vendor_task_id(crypto, normalized_task)
    except ValueError:
        # 空/非法 taskId 不再整条丢弃：回复以号码为主体，taskId 仅为
        # 关联线索，原值只进入去重摘要与 HMAC 伪标识。
        raw_task_id = normalized_task
        task_id = degrade_vendor_identifier(
            crypto,
            normalized_task,
            domain="vendor-task-id",
        )
    custom_value = value.get("customId")
    if custom_value is not None and not isinstance(custom_value, str):
        raise ValueError("customId must be a string or null")
    raw_custom_id: str | None = None
    custom_id: str | None = None
    if custom_value is not None and custom_value.strip():
        # 先判空再指纹化：空串通过合同校验但无法指纹化，历史实现会在
        # 此抛错导致整条回复被跳过、raw 钉死在重放循环。
        try:
            raw_custom_id, custom_id = protect_vendor_custom_id(
                crypto,
                custom_value.strip(),
            )
        except ValueError:
            raw_custom_id = None
            custom_id = None
    content = value["contents"]
    if not isinstance(content, str) or not 1 <= len(content) <= 500:
        raise ValueError("contents length must be between 1 and 500")
    # 平台发送链路从不设置 extCode，且业务投影不消费该字段。仅校验厂商
    # 合同后丢弃，避免把 4–6 位 OTP 伪装成扩展号写入明文元数据列。
    raw_ext = value.get("extCode", "")
    ext_arg = raw_ext if isinstance(raw_ext, str) or raw_ext is None else str(raw_ext)
    validate_vendor_ext_code(ext_arg)
    ext_value = ""
    raw_reply_time = str(value["replyTime"])
    try:
        reply_time = datetime.fromisoformat(raw_reply_time.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("replyTime format is invalid") from None
    if reply_time.tzinfo is None:
        if VENDOR_LOCAL_TIME.fullmatch(raw_reply_time) is None:
            raise ValueError("replyTime must include timezone")
        reply_time = reply_time.replace(tzinfo=SHANGHAI_TIMEZONE)
    if reply_time.utcoffset() is None:
        raise ValueError("replyTime timezone must define an offset")
    phone = str(value["phone"])
    protected = crypto.protect_phone(phone, table="reply_event")
    hmac_candidates = crypto.hmac_candidates(phone)
    masked_content = mask_phone_text(content)
    is_optout = OPT_OUT_CONTENT.fullmatch(masked_content.strip()) is not None
    dedup_source = "\x1f".join(
        (
            raw_task_id,
            raw_custom_id or "",
            hmac_candidates[min(hmac_candidates)],
            content,
            reply_time.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        )
    )
    legacy_digest = hashlib.sha256(dedup_source.encode("utf-8")).digest()
    dedup_key_version, dedup_hash = crypto.stable_hmac_fingerprint(
        legacy_digest,
        domain="reply-event",
    )
    content_enc = crypto.encrypt_bound_packed_text(
        masked_content,
        EncryptionContext(
            domain="reply-content",
            table="reply_event",
            column="content_enc",
            object_id=dedup_hash,
        ),
    )
    return ProtectedReply(
        vendor_task_id=task_id,
        custom_id=custom_id,
        match_custom_id=raw_custom_id,
        phone_enc=protected.phone_enc,
        phone_hmac=protected.phone_hmac,
        phone_mask=protected.phone_mask,
        key_version=protected.key_version,
        phone_hmacs=tuple(hmac_candidates.values()),
        ext_code=ext_value,
        content_enc=content_enc,
        is_optout=is_optout,
        reply_time=reply_time,
        dedup_hash=dedup_hash,
        dedup_key_version=dedup_key_version,
    )
