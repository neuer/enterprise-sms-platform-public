"""GetReply 完整 raw 密文先落库，再解析为无明文手机号的回复对象。"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

from app.services.crypto import CryptoService, EncryptionContext
from app.services.masking import mask_phone_text
from app.services.raw_lease import (
    RawLeaseLost,
    RawProcessingLease,
    bind_raw_lease_heartbeat,
    remember_if_supported,
)
from app.services.report_ingest import (
    RawIngestService,
    RawRepository,
    inbound_task_id,
    normalize_vendor_item,
    parse_vendor_time,
)
from app.vendor.identifiers import protect_vendor_custom_id, validate_vendor_ext_code
from app.vendor.zhihui import RawPulledPayload

if TYPE_CHECKING:
    from app.services.raw_spill_stream import RawSpillStream

# 退订语判定与前端 ReplyView 的 OPT_OUT_RE 同规则；在打码后内容上判定，
# 打码只替换数字，不影响 TD/T/退订 识别。
OPT_OUT_CONTENT = re.compile(r"(?:TD|T|退订)", re.IGNORECASE)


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


class ReplyRepository(RawRepository, Protocol):
    async def store_reply(self, raw_id: int, reply: ProtectedReply) -> None: ...


def parse_reply_item(crypto: CryptoService, item: Mapping[str, object]) -> ProtectedReply:
    """将单条 GetReply 明文项立即保护为四列密文与绑定内容密文。"""

    value = normalize_vendor_item(item)
    required = {"taskId", "phone", "contents", "replyTime"}
    if not required.issubset(value):
        raise ValueError("reply fields are incomplete")
    raw_task_id, task_id = inbound_task_id(crypto, value["taskId"])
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
    reply_time = parse_vendor_time(str(value["replyTime"]), "replyTime")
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
        ext_code="",
        content_enc=content_enc,
        is_optout=is_optout,
        reply_time=reply_time,
        dedup_hash=dedup_hash,
        dedup_key_version=dedup_key_version,
    )


LOGGER = logging.getLogger(__name__)


class ReplyIngestService(RawIngestService[ReplyGateway, ReplyRepository]):
    """严格保持 persist_raw 提交先于任何业务结构解析。"""

    _source = "reply"
    _operation = "GetReply"
    _logger = LOGGER

    def _pull(
        self, gateway: ReplyGateway, stream: RawSpillStream | None
    ) -> Awaitable[RawPulledPayload]:
        return gateway.get_reply_raw(body_sink=stream)

    def _parse(self, item: Mapping[str, object]) -> ProtectedReply:
        return parse_reply_item(self.crypto, item)

    async def process_existing(
        self,
        raw_id: int,
        data: object,
        *,
        lease: RawProcessingLease | None = None,
        system_audit_intent: bool = False,
    ) -> int:
        """解析已独立提交的 reply raw；轮询、spill 恢复与受控重放共用。"""

        remember_if_supported(self.repository, lease)
        leases = getattr(self.repository, "_leases", None)
        cached_lease = leases.get(raw_id) if isinstance(leases, Mapping) else None
        token = lease or (cached_lease if isinstance(cached_lease, RawProcessingLease) else None)
        async with bind_raw_lease_heartbeat(self.repository, token) as beat:
            try:
                items = await self._index_items(raw_id, data, lease)
                skipped = 0
                for index, item in enumerate(items):
                    if beat is not None:
                        beat.raise_if_lost()
                    try:
                        reply = self._parse(item)
                    except (ValueError, KeyError, TypeError) as error:
                        skipped += 1
                        LOGGER.warning(
                            "skipping invalid reply item",
                            extra={
                                "raw_id": raw_id,
                                "item_index": index,
                                "error_type": type(error).__name__,
                            },
                        )
                        continue
                    await self.repository.store_reply(raw_id, reply)
                    if beat is not None:
                        beat.raise_if_lost()
            except RawLeaseLost:
                raise
            except Exception as error:
                await self.repository.mark_error(
                    raw_id,
                    f"{type(error).__name__}: reply parsing failed",
                    exc=error,
                    lease=lease,
                )
                raise
            await self._finish_raw(
                raw_id, skipped, beat=beat, lease=lease, system_audit_intent=system_audit_intent
            )
            return len(items)
