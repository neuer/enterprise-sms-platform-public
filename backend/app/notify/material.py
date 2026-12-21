"""通知模板与待发短信分别绑定不可变版本、订单和腿。"""

from __future__ import annotations

import hashlib
from uuid import UUID

from app.services.crypto import EncryptionContext


def template_context(
    app_id: int, kind: str, template_id: int, version: int, channel: str, category: str, digest: str
) -> EncryptionContext:
    """授权主键及内容摘要共同参与认证，另一版本不能沿用旧密文。"""
    identifier = f"{app_id}:{kind}:{template_id}:{version}:{channel}:{category}:{digest}"
    return EncryptionContext(
        "notify-template", "notify_app_template_grant", "template_source_enc", identifier
    )


def sms_context(
    order_id: UUID, leg_id: UUID, slot_id: UUID, recipient_ref: str
) -> EncryptionContext:
    """收件人引用只在 AAD 中以摘要参与绑定，避免非 ASCII 值突破长度上限。"""
    suffix = hashlib.sha256(recipient_ref.encode()).hexdigest()
    return EncryptionContext(
        "notify-sms",
        "notify_sms_slot",
        "render_material_enc",
        f"{order_id}:{leg_id}:{slot_id}:{suffix}",
    )
