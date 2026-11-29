"""发送受理流水线的单事务批次、消息、幂等、Outbox 与审计写入实现。"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.auth.accounts import SecurityPrincipal, UncertainEffectPrincipal
from app.core.runtime_resources import bind_connection_system_audit
from app.services.approval_repository import record_pending_approval_alert
from app.services.category import queue_for_category
from app.services.crypto import CryptoService
from app.services.idempotency_lifecycle import IDEMPOTENCY_LIVE_SQL
from app.services.import_repository import consume_import_reservation
from app.services.outbox import OutboxEventSpec
from app.services.pipeline import AcceptCommitConflict, BatchCommand, StoredBatch
from app.services.usage_ledger import commit_usage_reservation

if TYPE_CHECKING:
    from app.services.pipeline_repository import SqlPipelineStore


async def insert_pipeline_batch(
    store: SqlPipelineStore,
    connection: AsyncConnection,
    command: BatchCommand,
    batch_no: str,
) -> int | StoredBatch:
    uncertain = None
    if command.resend_of and not isinstance(command.principal, UncertainEffectPrincipal):
        source = (
            (
                await connection.execute(
                    text("""
            SELECT id,channel,dept,category,is_test,app_id,status FROM sms_batch
            WHERE batch_no=:batch_no FOR UPDATE
        """),
                    {"batch_no": command.resend_of},
                )
            )
            .mappings()
            .one_or_none()
        )
        if (
            source is None
            or not command.failed_sources
            or source["channel"] != command.channel
            or source["dept"] != command.dept
            or source["category"] != command.category
            or source["is_test"] != command.is_test
            or (command.channel == "api" and source["app_id"] != command.app_id)
        ):
            raise AcceptCommitConflict("原批次重发来源资格已变化")
        if command.resend_supplement_id is not None:
            from app.services.resend_supplement_commit import lock_supplement

            existing = await lock_supplement(connection, command, int(source["id"]))
            if existing is not None:
                return existing
        from app.services.resend_eligibility import reject_open_receipts

        await reject_open_receipts(connection, int(source["id"]), str(source["status"]))
        # 回执使用相同批次锁；锁内新快照验证全部原消息，不能只检查先前读出的 failed。
        rows = (
            (
                await connection.execute(
                    text("""
            SELECT id,created_at,status,trim(phone_hmac) AS phone_hmac,key_version
            FROM sms_message WHERE batch_id=:batch_id AND id=ANY(CAST(:ids AS bigint[]))
        """),
                    {
                        "batch_id": source["id"],
                        "ids": [item.message_id for item in command.failed_sources],
                    },
                )
            )
            .mappings()
            .all()
        )
        actual = {
            (int(row["id"]), row["created_at"], str(row["phone_hmac"]), int(row["key_version"]))
            for row in rows
            if row["status"] == "failed"
        }
        expected = {
            (item.message_id, item.created_at, item.phone_hmac, item.key_version)
            for item in command.failed_sources
        }
        if actual != expected or len(rows) != len(expected):
            raise AcceptCommitConflict("原批次失败消息已变化，请刷新后重试")
    if isinstance(command.principal, UncertainEffectPrincipal):
        from app.services.idempotency import uncertain_resend_biz_id
        from app.services.uncertain_resolution import (
            UncertainResolutionConflict,
            _check_child_context,
            _child_relation,
            lock_uncertain_resend,
        )

        uncertain, context, _app = await lock_uncertain_resend(connection, command.principal)
        if (
            command.app_id != context.usage_subject.app_id
            or command.channel != context.source_channel
            or command.dept != context.source_dept
            or command.category != context.source_category
            or command.scope_kind != "uncertain-resend"
            or command.scope_id != str(uncertain.id)
            or command.biz_id
            != uncertain_resend_biz_id(uncertain.id, uncertain.effect_generation)
            or command.resend_of is not None
        ):
            raise UncertainResolutionConflict("重发命令来源无法证明")
        relation = await _child_relation(connection, uncertain.id)
        if relation is not None:
            if not relation["provenance_verified"]:
                raise UncertainResolutionConflict("重发子批次来源冲突")
            _check_child_context(relation, uncertain, context)
            existing_no = await connection.scalar(
                text("SELECT batch_no FROM sms_batch WHERE id=:id"),
                {"id": relation["child_batch_id"]},
            )
            return StoredBatch(str(existing_no).strip(), True)
        if uncertain.child_batch_id is not None:
            raise UncertainResolutionConflict("重发子批次来源无法证明")
        from app.services.uncertain_source import verify_source_proof

        if store.crypto is None:
            store.crypto = CryptoService.from_settings(store.settings)
        await verify_source_proof(
            connection,
            store.crypto,
            command.uncertain_source_proof,
            resolution_id=uncertain.id,
            generation=uncertain.effect_generation,
            batch_id=uncertain.batch_id,
            chunk_id=uncertain.chunk_id,
            accepted=command.messages,
        )
    if command.biz_id:
        # 旧结果清理与状态写入共用批次锁；DELETE 使用获得锁后的新语句快照。
        await connection.execute(
            text("""
            SELECT b.id FROM sms_batch b JOIN idempotency_record i ON i.batch_id=b.id
            WHERE i.scope_kind=:scope_kind AND i.scope_id=:scope_id AND i.biz_id=:biz_id
            FOR UPDATE OF b
        """),
            {
                "scope_kind": command.scope_kind,
                "scope_id": command.scope_id,
                "biz_id": command.biz_id,
            },
        )

        await connection.execute(
            text(
                """
                DELETE FROM idempotency_record i
                USING sms_batch b
                WHERE i.batch_id=b.id
                  AND i.scope_kind=:scope_kind AND i.scope_id=:scope_id
                  AND i.biz_id=:biz_id
                  AND NOT
                """
                + IDEMPOTENCY_LIVE_SQL
                + """
                """
            ),
            {
                "scope_kind": command.scope_kind,
                "scope_id": command.scope_id,
                "biz_id": command.biz_id,
            },
        )
    result = await connection.execute(
        text(
            """
            INSERT INTO sms_batch (
              batch_no, category, channel, app_id, creator,
              creator_account_id,creator_identity_id,dept, content,
              display_content_enc,send_content_enc, sign_name, template_id, biz_id,
              resend_of,
              consent_confirmed,is_test,segments, quota_cost, status,remark,
              deferred_reason, total, removed_duplicate,
              removed_blacklist, removed_freq, scheduled_at,
              usage_reservation_id
            ) VALUES (
              :batch_no, :category, :channel, :app_id, :creator,
              :creator_account_id,:creator_identity_id,:dept,'[encrypted]',
              :display_content_enc,:send_content_enc, :sign_name, :template_id, :biz_id,
              (SELECT id FROM sms_batch
                WHERE batch_no=CAST(:resend_of AS char(32))),
              :consent_confirmed,:is_test,:segments,:quota_cost,:status,
              :remark,:deferred_reason,
              :total, :removed_duplicate, :removed_blacklist,
              :removed_freq, :scheduled_at, :usage_reservation_id
            ) RETURNING id
            """
        ),
        {
            "batch_no": batch_no,
            "category": command.category,
            "channel": command.channel,
            "app_id": command.app_id,
            "creator": (
                command.principal.actor_name if command.principal is not None else None
            ),
            "creator_account_id": (
                command.principal.account_id
                if isinstance(command.principal, SecurityPrincipal)
                else None
            ),
            "creator_identity_id": (
                command.principal.identity_id
                if isinstance(command.principal, SecurityPrincipal)
                else None
            ),
            "dept": command.dept,
            "display_content_enc": command.display_content_enc,
            "send_content_enc": command.send_content_enc,
            "sign_name": command.sign_name,
            "template_id": command.template_id,
            "biz_id": command.biz_id,
            "resend_of": command.resend_of,
            "segments": command.segments,
            "is_test": command.is_test,
            "consent_confirmed": command.consent_confirmed,
            "remark": command.remark,
            "quota_cost": command.quota_cost,
            "status": command.status,
            "deferred_reason": command.deferred_reason,
            "total": len(command.messages),
            "removed_duplicate": command.removed_duplicate,
            "removed_blacklist": command.removed_blacklist,
            "removed_freq": command.removed_freq,
            "scheduled_at": command.scheduled_at,
            "usage_reservation_id": command.usage_reservation_id,
        },
    )
    batch_id = int(result.scalar_one())
    if command.resend_of is not None:
        from app.services.resend_supplement_commit import commit_resend

        await commit_resend(connection, command, batch_id)
    if command.usage_reservation_id is not None:
        await commit_usage_reservation(
            connection,
            reservation_id=command.usage_reservation_id,
            batch_id=batch_id,
        )
    if command.inflight_reservation_id is not None:
        from app.services.send_inflight import bind_in_flight_reservation

        if command.inflight_reservation_generation is None:
            raise ValueError("in-flight reservation generation missing")
        await bind_in_flight_reservation(
            connection,
            reservation_id=command.inflight_reservation_id,
            generation=command.inflight_reservation_generation,
            batch_id=batch_id,
            app_id=int(command.app_id or 0),
        )
    await connection.execute(
        text(
            """
            INSERT INTO sms_message (
              batch_id, phone_enc, phone_hmac, phone_mask, key_version
            ) VALUES (
              :batch_id, :phone_enc, :phone_hmac, :phone_mask, :key_version
            )
            """
        ),
        [
            {
                "batch_id": batch_id,
                "phone_enc": item.phone_enc,
                "phone_hmac": item.phone_hmac,
                "phone_mask": item.phone_mask,
                "key_version": item.key_version,
            }
            for item in command.messages
        ],
    )
    if command.biz_id:
        if command.idempotency_claim_token and command.idempotency_claim_generation is not None:
            claimed = (
                (
                    await connection.execute(
                        text(
                            """
                        SELECT token, generation
                        FROM idempotency_claim
                        WHERE scope_kind=:scope_kind
                          AND scope_id=:scope_id
                          AND biz_id=:biz_id
                          AND state='active'
                          AND expires_at > now()
                        FOR UPDATE
                        """
                        ),
                        {
                            "scope_kind": command.scope_kind,
                            "scope_id": command.scope_id,
                            "biz_id": command.biz_id,
                        },
                    )
                )
                .mappings()
                .one_or_none()
            )
            if (
                claimed is None
                or str(claimed["token"]).strip() != command.idempotency_claim_token
                or int(claimed["generation"]) != command.idempotency_claim_generation
            ):
                raise RuntimeError("idempotency claim lost")
        await connection.execute(
            text(
                """
                INSERT INTO idempotency_record (
                  app_id, scope_kind, scope_id, biz_id, batch_id,
                  request_hash, request_hash_key_version,
                  fingerprint_format_version, expires_at
                ) VALUES (
                  :app_id, :scope_kind, :scope_id, :biz_id, :batch_id,
                  :request_hash, :request_hash_key_version, 2,
                  COALESCE((CAST(:scheduled_at AS timestamptz) + interval '7 days'),
                           now() + interval '24 hours')
                )
                """
            ),
            {
                "app_id": command.app_id,
                "scope_kind": command.scope_kind,
                "scope_id": command.scope_id,
                "biz_id": command.biz_id,
                "batch_id": batch_id,
                "request_hash": command.request_hash,
                "request_hash_key_version": command.request_hash_key_version,
                "scheduled_at": command.scheduled_at,
            },
        )
        if command.idempotency_claim_token and command.idempotency_claim_generation is not None:
            completed = (
                await connection.execute(
                    text(
                        """
                        UPDATE idempotency_claim SET
                          state='completed',
                          batch_id=:batch_id,
                          completed_at=now(),
                          result_expires_at=(SELECT expires_at FROM idempotency_record
                                            WHERE batch_id=:batch_id),
                          updated_at=now()
                        WHERE scope_kind=:scope_kind
                          AND scope_id=:scope_id
                          AND biz_id=:biz_id
                          AND token=:token
                          AND generation=:generation
                          AND state='active'
                          AND expires_at > now()
                        RETURNING id
                        """
                    ),
                    {
                        "scope_kind": command.scope_kind,
                        "scope_id": command.scope_id,
                        "biz_id": command.biz_id,
                        "token": command.idempotency_claim_token,
                        "generation": command.idempotency_claim_generation,
                        "batch_id": batch_id,
                    },
                )
            ).scalar_one_or_none()
            if completed is None:
                raise RuntimeError("idempotency claim lost")
    if command.status == "pending_approval":
        applicant = command.principal
        if isinstance(applicant, UncertainEffectPrincipal):
            from app.services.uncertain_approval import load_approval_applicant

            if uncertain is None:
                raise ValueError("待审批重发缺少已验证处置单")
            applicant = await load_approval_applicant(connection, uncertain)
        if not isinstance(applicant, SecurityPrincipal):
            raise ValueError("待审批批次缺少稳定申请主体")
        if command.approval_threshold is None:
            raise ValueError("待审批批次缺少触发阈值快照")
        await connection.execute(
            text(
                """
                INSERT INTO approval(
                  batch_id,applicant,applicant_account_id,applicant_identity_id,
                  dept,trigger_threshold,
                  trigger_threshold_source,expires_at,generation
                ) VALUES(
                  :batch_id,:applicant,:applicant_account_id,:applicant_identity_id,
                  :dept,:trigger_threshold,'snapshot',
                  now()+make_interval(hours=>:expire_hours),1)
                """
            ),
            {
                "batch_id": batch_id,
                "applicant": applicant.login_name,
                "applicant_account_id": applicant.account_id,
                "applicant_identity_id": applicant.identity_id,
                "dept": command.dept,
                "trigger_threshold": command.approval_threshold,
                "expire_hours": command.approval_expire_hours,
            },
        )
        await record_pending_approval_alert(
            connection,
            batch_no=batch_no,
            dept=command.dept,
            category=command.category,
            total=len(command.messages),
        )
    if command.status == "queued":
        import app.services.pipeline_repository as _entry

        queue = queue_for_category(command.category)
        await _entry.enqueue_outbox(
            connection,
            OutboxEventSpec(
                event_type="batch.ready",
                aggregate_type="sms_batch",
                aggregate_id=batch_no,
                task_name="app.tasks.send.process_batch",
                queue=queue,
                args=(batch_no,),
                dedup_key=f"batch.ready:{batch_no}",
            ),
        )
    if uncertain is not None:
        from app.services.uncertain_resolution import bind_uncertain_child

        await bind_uncertain_child(connection, uncertain, batch_id, recovered=False)
    if isinstance(command.principal, UncertainEffectPrincipal):
        await bind_connection_system_audit(
            connection,
            actor_name=command.principal.actor_name,
            action="message_send",
        )
    after_val: dict[str, object] = {
        "batch_no": batch_no,
        "phone_count": len(command.messages),
        "consent_confirmed": command.consent_confirmed,
    }
    if isinstance(command.principal, UncertainEffectPrincipal):
        after_val["uncertain_resend"] = True
        after_val["effect_generation"] = command.principal.effect_generation
    await connection.execute(
        text(
            """
            INSERT INTO audit_log (
              actor,actor_subject_kind,actor_account_id,actor_identity_id,
              actor_app_id,role,action,object_type,object_id,after_val
            ) VALUES (
              :actor,:actor_subject_kind,:actor_account_id,:actor_identity_id,
              :actor_app_id,:role,'message_send','batch',:batch_no,
              CAST(:after AS jsonb)
            )
            """
        ),
        {
            "actor": command.principal.actor_name,
            "actor_subject_kind": command.principal.subject_kind,
            "actor_account_id": (
                None
                if isinstance(command.principal, UncertainEffectPrincipal)
                else command.principal.actor_account_id
            ),
            "actor_identity_id": (
                None
                if isinstance(command.principal, UncertainEffectPrincipal)
                else command.principal.actor_identity_id
            ),
            "actor_app_id": (
                None
                if isinstance(command.principal, UncertainEffectPrincipal)
                else command.principal.actor_app_id
            ),
            "role": (
                command.principal.role
                if isinstance(command.principal, SecurityPrincipal)
                else None
            ),
            "batch_no": batch_no,
            "after": json.dumps(after_val),
        },
    )
    if command.import_reservation_id is not None:
        if not isinstance(command.principal, SecurityPrincipal):
            raise ValueError("导入包预留缺少稳定操作主体")
        await consume_import_reservation(
            connection,
            reservation_id=command.import_reservation_id,
            batch_id=batch_id,
            principal=command.principal,
        )
    return batch_id
