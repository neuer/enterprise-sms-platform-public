"""只在通知受理与已持租约的短信桥接内解封最小渲染材料。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.auth.notify import Subject, denied
from app.core.sensitive_text import PHONE_IN_METADATA
from app.notify.material import sms_context, template_context
from app.notify.plan import decode, digest, encode
from app.services.content_protection import decrypt_template_content
from app.services.crypto import KEY_VERSION_BYTES, get_crypto_service
from app.services.notify.config import Variable
from app.services.notify.contracts import invalid
from app.services.pipeline.acceptance import PreparedContent, prepare_content, prepare_otp
from app.services.sign import format_sign_name
from app.services.template import VarSpec, otp_slot, render_template

_BUDGET = text("""
    WITH usage AS (
       SELECT COALESCE(sum(cost_segments),0) AS app_used,
              COALESCE(sum(cost_segments) FILTER(WHERE principal_id=:pid),0) AS principal_used
         FROM notify_auto_hold
        WHERE app_id=:aid
          AND shanghai_date=(statement_timestamp() AT TIME ZONE 'Asia/Shanghai')::date
          AND state IN ('held','committed','committed_unknown')
    )
    SELECT least(p.daily_auto_sms_limit-u.app_used, CAST(:cap AS bigint)-u.principal_used)
    FROM notify_app_budget_active a JOIN notify_app_budget_policy p
      ON a.app_id=p.app_id AND a.active_version=p.version CROSS JOIN usage u
    WHERE a.app_id=:aid
""")
_LIVE = text("""
  SELECT s.name,t.content_enc,t.var_specs,
         sha256(t.content_enc || convert_to(coalesce(t.var_specs,'[]'::jsonb)::text,'UTF8')) stamp
    FROM sms_template t JOIN sms_sign s ON s.id=:sid
    WHERE t.id=:tid AND t.dept=:dept AND s.vendor_state='approved'
       AND t.vendor_state='approved' FOR SHARE OF t,s
""")
_SLOT = text("""
    INSERT INTO notify_sms_slot(slot_id,order_id,leg_id,recipient_ref,render_material_enc,
          material_version,phone_enc,phone_hmac,phone_mask,key_version)
    VALUES (:slot,:oid,:lid,:ref,:material,:mv,:phone,:hmac,:mask,:kv)
""")


async def balance(db: AsyncConnection, actor: Subject) -> int:
    """应用指针锁内核验双方余额，激活和绑定阶段仍须按原序预占与复核。"""
    limit = (
        actor.daily_segments
        if actor.daily_cap is None
        else min(actor.daily_segments, actor.daily_cap)
    )
    return await remaining(db, actor.app.app_id, actor.principal_id, limit)


async def remaining(db: AsyncConnection, app_id: int, principal_id: UUID, limit: int) -> int:
    """在应用预算锁下读取同日两类额度，包含已扣和结果未明的受保护占用。"""
    available = await db.scalar(_BUDGET, {"aid": app_id, "pid": principal_id, "cap": limit})
    return max(0, int(available or 0))


async def check_budget(db: AsyncConnection, actor: Subject, cost: int) -> None:
    """锁后统一校验实际开销。"""
    if not cost or cost > await balance(db, actor):
        raise denied()


def open_grant(
    grant: RowMapping, app_id: int, category: str, channel: str, kind: str, tid: int, version: int
) -> str:
    """模板密文版本、摘要、主键和用途必须同时正确。"""
    sealed = grant["template_source_enc"]
    checksum = str(grant["content_digest"])
    if grant["source_version"] != int.from_bytes(sealed[:KEY_VERSION_BYTES], "big"):
        raise denied()
    source = get_crypto_service().decrypt_bound_packed_text(
        sealed, template_context(app_id, kind, tid, version, channel, category, checksum)
    )
    if (
        digest({"source": source, "schema": grant["variable_schema"], "sign_id": grant["sign_id"]})
        != checksum
    ):
        raise denied()
    return source


@dataclass(frozen=True, slots=True, repr=False)
class Rendered:
    sign: str
    params: tuple[str, ...]
    prepared: PreparedContent
    stamp: bytes


async def render_sms(
    db: AsyncConnection,
    grant: RowMapping,
    dept: str,
    tid: int,
    category: str,
    source: str,
    values: dict[str, str],
    *,
    trusted: bool = False,
) -> Rendered:
    """同时复核不可变的授权副本和当前 v1 已审模板。验证码只认单槽。"""
    import re

    current = (
        await db.execute(_LIVE, {"sid": grant["sign_id"], "tid": tid, "dept": dept})
    ).one_or_none()
    raw = grant["variable_schema"].get("variables")
    if not isinstance(raw, list) or len(raw) > 16 or current is None:
        raise denied()
    specs = [Variable.model_validate(v) for v in raw]
    if (
        decrypt_template_content(get_crypto_service(), current.content_enc, tid) != source
        or (current.var_specs or []) != [{"pos": v.pos, "max_len": v.max_len} for v in specs]
        or set(values) != {v.name for v in specs}
        or len(values) != len(specs)
    ):
        raise denied()
    sign = format_sign_name(current.name)
    if sign[1:-1] != current.name:
        raise denied()
    try:
        if category == "verify":
            if (
                len(specs) != 1
                or specs[0].name != "otp_code"
                or specs[0].source != "host_injected"
                or not 4 <= specs[0].max_len <= 8
                or specs[0].pos != 1
            ):
                raise denied()
            code = otp_slot(values)
            prepared = prepare_otp(source, specs[0].max_len, code, sign)
            return Rendered(sign, (code,), prepared, current.stamp)
        if category != "notice" or "otp_code" in values:
            raise denied()
        params = []
        for spec in specs:
            value = values[spec.name]
            if (
                (spec.source == "host_injected" and not trusted)
                or (spec.source == "closed_enum" and value not in spec.choices)
                or (
                    spec.source == "validated_id_regex"
                    and not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", value)
                )
                or (spec.source == "text" and trusted)
            ):
                raise denied()
            params.append(value)
        raw_text = render_template(source, [VarSpec(v.pos, v.max_len) for v in specs], params)
        if PHONE_IN_METADATA.search(raw_text) or any(
            ord(c) < 32 and c not in "\n\t" for c in raw_text
        ):
            raise invalid()
        prepared = prepare_content(
            category=category,
            channel="api",
            rendered_content=raw_text,
            sign_name=sign,
            verify_otp_mask=True,
        )
        return Rendered(sign, tuple(params), prepared, current.stamp)
    except ValueError:
        raise invalid() from None


@dataclass(frozen=True, slots=True)
class SmsInput:
    number: str = field(repr=False)
    variables: dict[str, str] = field(repr=False)
    sign: str = field(repr=False)
    segments: int
    otp_deadline: datetime | None


def _binding(
    aid: int, tid: int, version: int, grant: str, plan: str, phone_hmac: str
) -> list[object]:
    return [1, aid, tid, version, grant, plan, phone_hmac]


def slot_params(
    sms: SmsInput,
    aid: int,
    tid: int,
    version: int,
    grant: str,
    plan: str,
    oid: UUID,
    lid: UUID,
    ref: str,
) -> dict[str, object]:
    """表列上下文分别保护号码与实参，密文内再绑定手机号索引、应用及计划。"""
    slot = uuid4()
    crypto = get_crypto_service()
    phone = crypto.protect_phone(sms.number, table="notify_sms_slot")
    body = encode(
        [_binding(aid, tid, version, grant, plan, phone.phone_hmac), sms.variables, sms.sign]
    )
    sealed = crypto.encrypt_bound_packed_text(body.decode(), sms_context(oid, lid, slot, ref))
    return {
        "slot": slot,
        "oid": oid,
        "lid": lid,
        "ref": ref,
        "material": sealed,
        "mv": int.from_bytes(sealed[:KEY_VERSION_BYTES], "big"),
        "phone": phone.phone_enc,
        "hmac": phone.phone_hmac,
        "mask": phone.phone_mask,
        "kv": phone.key_version,
    }


async def save_slot(db: AsyncConnection, values: dict[str, object]) -> None:
    await db.execute(_SLOT, values)


async def read_slot(db: AsyncConnection, r: RowMapping) -> tuple[str, Rendered]:
    """仅在权限和期限已核实的桥接内恢复。资料置换、换腿与版本改变全部拒绝。"""
    crypto = get_crypto_service()
    enc = r["render_material_enc"]
    if (
        r["material_version"] != int.from_bytes(enc[:KEY_VERSION_BYTES], "big")
        or r["template_digest"] != r["content_digest"]
    ):
        raise denied()
    ctx = sms_context(r["order_id"], r["leg_id"], r["slot_id"], r["recipient_ref"])
    body = decode(crypto.decrypt_bound_packed_text(enc, ctx).encode())
    if (
        not isinstance(body, list)
        or len(body) != 3
        or body[0]
        != _binding(
            r["app_id"],
            r["template_id"],
            r["template_version"],
            r["template_digest"],
            r["plan_digest"],
            r["phone_hmac"],
        )
        or not isinstance(body[1], dict)
        or not all(isinstance(v, str) for v in body[1].values())
    ):
        raise denied()
    source = open_grant(
        r, r["app_id"], r["category"], "sms", "sms_v1", r["template_id"], r["template_version"]
    )
    rendered = await render_sms(
        db,
        r,
        r["dept"],
        r["template_id"],
        r["category"],
        source,
        body[1],
        trusted=r["issuer"] != "service_direct",
    )
    if rendered.sign != body[2] or rendered.prepared.segments != r["quota_cost_expected"]:
        raise denied()
    phone = crypto.decrypt_phone(
        r["phone_enc"], r["key_version"], r["phone_hmac"], table="notify_sms_slot"
    )
    if crypto.mask_phone(phone) != r["phone_mask"]:
        raise denied()
    return phone, rendered
