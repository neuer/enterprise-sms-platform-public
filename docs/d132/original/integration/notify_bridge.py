"""D132 single-recipient SMS bridge seam into SqlPipelineStore."""
from dataclasses import dataclass
from uuid import UUID
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from app.core.auth.accounts import ApplicationPrincipal
from app.core.runtime_resources import bind_connection_audit_subject
from app.services.idempotency import IdempotencyConflict, IdempotencyScope
from app.services.pipeline.contracts import StoredBatch

@dataclass(frozen=True, slots=True)
class Bridge:
    leg: UUID
    generation: int
    lease: UUID
    epoch: int
    hold: UUID

async def save_bridge(store, command, bridge: Bridge) -> StoredBatch:
    from app.services.pipeline_repository import (
        _commit_idempotency_record,
        _enqueue_approval_or_ready_outbox,
        _insert_batch_and_bind_reservations,
        _record_send_audit_and_consume_import,
    )
    c = command
    if not (
        isinstance(bridge, Bridge) and isinstance(c.principal, ApplicationPrincipal)
        and c.scope_kind == "notify_bridge" and c.scope_id == str(c.app_id)
        and c.principal.app_id == c.app_id and c.principal.dept == c.dept
        and c.category in ("notice", "verify") and c.channel == "api" and c.status == "queued"
        and c.biz_id and len(c.biz_id) == 32 and c.template_id and c.sign_name
        and not c.resend_of and not c.scheduled_at and not c.resend_supplement_id
        and c.request_hash and c.request_hash_key_version and len(c.messages) == 1
        and c.usage_reservation_id and c.inflight_reservation_id and c.inflight_reservation_generation
        and c.segments == c.quota_cost and c.quota_cost > 0
    ):
        raise ValueError("invalid internal SMS bridge")
    IdempotencyScope(c.scope_kind, c.scope_id)
    p = dict(
        leg=bridge.leg, g=bridge.generation, lease=bridge.lease, epoch=bridge.epoch, h=bridge.hold,
        app=c.app_id, biz=c.biz_id, fp=c.request_hash, kv=c.request_hash_key_version,
    )

    async def lookup(connection):
        row = (await connection.execute(text("""
          SELECT b.batch_no,
                 public.notify_match_sms(:leg,:g,:app,:biz,:fp,:kv,b.id)
                 AND h.hold_id=:h AND h.state='committed' AND h.cost_segments=:cost
                 AND b.template_id=:template AND b.category=:category AND b.sign_name=:sign AS matches
          FROM public.notify_sms_bridge_map m
          JOIN public.sms_batch b ON b.id = m.sms_batch_id
          JOIN public.notify_auto_hold h USING (leg_id, activation_generation)
          WHERE m.leg_id = :leg AND m.activation_generation = :g
        """), dict(p, cost=c.quota_cost, template=c.template_id, category=c.category, sign=c.sign_name))).mappings().one_or_none()
        if row is None:
            return None
        if not row["matches"]:
            raise IdempotencyConflict("bridge result binding changed")
        return StoredBatch(row["batch_no"].strip(), True)

    try:
        async with store._engine().begin() as connection:
            hit = await lookup(connection)
            if hit:
                return hit
            key = await connection.scalar(text("SELECT public.notify_prepare_sms(:leg,:g,:lease,:epoch,:h,:fp,:kv)"), p)
            if key != c.biz_id:
                raise IdempotencyConflict("cannot bind current hold")
            await bind_connection_audit_subject(connection, subject_kind="api_app", actor_name=c.principal.actor_name, app_id=c.app_id)
            bid = await _insert_batch_and_bind_reservations(connection, c, c.batch_no)
            phone = c.messages[0]
            msg = (await connection.execute(text("""
              INSERT INTO public.sms_message(batch_id, phone_enc, phone_hmac, phone_mask, key_version)
              VALUES (:bid, :enc, :mac, :mask, :ver) RETURNING id, created_at
            """), dict(bid=bid, enc=phone.phone_enc, mac=phone.phone_hmac, mask=phone.phone_mask, ver=phone.key_version))).one()
            await _commit_idempotency_record(connection, c, bid)
            await _enqueue_approval_or_ready_outbox(connection, c, bid, c.batch_no, None)
            await _record_send_audit_and_consume_import(connection, c, bid, c.batch_no)
            await connection.execute(text("SELECT public.notify_finish_sms(:leg,:g,:lease,:epoch,:h,:bid,:mid,:mt)"), dict(p, bid=bid, mid=msg.id, mt=msg.created_at))
        return StoredBatch(c.batch_no, False, outbox_persisted=True)
    except DBAPIError as exc:
        cause = getattr(exc.orig, "__cause__", None)
        code = getattr(exc.orig, "sqlstate", None)
        if code not in {"P0002", "P6002"} and not (
            code == "23505" and getattr(cause, "constraint_name", None) in {"uk_idem_app_biz", "notify_sms_bridge_map_pkey", "notify_sms_bridge_map_sms_batch_id_key"}
        ):
            raise
        async with store._engine().connect() as connection:
            existing = await lookup(connection)
            if existing:
                return existing
        raise
