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
from app.notify.material import template_context
from app.notify.plan import digest, encode, plan_digest, require_mode
from app.services.category import CategoryNotAllowed, notification_weight
from app.services.crypto import KEY_VERSION_BYTES, get_crypto_service
from app.services.notify.config import Variable
from app.services.notify.contracts import NotifyPreview, invalid
from app.services.template import VarSpec, render_template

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


def endpoint_key() -> X25519PublicKey:
    return X25519PublicKey.from_public_bytes(mounted_key(_PUBLIC))


def commitment(key: bytes, label: str, app_id: int, value: object) -> str:
    """对目标和渲染结果分别做用途与应用隔离。"""
    return hmac.digest(key, encode([1, label, str(app_id), value]), "sha256").hex()


def service_allowed(actor: Subject) -> bool:
    return (
        not actor.host_required
        and actor.kind == "standard_service"
        and "wecom_app" in actor.channels
        and "notice" in actor.categories
        and actor.max_recipients >= 1
        and actor.free_limit >= 1
        and bool(actor.lanes)
    )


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
    db: AsyncConnection, actor: Subject, data: NotifyPreview, scope: Literal["send", "preview"]
) -> Prepared:
    """只接受已授权的单收件人企微通知，锁后复核模板摘要与全部授权版本。"""
    actor.require(scope)
    if not service_allowed(actor):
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
        SELECT content_digest,variable_schema,template_source_enc,source_version FROM
           notify_app_template_grant
        WHERE app_id=:aid AND template_kind='group_v2' AND template_id=:tid AND version=:ver
        AND channel='wecom_app' AND category='notice' AND is_active
    """),
                {"aid": aid, "tid": spec.template_id, "ver": spec.template_version},
            )
        )
        .mappings()
        .one_or_none()
    )
    if grant is None or grant["source_version"] != int.from_bytes(
        grant["template_source_enc"][:KEY_VERSION_BYTES], "big"
    ):
        raise denied()
    checksum = str(grant["content_digest"])
    await lock_subject(
        db,
        actor,
        scope,
        templates=(
            {
                "kind": spec.template_kind,
                "id": spec.template_id,
                "version": spec.template_version,
                "channel": "wecom_app",
                "digest": checksum,
            },
        ),
    )
    now: datetime = (await db.execute(text("SELECT clock_timestamp()"))).scalar_one()
    expiry = datetime.fromisoformat(data.expires_at)
    if expiry <= now or expiry > now + timedelta(hours=72):
        raise invalid()
    ctx = template_context(
        aid,
        spec.template_kind,
        spec.template_id,
        spec.template_version,
        "wecom_app",
        data.category,
        checksum,
    )
    source = get_crypto_service().decrypt_bound_packed_text(grant["template_source_enc"], ctx)
    schema = grant["variable_schema"]
    if digest({"source": source, "schema": schema, "sign_id": None}) != checksum:
        raise denied()
    rendered = _render(source, schema, data)
    target = auth.service_targets[0]
    coord = target.channel_coords.wecom_app
    if PHONE_IN_METADATA.search(coord) or target.recipient_ref == coord:
        raise invalid()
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
        "purpose": "incident_notice",
        "copilot": False,
        "initiator_id": None,
        "category": data.category,
        "lane": data.lane,
        "mode": data.strategy.mode,
        "ordered_channels": data.strategy.ordered_channels,
        "allow_sms": False,
        "max_sms_segments": 0,
        "expires_at": expiry.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "otp_expires_at": None,
        "incident_ref": data.incident_ref,
        "fallback_if": None,
        "recipients": [
            {
                "ref": target.recipient_ref,
                "bindings": [
                    {
                        "channel": "wecom_app",
                        "target_commitment": commitment(key, "wecom_app.target", aid, coord),
                        "alias": None,
                        "alias_version": None,
                        "bucket": WECOM_BUCKET,
                    }
                ],
            }
        ],
        "content": [
            {
                "channel": "wecom_app",
                "kind": spec.template_kind,
                "id": str(spec.template_id),
                "version": spec.template_version,
                "sign_id": None,
                "template_digest": checksum,
                "render_commitment": commitment(
                    key, "wecom_app.render", aid, [rendered, spec.variables]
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
        WECOM_BUCKET,
        encode({"version": 1, "target": coord, "rendered": rendered}),
    )
