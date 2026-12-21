"""统一受理、预览与只读查单。只有退出事务成功或原单已核实时才可返回受理。"""

from __future__ import annotations

from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.audit import AuditEvent, audit_uuid_ref, audited, insert_audit
from app.core.auth.notify import Subject, lock_subject, notify_pool
from app.core.errors import ApiError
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
from app.services.notify.planning import KEY_ID, Prepared, allowed_channels, endpoint_key, prepare
from app.services.notify.sms_material import check_budget, save_slot, slot_params
from app.settings import Settings, get_settings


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
        categories = actor.categories & ({"notice", "verify"} if "sms" in enabled else {"notice"})
        yes = bool(enabled)
        if actor.free_limit < 1 and not (settings or get_settings()).notify_flags["approval"]:
            categories = categories - {"notice"}
        return NotifyCapabilities(
            policy_version=actor.policy_version,
            allowed_channels=enabled,
            allowed_categories=sorted(categories) if yes else [],
            allowed_lanes=sorted(actor.lanes) if yes else [],
            max_recipients=1 if yes else 0,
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
              ORDER BY template_kind,template_id,channel,version DESC LIMIT :size OFFSET :start
        """),
                {
                    "aid": actor.app.app_id,
                    "size": limit + 1,
                    "start": offset,
                    "channels": enabled,
                    "categories": sorted(
                        actor.categories
                        if actor.free_limit >= 1
                        or (settings or get_settings()).notify_flags["approval"]
                        else actor.categories & {"verify"}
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
                    variable_names=[v["name"] for v in r.variable_schema["variables"]],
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
        earliest = (
            plan.now
            if plan.sms
            else await admit(
                db,
                actor.app.app_id,
                data.lane,
                plan.bucket,
                len(plan.payload) + 12 + 16 + 93,
                plan.expires,
            )
        )
        await insert_audit(
            db,
            AuditEvent(
                actor.identity,
                "notify.preview",
                "notify_app",
                str(actor.app.app_id),
                after={"count": 1},
            ),
        )
        return NotifyEstimate(
            valid=True,
            plan_digest=plan.digest,
            requires_human_approval=plan.pending,
            estimated_sms_segments=plan.sms.segments if plan.sms else 0,
            predicted_earliest_start_at=local_time(earliest),
            valid_until=local_time(plan.deadline),
        )


_CLAIMS = tuple(
    text(s)
    for s in (
        """INSERT INTO notify_idempotency(app_id,biz_id,principal_id,order_id,
           request_fingerprint,expires_at)
       VALUES(:aid,:biz,:pid,:oid,:fp,:retain)""",
        """INSERT INTO notify_intent_guard(app_id,principal_id,intent_id,order_id,
           acceptance_state,deadline_at,expires_at)
       VALUES(:aid,:pid,:intent,:oid,'persisted',:deadline,:retain)""",
        """INSERT INTO notify_intent_biz_map(app_id,biz_id,principal_id,intent_id)
       VALUES(:aid,:biz,:pid,:intent)""",
        """INSERT INTO notify_order_jti(issuer,aud,app_id,jti,order_id,plan_digest,iat,exp)
       VALUES(:issuer,'qingluan-v2',:aid,:jti,:oid,:digest,:iat,:exp)""",
        """INSERT INTO notify_order(order_id,order_no,app_id,principal_id,credential_id,
           owner_auth_generation,
       policy_id,policy_version,category,lane,strategy_mode,overall_status,plan_digest,
           request_fingerprint,
       intent_id,issuer,payload_bytes,recipient_cost,auth_expires_at,expires_at,reconcile_until,
       payload_expires_at,retention_until,created_at,allow_sms,max_sms_segments,quota_cost_expected,otp_expires_at)
       VALUES(:oid,:number,:aid,:pid,:cid,:gen,:policy,:pv,:category,:lane,:mode,:state,
       :digest,:fp,:intent,:issuer,:size,1,:expires,:expires,:reconcile,:payload_end,:retain,
           :now,:allow_sms,:max_sms,:cost,:otp)""",
        "SET CONSTRAINTS fk_idem_order, fk_intent_order, fk_jti_order IMMEDIATE",
    )
)

_WORK = tuple(
    text(s)
    for s in (
        """INSERT INTO notify_leg(leg_id,order_id,leg_ordinal,channel,provider_bucket_id,
           recipient_ref,
        template_id,template_kind,template_version,template_digest,queued_bytes,status,
           hard_expires_at,reconcile_until)
        VALUES(:lid,:oid,1,:channel,:bucket,:ref,:tid,:kind,:tv,:checksum,:size,:initial,
           :hard,:reconcile)""",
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


async def _persist(
    db: AsyncConnection, actor: Subject, data: NotifySend, p: Prepared, fp: str
) -> NotifyReceipt:
    """先按顺序建立四个认领，再强制父单绑定立即生效，最后创建工作。"""
    oid, lid = uuid4(), uuid4()
    number = audit_uuid_ref(oid).replace("-", "")
    aid = actor.app.app_id
    spec = data.content_spec
    channel = data.strategy.ordered_channels[0]
    slot = None
    sealed: dict[str, object] = {}
    if p.sms:
        slot = slot_params(
            p.sms, aid, spec.template_id, spec.template_version, p.grant, p.digest, oid, lid, p.ref
        )
        size = sum(len(x) for x in slot.values() if isinstance(x, bytes))
    else:
        envelope = seal(
            endpoint_key(),
            p.payload,
            target_aad(
                {
                    "aad_version": 1,
                    "app_id": aid,
                    "order_id": oid,
                    "leg_id": lid,
                    "channel": channel,
                    "provider_bucket_id": p.bucket,
                    "recipient_ref": p.ref,
                    "policy_version": actor.policy_version,
                    "owner_auth_generation": actor.generation,
                    "enc_key_version": 1,
                    "key_id": KEY_ID,
                }
            ),
            CHANNEL,
        )
        size = sum(map(len, envelope))
        sealed.update(nonce=envelope.nonce, cipher=envelope.ciphertext, wrapped=envelope.wrapped)
    now = p.now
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
        "intent": data.auth_envelope.intent_id,
        "deadline": min(now + timedelta(minutes=15), p.expires),
        "issuer": data.auth_envelope.mode,
        "jti": uuid4().hex,
        "digest": p.digest,
        "iat": int(now.timestamp()),
        "exp": int(now.timestamp()) + 900,
        "number": number,
        "cid": actor.credential_id,
        "gen": actor.generation,
        "policy": actor.policy_id,
        "pv": actor.policy_version,
        "category": data.category,
        "lane": data.lane,
        "mode": data.strategy.mode,
        "size": size,
        "channel": channel,
        "allow_sms": data.strategy.allow_sms,
        "max_sms": data.strategy.max_sms_segments,
        "cost": p.sms.segments if p.sms else 0,
        "otp": p.sms.otp_deadline if p.sms else None,
        "hard": p.deadline,
        "expires": p.expires,
        "reconcile": now + timedelta(hours=72),
        "payload_end": (p.sms.otp_deadline if p.sms else None) or p.expires + timedelta(days=7),
        "now": now,
        "lid": lid,
        "bucket": p.bucket,
        "ref": p.ref,
        "tid": spec.template_id,
        "kind": spec.template_kind,
        "tv": spec.template_version,
        "checksum": p.grant,
        "kid": KEY_ID,
        **sealed,
        "outbox": uuid4(),
        "weight": p.weight,
    }
    for statement in _CLAIMS:
        await db.execute(statement, params)
    await db.execute(_WORK[0], params)
    if p.sms and slot is not None:
        await require_capacity(db)
        await check_budget(db, actor, p.sms.segments)
        await save_slot(db, slot)
    else:
        await db.execute(_WORK[1], params)
        if p.pending:
            await require_capacity(db)
        else:
            await admit(db, aid, data.lane, p.bucket, size, p.expires, leg_id=lid)
            for statement in _WORK[2:]:
                await db.execute(statement, params)
    if p.pending:
        await create_draft(db, oid)
    await insert_audit(
        db, AuditEvent(actor.identity, "notify.send", "notify_order", number, after={"count": 1})
    )
    if not await db.scalar(text("SELECT clock_timestamp() < CAST(:hard AS timestamptz)"), params):
        raise invalid()
    return NotifyReceipt(
        order_no=number,
        overall_status=state,
        state_version=1,
        result_version=0,
        failure_code=None,
        legs=[NotifyLegSummary(leg_ordinal=1, channel=channel, status=initial)],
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
        JOIN notify_idempotency i ON (i.app_id,i.principal_id,i.order_id)=(o.app_id,
           o.principal_id,o.order_id)
        WHERE o.app_id=:aid AND o.principal_id=:pid AND
              (CAST(:num AS varchar) IS NULL OR o.order_no=:num) AND
              (CAST(:biz AS varchar) IS NULL OR i.biz_id=:biz) AND
              (CAST(:fp AS varchar) IS NULL OR (o.request_fingerprint=:fp AND
           i.request_fingerprint=:fp))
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


async def _recover(actor: Subject, biz_id: str, fp: str | None, *, unknown: bool) -> NotifyReceipt:
    """失败事务已退出。仅复核发送身份与读取，同一次调用不再次持久化。"""
    try:
        async with notify_pool("accept").begin() as db:
            await lock_subject(db, actor, "send")
            receipt = await _read(db, actor, biz_id=biz_id, fp=fp)
    except (SQLAlchemyError, OSError, TimeoutError):
        raise unavailable() from None
    if receipt:
        return receipt
    if unknown:
        raise ApiError(503, "ACCEPTANCE_UNKNOWN", "受理结果未知，请仅按原业务号查询", None)
    raise conflict()


async def _commit(actor: Subject, data: NotifySend, settings: Settings) -> NotifyReceipt:
    """事务结果不明时只查原单。禁止把连接异常当成未受理而重新发送。"""
    fp = None
    committing = False
    try:
        async with notify_pool("accept").begin() as db:
            p = await prepare(db, actor, data, "send", settings)
            fp = digest({"plan_digest": p.digest, "biz_id": data.biz_id})
            receipt = await _persist(db, actor, data, p, fp)
            committing = True
        return receipt
    except IntegrityError as exc:
        if not fp or getattr(exc.orig, "sqlstate", None) != "23505":
            raise unavailable() from None
        return await _recover(actor, data.biz_id, fp, unknown=False)
    except (SQLAlchemyError, OSError, TimeoutError):
        if not fp or not committing:
            raise unavailable() from None
        return await _recover(actor, data.biz_id, fp, unknown=True)


@audited("notify.send")
async def send(
    actor: Subject,
    data: NotifySend,
    *,
    settings: Settings | None = None,
    slots: Slots | None = None,
) -> NotifyReceipt:
    """同步桥接使用独立槽位，父单已提交时始终保留可查询的原始凭证。"""
    selected = settings or get_settings()
    if not data.strategy.allow_sms:
        return await _commit(actor, data, selected)
    from app.core.auth.notify import denied
    from app.services.notify.coordinator import handoff

    if slots is None or not selected.notify_flags["sms_bridge"] or selected.is_production:
        raise denied()
    async with slots.hold("sms_bridge"):
        receipt = await _commit(actor, data, selected)
        if any(leg.channel == "sms" and leg.status == "ready" for leg in receipt.legs):
            await handoff(selected, receipt.order_no)
            try:
                return await _recover(actor, data.biz_id, None, unknown=True)
            except ApiError:
                return receipt
        return receipt
