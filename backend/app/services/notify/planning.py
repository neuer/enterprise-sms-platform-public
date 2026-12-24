"""仅在受理进程内构造不可变的计划。只有承诺摘要和分腿密文可以离开内存。"""

from __future__ import annotations

import hmac
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.channels import mail, targets
from app.channels.bot import bucket as bot_bucket
from app.channels.invocation import PolicyError
from app.core.auth.host import Authority, resolve
from app.core.auth.notify import Subject, denied, lock_subject
from app.core.sensitive_text import PHONE_IN_METADATA
from app.notify.envelope import mounted_key
from app.notify.plan import digest, encode, plan_digest
from app.services.category import CategoryNotAllowed, notification_lanes, notification_weight
from app.services.notify import fallback, inline
from app.services.notify.config import Alias, Variable
from app.services.notify.contracts import (
    NotifyCapabilities,
    NotifyContent,
    NotifyInline,
    NotifyPreview,
    NotifyTarget,
    invalid,
)
from app.services.notify.sms_material import SmsInput, check_budget, open_grant, render_sms
from app.services.template import VarSpec, render_template
from app.settings import Settings, get_settings

_BINDING = Path("/run/secrets/notify_plan_binding_key")
_PUBLIC = Path("/run/secrets/channel_endpoint_public_key")
WECOM_BUCKET = "wecom-app-default"
KEY_ID = "channel-v1"


@dataclass(frozen=True, slots=True, repr=False)
class Leg:
    channel: str
    ref: str
    bucket: str
    spec: NotifyContent | None
    checksum: str | None
    payload: bytes


@dataclass(frozen=True, slots=True, repr=False)
class Prepared:
    now: datetime
    expires: datetime
    digest: str
    weight: int
    legs: tuple[Leg, ...]
    authority: Authority
    pending: bool
    sms: SmsInput | None = None
    incident: str | None = None

    @property
    def deadline(self) -> datetime:
        return self.sms.otp_deadline if self.sms and self.sms.otp_deadline else self.expires

    @property
    def valid_until(self) -> datetime:
        signature = self.authority.signature
        return signature.deadline(self.deadline) if signature else self.deadline


def endpoint_key() -> X25519PublicKey:
    return X25519PublicKey.from_public_bytes(mounted_key(_PUBLIC))


def commitment(key: bytes, label: str, app_id: int, value: object) -> str:
    """对目标和渲染结果分别做用途与应用隔离。"""
    return hmac.digest(key, encode([1, label, str(app_id), value]), "sha256").hex()


def _channels(actor: Subject, config: Settings, notice: bool, verify: bool) -> list[str]:
    if (
        (actor.host_required and (not actor.issuer or not config.notify_flags["approval"]))
        or actor.kind not in ("standard_service", "ai_agent")
        or actor.max_recipients < 1
        or not actor.lanes
        or not actor.categories
    ):
        return []
    result = []
    if "wecom_app" in actor.channels and notice:
        result.append("wecom_app")
    if "webhook" in actor.channels and notice:
        try:
            if any(
                r.app_id == actor.app.app_id and r.channel == "webhook"
                for r in targets.registry(config)
            ):
                result.append("webhook")
        except PolicyError:
            pass
    if "wecom_bot" in actor.channels and notice:
        result.append("wecom_bot")
    if "email" in actor.channels and notice and actor.email_domains:
        result.append("email")
    if (
        "sms" in actor.channels
        and (verify or notice and (actor.auto_sms or actor.issuer))
        and actor.daily_segments > 0
        and actor.daily_cap != 0
        and config.notify_flags["sms_bridge"]
        and not config.is_production
    ):
        result.append("sms")
    return result


def plan_features_enabled(settings: Settings, app_id: int, mode: str, *, uses_inline: bool) -> bool:
    """预览、受理和审批激活共用投递方式开关，已存草稿不能沿用旧开关。"""
    if uses_inline and settings.notify_flags["inline"] is not True:
        return False
    if mode == "parallel":
        return settings.notify_flags["parallel"] is True
    if mode == "fallback":
        return fallback.enabled(settings, app_id)
    return mode == "single"


def delivery_capabilities(actor: Subject, settings: Settings | None = None) -> NotifyCapabilities:
    """REST、工具目录和受理共用可达的通道、类别、车道与人数上限。"""
    config = settings or get_settings()
    approval = config.notify_flags["approval"]
    notice = "notice" in actor.categories and (actor.free_limit > 0 or approval)
    verify = (
        "verify" in actor.categories
        and actor.auto_sms
        and not actor.host_required
        and bool(notification_lanes("verify", actor.lanes))
    )
    channels = _channels(actor, config, notice, verify)
    categories = ["notice"] if notice and channels else []
    if verify and "sms" in channels:
        categories.append("verify")
    maximum = min(actor.max_recipients, 1 if actor.host_required or channels == ["sms"] else 20)
    if not approval and notice:
        maximum = min(maximum, actor.free_limit)
    return NotifyCapabilities(
        policy_version=actor.policy_version,
        allowed_channels=channels,
        allowed_categories=categories,
        allowed_lanes=sorted(
            {lane for c in categories for lane in notification_lanes(c, actor.lanes)}
        ),
        max_recipients=maximum if categories else 0,
        scopes=sorted(actor.scopes),
    )


# 在分页前剔除主体无法绑定的模板。验证码的专用 OTP 槽由直发接口提供。
VISIBLE_VARIABLES = """
    NOT EXISTS (SELECT FROM jsonb_array_elements(variable_schema->'variables') v
       WHERE (:limited AND v->>'source' NOT IN ('host_injected','closed_enum','validated_id_regex'))
          OR (category='notice' AND NOT :signed AND v->>'source'='host_injected'))
"""


def _render(
    source: str, schema: dict[str, object], values: dict[str, str], trusted: frozenset[str]
) -> str:
    raw = schema.get("variables")
    if not isinstance(raw, list) or len(raw) > 16:
        raise denied()
    specs = [Variable.model_validate(v) for v in raw]
    if set(values) != {v.name for v in specs} or len(specs) != len(values):
        raise invalid()
    params = []
    for v in specs:
        value = values[v.name]
        if (
            (v.source == "host_injected") != (v.name in trusted)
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


async def _grant(
    db: AsyncConnection, actor: Subject, spec: NotifyContent, channel: str, data: NotifyPreview
) -> RowMapping:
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
    if (actor.host_required or actor.protocol == "mcp") and any(
        v["source"] not in {"host_injected", "closed_enum", "validated_id_regex"}
        for v in grant["variable_schema"]["variables"]
    ):
        raise denied()
    return grant


@dataclass(frozen=True, slots=True, repr=False)
class Render:
    spec: NotifyContent | None
    checksum: str | None
    body: str
    aliases: list[Alias]
    binding: dict[str, object]
    sms: SmsInput | None


async def _render_part(
    db: AsyncConnection,
    actor: Subject,
    auth: Authority,
    channel: str,
    data: NotifyPreview,
    grant: RowMapping | None,
    key: bytes,
) -> Render:
    aid = actor.app.app_id
    part = data.part(channel)
    if isinstance(part, NotifyInline):
        body = await inline.approved(db, part, actor.link_domains)
        if channel in ("wecom_app", "wecom_bot") and len(body.encode()) > 2048:
            raise invalid()
        if channel == "email":
            body = body.replace("\n", " ")
        return Render(
            None,
            None,
            body,
            [],
            {
                "channel": channel,
                "kind": part.kind,
                "id": None,
                "version": None,
                "sign_id": None,
                "template_digest": None,
                "render_commitment": commitment(
                    key, f"{channel}.render", aid, [body, part.model_dump()]
                ),
            },
            None,
        )
    if grant is None:
        raise denied()
    checksum = str(grant["content_digest"])
    source = open_grant(
        grant,
        aid,
        data.category,
        channel,
        part.template_kind,
        part.template_id,
        part.template_version,
    )
    schema = grant["variable_schema"]
    trusted = {
        v["name"]
        for v in schema["variables"]
        if data.category == "notice" and v["source"] == "host_injected"
    }
    if not trusted <= auth.injected.keys():
        raise denied()
    values = part.variables | {k: auth.injected[k] for k in trusted}
    sms = None
    if channel == "sms":
        number = auth.targets[0].channel_coords.sms
        if not number:
            raise invalid()
        rendered = await render_sms(
            db,
            grant,
            actor.app.dept,
            part.template_id,
            data.category,
            source,
            values,
            trusted=bool(auth.signature),
        )
        body = rendered.prepared.send_content
        segments = rendered.prepared.segments
        if segments > data.strategy.max_sms_segments:
            raise denied()
        otp = datetime.fromisoformat(data.otp_expires_at) if data.otp_expires_at else None
        sms = SmsInput(number, values, rendered.sign, segments, otp)
    else:
        body = _render(source, schema, values, frozenset(trusted))
    if (
        channel == "email"
        and not body.isprintable()
        or channel in ("wecom_app", "wecom_bot")
        and len(body.encode()) > 2048
    ):
        raise invalid()
    aliases = [Alias.model_validate(a) for a in schema.get("aliases", [])]
    binding: dict[str, object] = {
        "channel": channel,
        "kind": part.template_kind,
        "id": str(part.template_id),
        "version": part.template_version,
        "sign_id": str(grant["sign_id"]) if sms else None,
        "template_digest": checksum,
        "render_commitment": commitment(
            key, f"{channel}.render", aid, [sms.sign, body, values] if sms else [body, values]
        ),
    }
    return Render(part, checksum, body, aliases, binding, sms)


def _coordinate(
    config: Settings, actor: Subject, target: NotifyTarget, channel: str, content: Render
) -> tuple[str, str, str | None, int | None]:
    coords = target.channel_coords
    if channel == "sms" and content.sms:
        return content.sms.number, "native", None, None
    if channel == "wecom_app":
        address = coords.wecom_app
        if not address or PHONE_IN_METADATA.search(address) or target.recipient_ref == address:
            raise invalid()
        return address, WECOM_BUCKET, None, None
    if channel == "email":
        return mail.address(coords.email or "", actor.email_domains), mail.BUCKET, None, None
    name = coords.wecom_bot if channel == "wecom_bot" else coords.webhook
    if name is None:
        raise invalid()
    options = [v for v in content.aliases if v.alias_id == name]
    if content.spec:
        if len(options) != 1:
            raise denied()
        if channel == "wecom_bot":
            return (
                options[0].account,
                bot_bucket(options[0].account),
                name,
                options[0].alias_version,
            )
    entry = targets.match(config, actor.app.app_id, channel, alias=name)
    if content.spec and (entry.account, entry.alias_version) != (
        options[0].account,
        options[0].alias_version,
    ):
        raise denied()
    bucket = bot_bucket(entry.account) if channel == "wecom_bot" else "webhook-" + entry.account
    return entry.binding, bucket, name, entry.alias_version


def _bind(
    config: Settings, actor: Subject, auth: Authority, parts: dict[str, Render], key: bytes
) -> tuple[list[dict[str, object]], tuple[Leg, ...]]:
    recipients: list[dict[str, object]] = []
    legs = []
    seen = set()
    for target in auth.targets:
        bindings = []
        for channel, content in parts.items():
            try:
                coord, bucket, alias, version = _coordinate(config, actor, target, channel, content)
            except PolicyError:
                raise denied() from None
            # 同一个底层机器人不能借别名、重复 ref 或大小写变化收到同一告警多次。
            unique = (channel, bucket if channel == "wecom_bot" else coord.casefold())
            if unique in seen:
                raise invalid()
            seen.add(unique)
            bindings.append(
                {
                    "channel": channel,
                    "target_commitment": commitment(
                        key, f"{channel}.target", actor.app.app_id, coord
                    ),
                    "alias": alias,
                    "alias_version": version,
                    "bucket": bucket,
                }
            )
            body = (
                b""
                if content.sms
                else encode({"version": 1, "target": coord, "rendered": content.body})
            )
            legs.append(
                Leg(channel, target.recipient_ref, bucket, content.spec, content.checksum, body)
            )
        recipients.append({"ref": target.recipient_ref, "bindings": bindings})
    return recipients, tuple(legs)


async def prepare(
    db: AsyncConnection,
    actor: Subject,
    data: NotifyPreview,
    scope: Literal["send", "preview"],
    settings: Settings | None = None,
) -> Prepared:
    """所有模板依统一锁序核权，再渲染和密封。授权受众数与实际腿数分别计量。"""
    actor.require(scope)
    config = settings or get_settings()
    auth = resolve(actor, data)
    aid = actor.app.app_id
    channels = data.strategy.ordered_channels
    paid = "sms" in channels
    refs = {t.recipient_ref for t in auth.targets}
    available = delivery_capabilities(actor, config)
    maximum = min(1, available.max_recipients) if paid else available.max_recipients
    if (
        not 1 <= len(refs) <= maximum
        or len(refs) != len(auth.targets)
        or not set(channels) <= set(available.allowed_channels)
        or paid
        and not auth.signature
        and not actor.auto_sms
        or not plan_features_enabled(
            config,
            aid,
            data.strategy.mode,
            uses_inline=any(isinstance(data.part(c), NotifyInline) for c in channels),
        )
    ):
        raise denied()
    pending = data.category == "notice" and (actor.host_required or len(refs) > actor.free_limit)
    if pending and not config.notify_flags["approval"]:
        raise denied()
    try:
        weight = notification_weight(data.category, data.lane, actor.categories, actor.lanes)
    except CategoryNotAllowed:
        raise denied() from None
    templates: list[dict[str, object]] = []
    grants: dict[str, RowMapping] = {}
    trusted: set[str] = set()
    for c in channels:
        part = data.part(c)
        if isinstance(part, NotifyInline):
            if (
                c == "sms"
                or actor.kind != "standard_service"
                or actor.host_required
                or data.category != "notice"
                or actor.inline.get(c) is not True
            ):
                raise denied()
            continue
        row = await _grant(db, actor, part, c, data)
        grants[c] = row
        trusted.update(
            v["name"]
            for v in row["variable_schema"]["variables"]
            if data.category == "notice" and v["source"] == "host_injected"
        )
        templates.append(
            {
                "kind": part.template_kind,
                "id": part.template_id,
                "version": part.template_version,
                "channel": c,
                "digest": str(row["content_digest"]),
            }
        )
    if trusted != auth.injected.keys():
        raise denied()
    await lock_subject(
        db, actor, scope, paid=paid, initiator=auth.initiator, templates=tuple(templates)
    )
    now: datetime = (await db.execute(text("SELECT clock_timestamp()"))).scalar_one()
    if auth.signature:
        auth.signature.validate_time(now)
    expiry = datetime.fromisoformat(data.expires_at)
    if expiry <= now or expiry > now + timedelta(hours=72):
        raise invalid()
    key = auth.key or mounted_key(_BINDING)
    parts: dict[str, Render] = {
        c: await _render_part(db, actor, auth, c, data, grants.get(c), key) for c in channels
    }
    sms = parts["sms"].sms if paid else None
    otp = sms.otp_deadline if sms else None
    if otp and (otp <= now + timedelta(seconds=2) or otp > expiry):
        raise invalid()
    if sms and scope == "preview":
        await check_budget(db, actor, sms.segments)
    recipients, legs = _bind(config, actor, auth, parts, key)
    plan: dict[str, object] = {
        "v": 1,
        "aud": "qingluan-v2",
        "issuer": auth.issuer,
        "app_id": str(aid),
        "principal_id": str(actor.principal_id),
        "credential_id": str(actor.credential_id),
        "owner_auth_generation": actor.generation,
        "policy_id": str(actor.policy_id),
        "policy_version": actor.policy_version,
        "intent_id": auth.intent_id,
        "purpose": "verification" if data.category == "verify" else "incident_notice",
        "copilot": actor.initiator_required,
        "initiator_id": str(auth.initiator) if auth.initiator else None,
        "category": data.category,
        "lane": data.lane,
        "mode": data.strategy.mode,
        "ordered_channels": data.strategy.ordered_channels,
        "allow_sms": data.strategy.allow_sms,
        "max_sms_segments": data.strategy.max_sms_segments,
        "expires_at": expiry.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "otp_expires_at": otp.astimezone(UTC).isoformat().replace("+00:00", "Z") if otp else None,
        "incident_ref": data.incident_ref,
        "fallback_if": "rejected_safe" if data.strategy.mode == "fallback" else None,
        "recipients": recipients,
        "content": [v.binding for v in parts.values()],
    }
    checksum_plan = plan_digest(plan)
    auth.check_digest(checksum_plan)
    group = None
    if (
        data.incident_ref
        and not paid
        and not auth.signature
        and not pending
        and data.category == "notice"
        and len(legs) == 1
    ):
        group = digest({k: v for k, v in plan.items() if k != "intent_id"})
    return Prepared(now, expiry, checksum_plan, weight, legs, auth, pending, sms, group)
