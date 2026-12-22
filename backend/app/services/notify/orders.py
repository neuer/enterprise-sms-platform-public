"""统一受理、预览与只读查单。只有退出事务成功或原单已核实时才可返回受理。"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.audit import AuditEvent, audit_uuid_ref, audited, insert_audit
from app.core.auth.notify import Subject, lock_subject, notify_pool
from app.core.errors import ApiError
from app.notify import incident
from app.notify.admission import Slots
from app.notify.backlog import admit
from app.notify.envelope import CHANNEL, seal, target_aad
from app.notify.plan import digest
from app.notify.pressure import require_capacity
from app.services.category import SHANGHAI
from app.services.notify.contracts import (
    NotifyCapabilities,
    NotifyEstimate,
    NotifyGrant,
    NotifyGrants,
    NotifyLegSummary,
    NotifyPreview,
    NotifyReceipt,
    NotifySend,
    invalid,
)
from app.services.notify.planning import (
    KEY_ID,
    Leg,
    Prepared,
    allowed_channels,
    endpoint_key,
    prepare,
)
from app.services.notify.sms_material import check_budget, save_slot, slot_params
from app.settings import Settings, get_settings

_LOG = logging.getLogger(__name__)

type Observe = Callable[[AsyncConnection, NotifyReceipt], Awaitable[None]]


def unavailable() -> ApiError:
    return ApiError(503, "UNAVAILABLE", "通知服务暂不可用", None)


def conflict() -> ApiError:
    return ApiError(409, "STATE_CONFLICT", "通知请求冲突", None)


def local_time(moment: datetime) -> str:
    return moment.astimezone(SHANGHAI).isoformat()


async def capabilities(actor: Subject, *, settings: Settings | None = None) -> NotifyCapabilities:
    """只列当前主体实际可用的能力。"""
    async with notify_pool("accept").begin() as db:
        await lock_subject(db, actor, "discover")
        enabled = allowed_channels(actor, settings)
        categories = actor.categories & (
            {"notice", "verify"}
            if "sms" in enabled and not actor.host_required and actor.auto_sms
            else {"notice"}
        )
        yes = bool(enabled)
        if actor.free_limit < 1 and not (settings or get_settings()).notify_flags["approval"]:
            categories = categories - {"notice"}
        return NotifyCapabilities(
            policy_version=actor.policy_version,
            allowed_channels=enabled,
            allowed_categories=sorted(categories) if yes else [],
            allowed_lanes=sorted(actor.lanes) if yes else [],
            max_recipients=min(
                actor.max_recipients, 1 if actor.host_required or enabled == ["sms"] else 20
            )
            if yes
            else 0,
            scopes=sorted(actor.scopes),
        )


async def templates(
    actor: Subject, limit: int = 10, offset: int = 0, *, settings: Settings | None = None
) -> NotifyGrants:
    """列表只含授权的模板定位和可填写变量名。"""
    if not 1 <= limit <= 10 or not 0 <= offset <= 10000:
        raise invalid()
    async with notify_pool("accept").begin() as db:
        await lock_subject(db, actor, "templates")
        enabled = allowed_channels(actor, settings)
        if not enabled:
            return NotifyGrants(items=[], truncated=False)
        rows = (
            await db.execute(
                text("""
            SELECT channel,template_kind,category,template_id,version,variable_schema
             FROM notify_app_template_grant
            WHERE app_id=:aid AND is_active AND channel=ANY(CAST(:channels AS text[]))
              AND category=ANY(CAST(:categories AS text[]))
              AND (NOT :limited OR NOT EXISTS (
                 SELECT FROM jsonb_array_elements(variable_schema->'variables') v
                 WHERE v->>'source' NOT IN ('host_injected','closed_enum','validated_id_regex')
              ))
              ORDER BY template_kind,template_id,channel,version DESC LIMIT :size OFFSET :start
        """),
                {
                    "aid": actor.app.app_id,
                    "size": limit + 1,
                    "start": offset,
                    "channels": enabled,
                    "limited": actor.host_required,
                    "categories": sorted(
                        (
                            actor.categories
                            if not actor.host_required and actor.auto_sms
                            else actor.categories & {"notice"}
                        )
                        if actor.free_limit >= 1
                        or (settings or get_settings()).notify_flags["approval"]
                        else actor.categories
                        & ({"verify"} if actor.auto_sms and not actor.host_required else set())
                    ),
                },
            )
        ).all()
        return NotifyGrants(
            items=[
                NotifyGrant(
                    channel=r.channel,
                    template_kind=r.template_kind,
                    category=r.category,
                    template_id=r.template_id,
                    template_version=r.version,
                    variable_names=[
                        v["name"]
                        for v in r.variable_schema["variables"]
                        if v["source"] != "host_injected" or r.category == "verify"
                    ],
                )
                for r in rows[:limit]
            ],
            truncated=len(rows) > limit,
        )


@audited("notify.preview")
async def preview(
    actor: Subject, data: NotifyPreview, *, settings: Settings | None = None
) -> NotifyEstimate:
    """同一套授权和渲染校验，预览只记最小审计。"""
    async with notify_pool("accept").begin() as db:
        plan = await prepare(db, actor, data, "preview", settings)
        if plan.sms:
            await require_capacity(db)
        # AES-GCM nonce、标签和包装过的 DEK 分别占 12、16 和 93 字节。
        earliest = plan.now
        work = [leg for leg in plan.legs if leg.channel != "sms"]
        dimensions = [(leg.bucket, len(leg.payload) + 121) for leg in work]
        checked: set[str] = set()
        for i, leg in enumerate(work):
            if leg.bucket in checked:
                continue
            checked.add(leg.bucket)
            earliest = max(
                earliest,
                await admit(
                    db,
                    actor.app.app_id,
                    data.lane,
                    leg.bucket,
                    dimensions[i][1],
                    plan.valid_until,
                    channel=leg.channel,
                    other=tuple(dimensions[:i] + dimensions[i + 1 :]),
                ),
            )
        await insert_audit(
            db,
            AuditEvent(
                actor.identity,
                "notify.preview",
                "notify_app",
                str(actor.app.app_id),
                after={"count": len(plan.legs)},
            ),
        )
        return NotifyEstimate(
            valid=True,
            plan_digest=plan.digest,
            requires_human_approval=plan.pending,
            estimated_sms_segments=plan.sms.segments if plan.sms else 0,
            predicted_earliest_start_at=local_time(earliest),
            valid_until=local_time(plan.valid_until),
        )


_CLAIMS = tuple(
    text(s)
    for s in (
        """INSERT INTO notify_idempotency(app_id,biz_id,principal_id,order_id,
           request_fingerprint,expires_at,merged_into_fingerprint)
       VALUES(:aid,:biz,:pid,:oid,:fp,:retain,:original_fp)""",
        """INSERT INTO notify_intent_guard(app_id,principal_id,intent_id,order_id,
           acceptance_state,deadline_at,expires_at,next_lookup_at,merged_into_intent_id)
       VALUES(:aid,:pid,:intent,:oid,'persisted',:deadline,:retain,
              clock_timestamp()+interval '5 s',:original_intent)
       ON CONFLICT (app_id,principal_id,intent_id) DO UPDATE
       SET order_id=:oid,acceptance_state='persisted',updated_at=clock_timestamp()
       WHERE notify_intent_guard.acceptance_state='none' AND CAST(:original_intent AS text) IS NULL
         AND notify_intent_guard.deadline_at>clock_timestamp()
         AND NOT EXISTS (SELECT FROM notify_intent_biz_map
               WHERE app_id=:aid AND principal_id=:pid AND intent_id=:intent AND biz_id<>:biz)
       RETURNING order_id""",
        """INSERT INTO notify_intent_biz_map(app_id,biz_id,principal_id,intent_id)
       VALUES(:aid,:biz,:pid,:intent) ON CONFLICT DO NOTHING""",
        """INSERT INTO notify_order_jti(issuer,aud,app_id,jti,order_id,plan_digest,iat,exp)
       VALUES(:issuer,'qingluan-v2',:aid,:jti,:oid,:digest,:iat,:exp)""",
        """INSERT INTO notify_order(order_id,order_no,app_id,principal_id,credential_id,
           owner_auth_generation,
       policy_id,policy_version,category,lane,strategy_mode,overall_status,plan_digest,
           request_fingerprint,
       intent_id,issuer,copilot,initiator_id,payload_bytes,recipient_cost,auth_expires_at,expires_at,reconcile_until,
       payload_expires_at,retention_until,created_at,allow_sms,max_sms_segments,quota_cost_expected,
           otp_expires_at,incident_key)
       VALUES(:oid,:number,:aid,:pid,:cid,:gen,:policy,:pv,:category,:lane,:mode,:state,
       :digest,:fp,:intent,:issuer,:copilot,:who,:size,:recipients,:auth_deadline,:expires,:reconcile,:payload_end,:retain,
           :now,:allow_sms,:max_sms,:cost,:otp,:incident)""",
        "SET CONSTRAINTS fk_idem_order, fk_intent_order, fk_jti_order IMMEDIATE",
    )
)

_WORK = tuple(
    text(s)
    for s in (
        """INSERT INTO notify_leg(leg_id,order_id,leg_ordinal,channel,provider_bucket_id,
           recipient_ref,
        template_id,template_kind,template_version,template_digest,queued_bytes,status,
           hard_expires_at,reconcile_until,fallback_from)
        VALUES(:lid,:oid,:ordinal,:channel,:bucket,:ref,:tid,:kind,:tv,:checksum,:size,:initial,
           :hard,:reconcile,:dependency)""",
        """INSERT INTO notify_leg_target_secret(leg_id,recipient_ref,enc_key_version,key_id,
           target_nonce,
        target_ciphertext,wrapped_target_dek)
        VALUES(:lid,:ref,1,:kid,:nonce,:cipher,:wrapped)""",
        """INSERT INTO notify_target_pacer(provider_bucket_id) VALUES(:bucket) ON CONFLICT DO
           NOTHING""",
        """INSERT INTO notify_outbox(id,kind,resource_id,generation,priority_weight,not_before,
           expires_at,status,next_check_at)
        VALUES(:outbox,'channel_attempt',:lid,1,:weight,:now,:expires,'ready',:now)""",
    )
)


async def create_draft(db: AsyncConnection, oid: UUID) -> None:
    """受理与三维草稿配额同一事务，超过任意一项完整回滚。"""
    try:
        await db.execute(
            text("SELECT notify_draft(:oid,:aid,1,'create')"), {"oid": oid, "aid": uuid4()}
        )
    except DBAPIError as err:
        if getattr(err.orig, "sqlstate", None) == "P6008":
            raise ApiError(429, "DRAFT_LIMIT", "待审容量或本分钟创建数已达上限", None) from None
        raise


@dataclass(slots=True, repr=False)
class Work:
    ordinal: int
    leg: Leg
    lid: UUID
    size: int
    sealed: dict[str, object]
    slot: dict[str, object] | None

    def params(self, order: dict[str, object]) -> dict[str, object]:
        spec = self.leg.spec
        return {
            **order,
            "ordinal": self.ordinal,
            "lid": self.lid,
            "size": self.size,
            "ref": self.leg.ref,
            "channel": self.leg.channel,
            "bucket": self.leg.bucket,
            "tid": spec.template_id if spec else None,
            "kind": spec.template_kind if spec else None,
            "tv": spec.template_version if spec else None,
            "checksum": self.leg.checksum,
            "kid": KEY_ID,
            "outbox": uuid4(),
            **self.sealed,
        }


def _seal(p: Prepared, actor: Subject, oid: UUID, ordinal: int, leg: Leg) -> Work:
    """每腿独立随机密钥和唯一标识。短信只保留原生管道需要的受保护槽位。"""
    aid = actor.app.app_id
    lid = uuid4()
    if leg.channel == "sms":
        if not p.sms or not leg.spec or not leg.checksum:
            raise invalid()
        slot = slot_params(
            p.sms,
            aid,
            leg.spec.template_id,
            leg.spec.template_version,
            leg.checksum,
            p.digest,
            oid,
            lid,
            leg.ref,
        )
        return Work(
            ordinal, leg, lid, sum(len(x) for x in slot.values() if isinstance(x, bytes)), {}, slot
        )
    envelope = seal(
        endpoint_key(),
        leg.payload,
        target_aad(
            {
                "aad_version": 1,
                "app_id": aid,
                "order_id": oid,
                "leg_id": lid,
                "channel": leg.channel,
                "provider_bucket_id": leg.bucket,
                "recipient_ref": leg.ref,
                "policy_version": actor.policy_version,
                "owner_auth_generation": actor.generation,
                "enc_key_version": 1,
                "key_id": KEY_ID,
            }
        ),
        CHANNEL,
    )
    sealed: dict[str, object] = {
        "nonce": envelope.nonce,
        "cipher": envelope.ciphertext,
        "wrapped": envelope.wrapped,
    }
    return Work(ordinal, leg, lid, sum(map(len, envelope)), sealed, None)


async def _persist(
    db: AsyncConnection, actor: Subject, data: NotifySend, p: Prepared, fp: str
) -> NotifyReceipt:
    """先按顺序建立四个认领，再强制父单绑定立即生效，最后按桶顺序激活全部腿。"""
    oid = uuid4()
    number = audit_uuid_ref(oid).replace("-", "")
    aid = actor.app.app_id
    work = [_seal(p, actor, oid, i, leg) for i, leg in enumerate(p.legs, 1)]
    size = sum(w.size for w in work)
    if not 0 < size <= 1048576:
        raise invalid()
    now = p.now
    signed = p.authority.signature
    initial = "blocked_approval" if p.pending else "ready"
    state = "pending_approval" if p.pending else "queued"
    params: dict[str, object] = {
        "state": state,
        "initial": initial,
        "aid": aid,
        "pid": actor.principal_id,
        "biz": data.biz_id,
        "oid": oid,
        "fp": fp,
        "retain": now + timedelta(days=180),
        "intent": p.authority.intent_id,
        "who": p.authority.initiator,
        "copilot": actor.initiator_required,
        "auth_deadline": signed.deadline(p.expires) if signed else p.expires,
        "deadline": min(now + timedelta(minutes=15), p.expires),
        "issuer": p.authority.issuer,
        "jti": signed.jti if signed else uuid4().hex,
        "digest": p.digest,
        "iat": signed.iat if signed else int(now.timestamp()),
        "exp": signed.exp if signed else int(now.timestamp()) + 900,
        "number": number,
        "cid": actor.credential_id,
        "gen": actor.generation,
        "policy": actor.policy_id,
        "pv": actor.policy_version,
        "category": data.category,
        "lane": data.lane,
        "mode": data.strategy.mode,
        "size": size,
        "recipients": len({w.leg.ref for w in work}),
        "allow_sms": data.strategy.allow_sms,
        "max_sms": data.strategy.max_sms_segments,
        "cost": p.sms.segments if p.sms else 0,
        "otp": p.sms.otp_deadline if p.sms else None,
        "hard": p.deadline,
        "expires": p.expires,
        "reconcile": now + timedelta(hours=72),
        "payload_end": (p.sms.otp_deadline if p.sms else None) or p.expires + timedelta(days=7),
        "now": now,
        "weight": p.weight,
    }
    merged = await incident.bind(db, params, p.incident)
    for index, statement in enumerate(_CLAIMS):
        if index == 4 and merged:
            await incident.increment(db, params)
            continue
        result = await db.execute(statement, params)
        if index == 1 and result.scalar_one_or_none() != params["oid"]:
            raise conflict()
        if index == 2 and not await db.scalar(
            text("""
            SELECT EXISTS(SELECT FROM notify_intent_biz_map WHERE app_id=:aid AND biz_id=:biz
               AND principal_id=:pid AND intent_id=:intent)
        """),
            params,
        ):
            raise conflict()
    if merged:
        await require_capacity(db)
        await insert_audit(
            db,
            AuditEvent(
                actor.identity,
                "notify.merge",
                "notify_order",
                str(params["number"]),
                after={"count": 1},
            ),
        )
        receipt = await _read(db, actor, biz_id=data.biz_id, fp=fp)
        if receipt is None:
            raise conflict()
        return receipt
    if p.sms or p.pending:
        await require_capacity(db)
    if p.sms:
        await check_budget(db, actor, p.sms.segments)
    jobs = []
    summaries = []
    for item in work:
        body = item.params(params)
        body["dependency"] = None
        if data.strategy.mode == "fallback" and item.slot is not None:
            if (
                len(work) != 2
                or item.ordinal != 2
                or work[0].leg.channel != "wecom_app"
                or work[0].leg.ref != item.leg.ref
            ):
                raise invalid()
            body.update(dependency=work[0].lid, initial="blocked_dependency")
        await db.execute(_WORK[0], body)
        summaries.append(
            NotifyLegSummary(
                leg_ordinal=item.ordinal, channel=item.leg.channel, status=str(body["initial"])
            )
        )
        if item.slot is not None:
            await save_slot(db, item.slot)
        else:
            await db.execute(_WORK[1], body)
            if not p.pending:
                jobs.append((item, body))
    # 全部分腿已经是本事务内可见的事实。每个桶只排位一次，精确剔除再补回代表腿。
    checked = set()
    for item, _ in sorted(jobs, key=lambda x: (x[0].leg.bucket, x[0].ordinal)):
        bucket = item.leg.bucket
        if bucket not in checked:
            await admit(
                db,
                aid,
                data.lane,
                bucket,
                item.size,
                p.valid_until,
                leg_id=item.lid,
                channel=item.leg.channel,
            )
            checked.add(bucket)
    for _, body in sorted(jobs, key=lambda x: (x[0].leg.bucket, x[0].ordinal)):
        for statement in _WORK[2:]:
            await db.execute(statement, body)
    if p.pending:
        await create_draft(db, oid)
    await insert_audit(
        db,
        AuditEvent(
            actor.identity, "notify.send", "notify_order", number, after={"count": len(work)}
        ),
    )
    if not await db.scalar(
        text(
            "SELECT clock_timestamp() < LEAST(CAST(:hard AS timestamptz),"
            "CAST(:auth_deadline AS timestamptz))"
        ),
        params,
    ):
        raise invalid()
    return NotifyReceipt(
        order_no=number,
        overall_status=state,
        state_version=1,
        result_version=0,
        failure_code=None,
        legs=summaries,
    )


async def _read(
    db: AsyncConnection,
    actor: Subject,
    *,
    order_no: str | None = None,
    biz_id: str | None = None,
    fp: str | None = None,
) -> NotifyReceipt | None:
    """一次快照返回当前主体的父单和腿。不同主体或指纹不会装入应用。"""
    if (order_no is None) == (biz_id is None):
        raise invalid()
    rows = (
        await db.execute(
            text("""
        SELECT o.order_no,o.overall_status,o.state_version,o.result_version,o.failure_code,
               l.leg_ordinal,l.channel,l.status
        FROM notify_order o JOIN notify_leg l ON l.order_id=o.order_id
        WHERE o.app_id=:aid AND o.principal_id=:pid
          AND (CAST(:num AS varchar) IS NULL OR o.order_no=:num)
          AND EXISTS(SELECT FROM notify_idempotency i
            WHERE (i.app_id,i.principal_id,i.order_id,i.bound_fingerprint)=
                  (o.app_id,o.principal_id,o.order_id,o.request_fingerprint)
              AND (CAST(:biz AS varchar) IS NULL OR i.biz_id=:biz)
              AND (CAST(:fp AS varchar) IS NULL OR i.request_fingerprint=:fp))
        ORDER BY l.leg_ordinal
    """),
            {
                "aid": actor.app.app_id,
                "pid": actor.principal_id,
                "num": order_no,
                "biz": biz_id,
                "fp": fp,
            },
        )
    ).all()
    if not rows:
        return None
    first = rows[0]
    return NotifyReceipt(
        order_no=first.order_no,
        overall_status=first.overall_status,
        state_version=first.state_version,
        result_version=first.result_version,
        failure_code=first.failure_code,
        legs=[
            NotifyLegSummary(leg_ordinal=r.leg_ordinal, channel=r.channel, status=r.status)
            for r in rows
        ],
    )


async def query(
    actor: Subject, *, order_no: str | None = None, biz_id: str | None = None
) -> NotifyReceipt:
    """未知与越权单号采用同一响应。"""
    async with notify_pool("accept").begin() as db:
        await lock_subject(db, actor, "query")
        receipt = await _read(db, actor, order_no=order_no, biz_id=biz_id)
        if receipt is None:
            raise ApiError(404, "NOT_FOUND", "未找到通知订单", None)
        return receipt


async def _recover(
    actor: Subject, biz_id: str, fp: str | None, *, unknown: bool, observe: Observe | None = None
) -> NotifyReceipt:
    """失败事务已退出。仅复核发送身份与读取，同一次调用不再次持久化。"""
    try:
        async with notify_pool("accept").begin() as db:
            await lock_subject(db, actor, "send")
            receipt = await _read(db, actor, biz_id=biz_id, fp=fp)
            if observe and receipt:
                await observe(db, receipt)
    except (SQLAlchemyError, OSError, TimeoutError):
        if not unknown:
            raise unavailable() from None
        # 提交确认丢失后，复核连接再次失败也不能判为未受理。
        receipt = None
    if receipt:
        return receipt
    if unknown:
        raise ApiError(503, "ACCEPTANCE_UNKNOWN", "受理结果未知，请仅按原业务号查询", None)
    raise conflict()


async def _signed_replay(
    db: AsyncConnection, actor: Subject, biz_id: str, p: Prepared, fp: str
) -> NotifyReceipt | None:
    """原计划重签只追加凭据。已有 jti 必须与本次的完整时间区间一致。"""
    signed = p.authority.signature
    if signed is None:
        return None
    args: dict[str, object] = {
        "aid": actor.app.app_id,
        "pid": actor.principal_id,
        "biz": biz_id,
        "fp": fp,
        "digest": p.digest,
        "iat": signed.iat,
        "exp": signed.exp,
        "jti": signed.jti,
        "issuer": signed.iss,
    }
    found = (
        await db.execute(
            text("""
        SELECT o.order_id,o.order_no,j.iat,j.exp FROM notify_idempotency i
        JOIN notify_order o ON (o.app_id,o.principal_id,o.order_id)=
            (i.app_id,i.principal_id,i.order_id)
        LEFT JOIN notify_order_jti j ON j.order_id=o.order_id AND j.jti=:jti
        WHERE i.app_id=:aid AND i.biz_id=:biz AND i.principal_id=:pid
        AND o.plan_digest=:digest AND o.issuer=:issuer AND o.request_fingerprint=:fp
        AND i.request_fingerprint=:fp
    """),
            args,
        )
    ).one_or_none()
    if found is None:
        return None
    if found.iat is not None:
        if (found.iat, found.exp) != (signed.iat, signed.exp):
            raise conflict()
    else:
        args["oid"] = found.order_id
        try:
            await db.execute(
                text("SELECT notify_extend(:oid,:issuer,:jti,:iat,:exp,:digest,:fp)"), args
            )
        except DBAPIError as err:
            if getattr(err.orig, "sqlstate", None) in ("42501", "P0002", "23514"):
                raise conflict() from None
            raise
        await insert_audit(
            db,
            AuditEvent(
                actor.identity, "notify.extend", "notify_order", found.order_no, after={"count": 1}
            ),
        )
    receipt = await _read(db, actor, biz_id=biz_id, fp=fp)
    if receipt is None:
        raise conflict()
    return receipt


async def _commit(
    actor: Subject, data: NotifySend, settings: Settings, observe: Observe | None = None
) -> NotifyReceipt:
    """事务结果不明时只查原单。禁止把连接异常当成未受理而重新发送。"""
    fp = None
    p = None
    committing = False
    try:
        async with notify_pool("accept").begin() as db:
            p = await prepare(db, actor, data, "send", settings)
            fp = digest({"plan_digest": p.digest, "biz_id": data.biz_id})
            receipt = await _signed_replay(db, actor, data.biz_id, p, fp)
            if receipt is None:
                receipt = await _persist(db, actor, data, p, fp)
            if observe:
                await observe(db, receipt)
            committing = True
        return receipt
    except IntegrityError as exc:
        if not fp or p is None or getattr(exc.orig, "sqlstate", None) != "23505":
            raise unavailable() from None
        if p.authority.signature:
            try:
                async with notify_pool("accept").begin() as db:
                    checked = await prepare(db, actor, data, "send", settings)
                    receipt = await _signed_replay(db, actor, data.biz_id, checked, fp)
                    if receipt is None:
                        raise conflict()
                    if observe:
                        await observe(db, receipt)
                    return receipt
            except IntegrityError:
                raise conflict() from None
            except (SQLAlchemyError, OSError, TimeoutError):
                raise unavailable() from None
        return await _recover(actor, data.biz_id, fp, unknown=False, observe=observe)
    except (SQLAlchemyError, OSError, TimeoutError):
        if not fp or not committing:
            raise unavailable() from None
        return await _recover(actor, data.biz_id, fp, unknown=True, observe=observe)


@audited("notify.send")
async def send(
    actor: Subject,
    data: NotifySend,
    *,
    settings: Settings | None = None,
    slots: Slots | None = None,
    observe: Observe | None = None,
) -> NotifyReceipt:
    """同步桥接使用独立槽位，父单已提交时始终保留可查询的原始凭证。"""
    selected = settings or get_settings()
    if not data.strategy.allow_sms:
        return await _commit(actor, data, selected, observe)
    from app.core.auth.notify import denied
    from app.services.notify.coordinator import handoff

    if slots is None or not selected.notify_flags["sms_bridge"] or selected.is_production:
        raise denied()
    async with slots.hold("sms_bridge"):
        receipt = await _commit(actor, data, selected, observe)
        if any(leg.channel == "sms" and leg.status == "ready" for leg in receipt.legs):
            await handoff(selected, receipt.order_no)
            try:
                return await _recover(actor, data.biz_id, None, unknown=True, observe=observe)
            except (RuntimeError, ValueError) as err:
                # 仅此处为确认提交后的可选刷新。原事务内已验证回执和动作，不得二次否决。
                _LOG.warning(
                    "notification receipt refresh deferred",
                    extra={"error_type": type(err).__name__},
                )
                return receipt
        return receipt
