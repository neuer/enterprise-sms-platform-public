"""单收件人内部桥接。各写操作共用一条连接，只有完整匹配的历史映射可重用。"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.auth.accounts import ApplicationPrincipal
from app.core.runtime_resources import bind_connection_audit_subject
from app.notify.bridge import Bridge
from app.services.crypto import ProtectedPhone
from app.services.idempotency import IdempotencyConflict, IdempotencyScope
from app.services.pipeline.contracts import AcceptCommitUnknown, BatchCommand, StoredBatch

if TYPE_CHECKING:
    from app.services.pipeline_repository import SqlPipelineStore

_MATCH = text("""
    SELECT b.batch_no,
        public.notify_match_sms(:leg,:g,:app,:biz,:fp,:kv,b.id)
        AND h.hold_id=:h AND h.state IN ('committed','committed_unknown')
        AND h.cost_segments=:cost AND b.template_id=:template
        AND b.category=:category AND b.dept=:dept AND b.sign_name=:sign AS matches
    FROM notify_sms_bridge_map m
    JOIN sms_batch b ON b.id=m.sms_batch_id
    JOIN notify_auto_hold h ON (h.leg_id,h.activation_generation)=(m.leg_id,m.activation_generation)
   WHERE m.leg_id=:leg AND m.activation_generation=:g
""")
_VALID = text("""
    SELECT t.id
      FROM notify_leg l JOIN notify_order o USING(order_id)
      JOIN notify_app_template_grant g ON
        (g.app_id,g.template_id,g.template_kind,g.version,g.channel)=
        (o.app_id,l.template_id,l.template_kind,l.template_version,l.channel)
      JOIN sms_template t ON t.id=g.template_id
      JOIN sms_sign s ON s.id=g.sign_id
      JOIN app a ON a.id=o.app_id
     WHERE l.leg_id=:leg AND l.activation_generation=:g
       AND o.app_id=:app AND o.category=:category AND g.category=o.category
       AND a.status=1 AND a.dept=:dept AND a.name=:name
       AND t.id=:template AND t.dept=a.dept AND ('【' || s.name || '】')=:sign
       AND s.vendor_state='approved' AND t.vendor_state='approved'
       AND g.is_active AND g.content_digest=l.template_digest
       AND o.quota_cost_expected=:cost
       AND sha256(t.content_enc || convert_to(coalesce(t.var_specs,'[]'::jsonb)::text,'UTF8'))
           = :stamp
     FOR SHARE OF a,t,s
""")
_MESSAGE = text("""
    INSERT INTO sms_message(batch_id,phone_enc,phone_hmac,phone_mask,key_version)
    VALUES (:bid,:enc,:mac,:mask,:ver) RETURNING id,created_at
""")
_FINISH = text("""
    SELECT public.notify_finish_sms(:leg,:g,:lease,:epoch,:h,:bid,:mid,:mt)
""")


def _arguments(c: BatchCommand, bridge: Bridge) -> dict[str, object]:
    if not (
        type(bridge) is Bridge
        and bridge.template_stamp is not None
        and isinstance(c.principal, ApplicationPrincipal)
        and c.scope_kind == "notify_bridge"
        and c.scope_id == str(c.app_id)
        and c.principal.app_id == c.app_id
        and c.principal.dept == c.dept
        and c.channel == "api"
        and c.category in ("verify", "notice")
        and c.status == "queued"
        and c.biz_id == bridge.biz
        and c.template_id
        and c.sign_name
        and c.batch_no
        and not c.resend_of
        and not c.resend_supplement_id
        and not c.uncertain_source_proof
        and not c.failed_sources
        and not c.scheduled_at
        and not c.deferred_reason
        and not c.remark
        and c.approval_threshold is None
        and not c.idempotency_claim_token
        and c.idempotency_claim_generation is None
        and c.request_hash
        and re.fullmatch("[0-9a-f]{64}", c.request_hash)
        and type(c.request_hash_key_version) is int
        and 1 <= c.request_hash_key_version <= 32767
        and len(c.messages) == 1
        and isinstance(c.messages[0], ProtectedPhone)
        and isinstance(c.usage_reservation_id, UUID)
        and c.inflight_reservation_id
        and c.inflight_reservation_generation
        and c.segments == c.quota_cost
        and c.quota_cost > 0
        and c.removed_duplicate == c.removed_blacklist == c.removed_freq == 0
        and c.display_content_enc
        and c.send_content_enc
    ):
        raise ValueError("invalid internal SMS bridge")
    IdempotencyScope(c.scope_kind, c.scope_id)
    return dict(
        bridge.identity(),
        app=c.app_id,
        name=c.principal.name,
        biz=c.biz_id,
        fp=c.request_hash,
        kv=c.request_hash_key_version,
        cost=c.quota_cost,
        template=c.template_id,
        stamp=bridge.template_stamp,
        category=c.category,
        dept=c.dept,
        sign=c.sign_name,
    )


async def _lookup(db: AsyncConnection, params: dict[str, object]) -> StoredBatch | None:
    row = (await db.execute(_MATCH, params)).one_or_none()
    if row is None:
        return None
    if row.matches is not True:
        raise IdempotencyConflict("bridge result binding changed")
    return StoredBatch(row.batch_no.strip(), True)


async def _write(
    db: AsyncConnection, c: BatchCommand, bridge: Bridge, params: dict[str, object]
) -> None:
    """在双层额度锁和当前事务号下复用旧管线写入，最后一条 SQL 执行到期栅栏。"""
    from app.services.pipeline_repository import (
        _commit_idempotency_record,
        _enqueue_approval_or_ready_outbox,
        _insert_batch_and_bind_reservations,
        _record_send_audit_and_consume_import,
    )

    if c.request_hash is None or c.request_hash_key_version is None:
        raise ValueError("missing fingerprint")
    if await bridge.prepare(db, c.request_hash, c.request_hash_key_version) != c.biz_id:
        raise IdempotencyConflict("cannot bind current hold")
    if await db.scalar(_VALID, params) != c.template_id:
        raise IdempotencyConflict("bridge template or signature unavailable")
    await bind_connection_audit_subject(
        db, subject_kind="api_app", actor_name=c.principal.actor_name, app_id=c.app_id
    )
    bid = await _insert_batch_and_bind_reservations(db, c, c.batch_no)
    phone = c.messages[0]
    row = (
        await db.execute(
            _MESSAGE,
            dict(
                bid=bid,
                enc=phone.phone_enc,
                mac=phone.phone_hmac,
                mask=phone.phone_mask,
                ver=phone.key_version,
            ),
        )
    ).one()
    await _commit_idempotency_record(db, c, bid)
    await _enqueue_approval_or_ready_outbox(db, c, bid, c.batch_no, None)
    await _record_send_audit_and_consume_import(db, c, bid, c.batch_no)
    await db.execute(_FINISH, dict(params, bid=bid, mid=row.id, mt=row.created_at))


async def save_bridge(
    store: SqlPipelineStore, command: BatchCommand, bridge: Bridge
) -> StoredBatch:
    """提交不明时另开连接只查原映射。查不明则保留预留，绝不以重发探测。"""
    params = _arguments(command, bridge)
    completed = False
    try:
        async with store._engine().begin() as db:
            old = await _lookup(db, params)
            if old:
                return old
            await _write(db, command, bridge, params)
            completed = True
        return StoredBatch(command.batch_no, False, outbox_persisted=True)
    except (SQLAlchemyError, OSError, TimeoutError, RuntimeError) as failure:
        if isinstance(failure, IdempotencyConflict):
            raise
        try:
            async with store._engine().connect() as fresh:
                confirmed = await _lookup(fresh, params)
        except (SQLAlchemyError, OSError, TimeoutError):
            raise AcceptCommitUnknown("bridge lookup unavailable") from None
        if confirmed:
            return confirmed
        if completed:
            raise AcceptCommitUnknown("bridge commit unconfirmed") from None
        raise
