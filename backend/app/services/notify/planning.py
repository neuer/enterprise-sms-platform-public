"""仅在受理进程内构造不可变的计划。只有承诺摘要和分腿密文可以离开内存。"""

from __future__ import annotations

import hmac
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.auth.notify import Subject, denied, lock_subject
from app.core.sensitive_text import PHONE_IN_METADATA
from app.notify.envelope import mounted_key
from app.notify.plan import encode, plan_digest, require_mode
from app.services.category import CategoryNotAllowed, notification_weight
from app.services.notify.config import Variable
from app.services.notify.contracts import NotifyPreview, invalid
from app.services.notify.sms_material import SmsInput, check_budget, open_grant, render_sms
from app.services.template import VarSpec, render_template
from app.settings import Settings, get_settings

_BINDING = Path("/run/secrets/notify_plan_binding_key")
_PUBLIC = Path("/run/secrets/channel_endpoint_public_key")
WECOM_BUCKET = "wecom-app-default"
KEY_ID = "channel-v1"


@dataclass(frozen=True, slots=True)
class Prepared:
    now: datetime
    expires: datetime
    digest: str
    grant: str
    weight: int
    ref: str
    bucket: str
    payload: bytes = field(repr=False)
    sms: SmsInput | None = field(default=None, repr=False)

    pending: bool = False

    @property
    def deadline(self) -> datetime:
        return self.sms.otp_deadline if self.sms and self.sms.otp_deadline else self.expires


def endpoint_key() -> X25519PublicKey:
    return X25519PublicKey.from_public_bytes(mounted_key(_PUBLIC))


def commitment(key: bytes, label: str, app_id: int, value: object) -> str:
    """对目标和渲染结果分别做用途与应用隔离。"""
    return hmac.digest(key, encode([1, label, str(app_id), value]), "sha256").hex()


def allowed_channels(actor: Subject, settings: Settings | None = None) -> list[str]:
    """实际开放能力取应用、策略、凭据与部署开关的交集。"""
    config = settings or get_settings()
    if (
        actor.host_required
        or actor.kind != "standard_service"
        or actor.max_recipients < 1
        or not actor.lanes
        or not actor.categories
    ):
        return []
    immediate = actor.free_limit >= 1 or config.notify_flags["approval"]
    result = []
    if "wecom_app" in actor.channels and "notice" in actor.categories and immediate:
        result.append("wecom_app")
    if (
        "sms" in actor.channels
        and actor.auto_sms
        and actor.daily_segments > 0
        and actor.daily_cap != 0
        and config.notify_flags["sms_bridge"]
        and not config.is_production
        and (immediate or "verify" in actor.categories)
    ):
        result.append("sms")
    return result


def _render(source: str, schema: dict[str, object], data: NotifyPreview) -> str:
    raw = schema.get("variables")
    if not isinstance(raw, list) or len(raw) > 16:
        raise denied()
    specs = [Variable.model_validate(v) for v in raw]
    values = data.content_spec.variables
    if set(values) != {v.name for v in specs} or len(specs) != len(values):
        raise invalid()
    params = []
    for v in specs:
        value = values[v.name]
        if (
            v.source == "host_injected"
            or (v.source == "closed_enum" and value not in v.choices)
            or (
                v.source == "validated_id_regex"
                and not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", value)
            )
        ):
            raise denied()
        params.append(value)
    try:
        result = render_template(source, [VarSpec(v.pos, v.max_len) for v in specs], params)
    except ValueError:
        raise invalid() from None
    if (
        PHONE_IN_METADATA.search(result)
        or len(result.encode()) > 2048
        or any(ord(c) < 32 and c not in "\n\t" for c in result)
    ):
        raise invalid()
    return result


async def prepare(
    db: AsyncConnection,
    actor: Subject,
    data: NotifyPreview,
    scope: Literal["send", "preview"],
    settings: Settings | None = None,
) -> Prepared:
    """锁后复核模板摘要、权限版本及付费边界，服务直送只接受授权计划。"""
    actor.require(scope)
    channel = data.strategy.ordered_channels[0]
    paid = channel == "sms"
    pending = data.category == "notice" and actor.free_limit < len(
        {v.recipient_ref for v in data.auth_envelope.service_targets}
    )
    if channel not in allowed_channels(actor, settings) or (
        pending and not (settings or get_settings()).notify_flags["approval"]
    ):
        raise denied()
    auth = data.auth_envelope
    require_mode(actor.kind, actor.initiator_required, auth.mode)
    try:
        weight = notification_weight(data.category, data.lane, actor.categories, actor.lanes)
    except CategoryNotAllowed:
        raise denied() from None
    spec = data.content_spec
    aid = actor.app.app_id
    grant = (
        (
            await db.execute(
                text("""
        SELECT sign_id,content_digest,variable_schema,template_source_enc,source_version FROM
           notify_app_template_grant
        WHERE app_id=:aid AND template_kind=:kind AND template_id=:tid AND version=:ver
        AND channel=:channel AND category=:category AND is_active
    """),
                {
                    "aid": aid,
                    "tid": spec.template_id,
                    "ver": spec.template_version,
                    "kind": spec.template_kind,
                    "channel": channel,
                    "category": data.category,
                },
            )
        )
        .mappings()
        .one_or_none()
    )
    if grant is None:
        raise denied()
    checksum = str(grant["content_digest"])
    await lock_subject(
        db,
        actor,
        scope,
        paid=paid,
        templates=(
            {
                "kind": spec.template_kind,
                "id": spec.template_id,
                "version": spec.template_version,
                "channel": channel,
                "digest": checksum,
            },
        ),
    )
    now: datetime = (await db.execute(text("SELECT clock_timestamp()"))).scalar_one()
    expiry = datetime.fromisoformat(data.expires_at)
    if expiry <= now or expiry > now + timedelta(hours=72):
        raise invalid()
    source = open_grant(
        grant,
        aid,
        data.category,
        channel,
        spec.template_kind,
        spec.template_id,
        spec.template_version,
    )
    target = auth.service_targets[0]
    sms = None
    otp = None
    sign = None
    if paid:
        number = target.channel_coords.sms
        if number is None:
            raise invalid()
        result = await render_sms(
            db, grant, actor.app.dept, spec.template_id, data.category, source, spec.variables
        )
        segments = result.prepared.segments
        if segments > data.strategy.max_sms_segments:
            raise denied()
        if data.otp_expires_at is not None:
            otp = datetime.fromisoformat(data.otp_expires_at)
            if otp <= now + timedelta(seconds=2) or otp > expiry:
                raise invalid()
        if scope == "preview":
            await check_budget(db, actor, segments)
        coord = number
        rendered = result.prepared.send_content
        sign = result.sign
        sms = SmsInput(number, spec.variables, sign, segments, otp)
        bucket = "native"
    else:
        rendered = _render(source, grant["variable_schema"], data)
        address = target.channel_coords.wecom_app
        if not address or PHONE_IN_METADATA.search(address) or target.recipient_ref == address:
            raise invalid()
        coord = address
        bucket = WECOM_BUCKET
    key = mounted_key(_BINDING)
    plan: dict[str, object] = {
        "v": 1,
        "aud": "qingluan-v2",
        "issuer": auth.mode,
        "app_id": str(aid),
        "principal_id": str(actor.principal_id),
        "credential_id": str(actor.credential_id),
        "owner_auth_generation": actor.generation,
        "policy_id": str(actor.policy_id),
        "policy_version": actor.policy_version,
        "intent_id": auth.intent_id,
        "purpose": "verification" if data.category == "verify" else "incident_notice",
        "copilot": False,
        "initiator_id": None,
        "category": data.category,
        "lane": data.lane,
        "mode": data.strategy.mode,
        "ordered_channels": data.strategy.ordered_channels,
        "allow_sms": data.strategy.allow_sms,
        "max_sms_segments": data.strategy.max_sms_segments,
        "expires_at": expiry.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "otp_expires_at": otp.astimezone(UTC).isoformat().replace("+00:00", "Z") if otp else None,
        "incident_ref": data.incident_ref,
        "fallback_if": None,
        "recipients": [
            {
                "ref": target.recipient_ref,
                "bindings": [
                    {
                        "channel": channel,
                        "target_commitment": commitment(key, f"{channel}.target", aid, coord),
                        "alias": None,
                        "alias_version": None,
                        "bucket": bucket,
                    }
                ],
            }
        ],
        "content": [
            {
                "channel": channel,
                "kind": spec.template_kind,
                "id": str(spec.template_id),
                "version": spec.template_version,
                "sign_id": str(grant["sign_id"]) if paid else None,
                "template_digest": checksum,
                "render_commitment": commitment(
                    key,
                    f"{channel}.render",
                    aid,
                    [sign, rendered, spec.variables] if paid else [rendered, spec.variables],
                ),
            }
        ],
    }
    return Prepared(
        now,
        expiry,
        plan_digest(plan),
        checksum,
        weight,
        target.recipient_ref,
        bucket,
        b"" if sms else encode({"version": 1, "target": coord, "rendered": rendered}),
        sms,
        pending,
    )
