"""一次性配置包，封装源库的应用策略、签名和模板，不包含业务 API Key。"""

from __future__ import annotations

import hashlib
import hmac
import os
from typing import Annotated, Literal, Self

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.sensitive_text import reject_phone_in_text
from app.services.content_protection import decrypt_template_content, decrypt_template_name
from app.services.crypto import CryptoService
from app.services.sign import format_sign_name
from app.services.template import to_vendor_template
from app.services.vendor_review import persisted_vendor_id

# 仅适用于小型目录。限制序列推进的成本、单包内存占用和事务时长。
MAX_HIGH = 1_000_000
MAX_ROWS = 1000
MAX_BYTES = 8 * 1024 * 1024
HEADER = b"sms:catalog:0084_auth_security_and_ad_freshness:0001_schema_v16:v1\0"
Id = Annotated[int, Field(ge=1, le=MAX_HIGH)]
State = Literal["pending", "approved", "rejected"]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class Policy(_Record):
    name: str = Field(min_length=1, max_length=64)
    dept: str = Field(min_length=1, max_length=128)
    allowed_categories: str
    daily_quota: int = Field(gt=0, le=100_000_000)
    allowed_ips: list[str]
    rate_limit_per_min: int = Field(gt=0, le=60_000)
    default_sign: str | None
    blacklist_check: bool
    freq_override: dict[str, int] | None


class _Entry(_Record):
    id: Id
    name: str = Field(min_length=1, max_length=64, repr=False)
    vendor_reject_reason: str | None = Field(max_length=256, repr=False)
    created_by: str = Field(min_length=1, max_length=64, repr=False)
    created_at: AwareDatetime


class Sign(_Entry):
    vendor_state: State
    vendor_sign_id: str | None


class Template(_Entry):
    vendor_state: State | Literal["draft"]
    vendor_template_id: str | None
    content: str = Field(min_length=1, max_length=500, repr=False)
    var_specs: list[dict[str, int]] | None
    dept: str = Field(max_length=128)  # 全局模板的历史兼容列允许空串。
    updated_at: AwareDatetime


def _check_mapping(state: str, value: str | None, seen: set[int]) -> None:
    if value is None:
        if state not in {"draft", "rejected"}:
            raise ValueError("incomplete vendor mapping")
        return
    mapped = persisted_vendor_id(value, operation="catalog")
    if str(mapped) != value or mapped in seen or state == "draft":
        raise ValueError("ambiguous vendor mapping")
    seen.add(mapped)


class ProtectedRequest(_Record):
    """仅保留未到期业务键与原到期时间，不迁入请求、号码或历史发送结果。"""

    biz_id: str = Field(min_length=1, max_length=32, repr=False)
    expires_at: AwareDatetime


class Catalog(_Record):
    policy: Policy = Field(repr=False)
    signs: list[Sign] = Field(min_length=1, max_length=MAX_ROWS, repr=False)
    templates: list[Template] = Field(min_length=1, max_length=MAX_ROWS, repr=False)
    protected: list[ProtectedRequest] = Field(default_factory=list, max_length=MAX_ROWS, repr=False)
    sign_high: Id
    template_high: Id

    @model_validator(mode="after")
    def check_catalog(self) -> Self:
        """验证稳定编号和真实厂商映射，复用发送端的签名及变量规则。"""
        identifiers = set()
        for request in self.protected:
            reject_phone_in_text(request.biz_id, field_name="biz_id")
            if request.biz_id in identifiers:
                raise ValueError("duplicate protected request")
            identifiers.add(request.biz_id)
        sign_ids = [row.id for row in self.signs]
        template_ids = [row.id for row in self.templates]
        if (
            sign_ids != sorted(set(sign_ids)) or sign_ids[-1] > self.sign_high
            or template_ids != sorted(set(template_ids)) or template_ids[-1] > self.template_high
        ):
            raise ValueError("invalid sequence or object identity")
        seen: set[int] = set()
        approved: set[str] = set()
        names: set[str] = set()
        for sign in self.signs:
            _check_mapping(sign.vendor_state, sign.vendor_sign_id, seen)
            if format_sign_name(sign.name)[1:-1] != sign.name or sign.name in names:
                raise ValueError("invalid sign name")
            names.add(sign.name)
            if sign.vendor_state == "approved":
                approved.add(sign.name)
        default = self.policy.default_sign
        if default is not None and format_sign_name(default)[1:-1] not in approved:
            raise ValueError("unavailable default sign")
        seen.clear()
        for template in self.templates:
            _check_mapping(template.vendor_state, template.vendor_template_id, seen)
            to_vendor_template(template.content, template.var_specs or [])
        return self


async def high_watermarks(db: AsyncConnection) -> tuple[int, int]:
    """读取已分配高位，未调用的初始序列不能算作已使用。"""
    row = (await db.execute(text("""
        SELECT CASE WHEN s.is_called THEN s.last_value ELSE 0 END,
               CASE WHEN t.is_called THEN t.last_value ELSE 0 END
        FROM sms_sign_id_seq s CROSS JOIN sms_template_id_seq t
    """))).one()
    return int(row[0]), int(row[1])


async def read_catalog(db: AsyncConnection, crypto: CryptoService, name: str) -> Catalog:
    """读取白名单字段。此版本只接受无回调、无旧 Key 宽限期的单个启用应用。"""
    policy = (await db.execute(text("""
        SELECT name, dept, allowed_categories, daily_quota, allowed_ips, rate_limit_per_min,
               default_sign, blacklist_check, freq_override
        FROM app WHERE lower(name)=lower(:name) AND status=1
          AND (api_key_prev_expires IS NULL OR api_key_prev_expires<=now())
          AND callback_url IS NULL AND NOT callback_report_enabled AND callback_secret_enc IS NULL
    """), {"name": name})).mappings().one()
    signs = (await db.execute(text("""
        SELECT id,name,vendor_sign_id,vendor_state,vendor_reject_reason,created_by,created_at
        FROM sms_sign ORDER BY id LIMIT :limit
    """), {"limit": MAX_ROWS + 1})).mappings()
    templates = (await db.execute(text("""
        SELECT id,name_enc,content_enc,var_specs,dept,vendor_template_id,vendor_state,
               vendor_reject_reason,created_by,created_at,updated_at
        FROM sms_template ORDER BY id LIMIT :limit
    """), {"limit": MAX_ROWS + 1})).mappings()
    records = []
    for row in templates:
        fields = dict(row)
        fields["name"] = decrypt_template_name(crypto, fields.pop("name_enc"), row["id"])
        fields["content"] = decrypt_template_content(crypto, fields.pop("content_enc"), row["id"])
        records.append(Template.model_validate(fields))
    sign_high, template_high = await high_watermarks(db)
    return Catalog(
        policy=Policy.model_validate(dict(policy)),
        signs=[Sign.model_validate(dict(sign)) for sign in signs], templates=records,
        sign_high=sign_high, template_high=template_high,
    )


def seal(catalog: Catalog, *, source_key: bytes, batch: bytes) -> bytes:
    """每批独立签名私钥、封装密钥与随机批次号。只允许密文离开源进程。"""
    if len(source_key) != 64 or len(batch) != 32:
        raise ValueError("invalid transfer material")
    nonce = os.urandom(12)
    encrypted = AESGCM(source_key[32:]).encrypt(
        nonce, catalog.model_dump_json().encode(), HEADER + batch,
    )
    signed = HEADER + batch + nonce + encrypted
    if len(signed) + 64 > MAX_BYTES:
        raise ValueError("oversized catalog")
    return Ed25519PrivateKey.from_private_bytes(source_key[:32]).sign(signed) + signed


def unseal(blob: bytes, *, target_key: bytes, batch: bytes, expected: bytes) -> Catalog:
    """只信任目标独立持有的公钥、批次和清单摘要，先验签再解密。"""
    if (
        len(target_key) != 64 or len(batch) != 32 or len(blob) > MAX_BYTES
        or not hmac.compare_digest(hashlib.sha256(blob).digest(), expected)
    ):
        raise ValueError("unexpected transfer")
    signature, signed = blob[:64], blob[64:]
    Ed25519PublicKey.from_public_bytes(target_key[:32]).verify(signature, signed)
    prefix = HEADER + batch
    if not signed.startswith(prefix):
        raise ValueError("incorrect transfer context")
    body = signed[len(prefix):]
    return Catalog.model_validate_json(
        AESGCM(target_key[32:]).decrypt(body[:12], body[12:], prefix),
    )
