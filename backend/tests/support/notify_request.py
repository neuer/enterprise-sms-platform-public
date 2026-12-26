"""通知请求样本，调用方每次得到独立的嵌套数据。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from app.core.audit import audit_uuid_ref


def payload(**kw: Any) -> dict[str, Any]:
    """按需覆盖顶层字段，使用新业务号和意图标识。"""
    return dict(
        {
            "biz_id": "incident-" + audit_uuid_ref(uuid4()),
            "auth_envelope": {
                "mode": "service_direct",
                "intent_id": "intent-" + audit_uuid_ref(uuid4()),
                "service_targets": [
                    {"recipient_ref": "duty-a", "channel_coords": {"wecom_app": "secretcoord"}}
                ],
            },
            "category": "notice",
            "lane": "bulk",
            "strategy": {
                "mode": "single",
                "ordered_channels": ["wecom_app"],
                "allow_sms": False,
                "max_sms_segments": 0,
            },
            "content_spec": {
                "kind": "template",
                "template_kind": "group_v2",
                "template_id": 1,
                "template_version": 1,
                "variables": {"code": "privatevariable"},
            },
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        },
        **kw,
    )


def mixed(sms: dict[str, Any], phone: str) -> dict[str, Any]:
    body = payload()
    body["auth_envelope"]["service_targets"][0]["channel_coords"]["sms"] = phone
    body["strategy"].update(
        mode="fallback", ordered_channels=["wecom_app", "sms"], allow_sms=True, max_sms_segments=4
    )
    body["content_spec"] = dict(kind="mixed", primary=body["content_spec"], sms=sms)
    return body
