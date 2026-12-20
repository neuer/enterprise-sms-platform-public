"""审批单 PostgreSQL 状态迁移与查询。"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import RowMapping, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.auth.accounts import SecurityPrincipal
from app.core.query_bounds import ensure_page_offset
from app.core.sensitive_text import mask_phone_in_text
from app.core.sql_repository import SqlRepositoryBase
from app.services.alert import AlertService, alert_reference
from app.services.alert_repository import TransactionalAlertRepository, alert_transaction
from app.services.approval import ApprovalCase, notify_approval_expired
from app.services.callback_repository import enqueue_batch_finished
from app.services.category import (
    DEFAULT_MARKET_WINDOW,
    coerce_market_dispatch,
    queue_for_category,
)
from app.services.content_protection import decrypt_batch_display_content
from app.services.crypto import CryptoService
from app.services.outbox import OutboxEventSpec
from app.services.outbox_repository import enqueue_outbox
from app.services.usage_ledger import request_usage_release_for_batch
from app.settings import Settings

CASE_SELECT = """
SELECT p.id approval_id,trim(b.batch_no) batch_no,p.applicant,
  p.applicant_account_id,p.applicant_identity_id,b.app_id,b.dept,
  to_char(b.created_at AT TIME ZONE 'Asia/Shanghai','YYYYMMDD') quota_date,
  b.quota_cost,b.category,p.status,b.status batch_status,b.deferred_reason,
  p.generation
FROM approval p JOIN sms_batch b ON b.id=p.batch_id
"""
ITEM_COLUMNS = """
p.id,trim(b.batch_no) batch_no,b.category,p.applicant,p.applicant_account_id,p.dept,
  b.total,b.segments,b.quota_cost estimated_segments,
  b.scheduled_at,p.trigger_threshold,
  p.trigger_threshold_source,b.status batch_status,b.deferred_reason,
  p.status,p.approver,p.reason,p.expires_at,p.decided_at,p.created_at,p.generation
"""
CASE_SOURCE = "FROM approval p JOIN sms_batch b ON b.id=p.batch_id"
LIST_ORDERS = {
    "expires_asc": "ORDER BY p.expires_at ASC,p.id ASC",
    "decided_desc": "ORDER BY p.decided_at DESC NULLS LAST,p.id DESC",
}
DEFAULT_ORDER = "ORDER BY p.created_at DESC,p.id DESC"
LOGGER = logging.getLogger(__name__)
SHANGHAI = ZoneInfo("Asia/Shanghai")


def _audit_time(value: object) -> str | None:
    """审计只记已审计划时间，不记号码或正文。"""

    if value is None:
        return None
    if not isinstance(value, datetime):
        raise ValueError("scheduled_at must be a timestamp")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("scheduled_at must include timezone")
    return value.astimezone(SHANGHAI).isoformat()


def _list_filters(
    *,
    dept: str | None,
    category: str | None,
    q: str | None,
) -> tuple[str, dict[str, object]]:
    """审批列表/计数的共享过滤条件；dept 与 q 由调用方预包裹 ILIKE 通配符。"""

    clauses = ""
    params: dict[str, object] = {}
    if dept is not None:
        clauses += " AND p.dept ILIKE :dept"
        params["dept"] = dept
    if category is not None:
        clauses += " AND b.category=:category"
        params["category"] = category
    if q is not None:
        clauses += " AND p.applicant ILIKE :q"
        params["q"] = q
    return clauses, params


async def record_pending_approval_alert(
    connection: AsyncConnection,
    *,
    batch_no: str,
    dept: str,
    category: str,
    total: int,
    generation: int = 1,
) -> None:
    """以无 PII log-sink 记录待审批通知，空渠道环境绝不外呼。"""

    reference, reference_detail = alert_reference("batch_no", batch_no)
    dedup_key = f"approval_pending:{reference}"
    if generation > 1:
        dedup_key += f":{generation}"
    await connection.execute(
        text(
            """
            INSERT INTO alert_log(
              alert_type,level,title,detail,channels,dedup_key
            ) VALUES(
              'approval_pending','info','存在新的短信审批待办',
              CAST(:detail AS jsonb),:channels,:dedup_key
            )
            """
        ),
        {
            "detail": json.dumps(
                {
                    **reference_detail,
                    "dept": mask_phone_in_text(dept),
                    "category": category,
                    "total": total,
                    "generation": generation,
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            "channels": "log-sink",
            "dedup_key": dedup_key,
        },
    )


def _case(row: RowMapping) -> ApprovalCase:
    deferred = row.get("deferred_reason")
    return ApprovalCase(
        int(row["approval_id"]),
        str(row["batch_no"]),
        str(row["applicant"]),
        int(row["app_id"] or 0),
        str(row["dept"]),
        str(row["quota_date"]),
        int(row["quota_cost"]),
        str(row["category"]),
        str(row["status"]),
        str(row["batch_status"]),
        (int(row["applicant_account_id"]) if row["applicant_account_id"] is not None else None),
        (int(row["applicant_identity_id"]) if row["applicant_identity_id"] is not None else None),
        deferred_reason=str(deferred) if deferred is not None else None,
        generation=int(row["generation"]) if row.get("generation") is not None else 1,
    )


class SqlApprovalRepository(SqlRepositoryBase):
    def __init__(
        self,
        settings: Settings | None = None,
        crypto: CryptoService | None = None,
    ) -> None:
        super().__init__(settings)
        self.crypto = crypto

    async def list_page(
        self,
        *,
        status: str,
        dept: str | None = None,
        category: str | None = None,
        q: str | None = None,
        sort: str | None = None,
        page: int,
        size: int = 20,
    ) -> dict[str, object]:
        """分页查询审批列表；列表不取密文正文，正文仅详情端点按需解密。"""

        ensure_page_offset(page, size)
        filters, params = _list_filters(dept=dept, category=category, q=q)
        params.update({"status": status, "limit": size, "offset": (page - 1) * size})
        source = f"{CASE_SOURCE} WHERE p.status=:status{filters}"
        order = LIST_ORDERS.get(sort or "", DEFAULT_ORDER)
        engine = self._engine()
        async with engine.connect() as connection:
            total = await connection.scalar(text(f"SELECT count(*) {source}"), params)
            result = await connection.execute(
                text(f"SELECT {ITEM_COLUMNS} {source} {order} LIMIT :limit OFFSET :offset"),
                params,
            )
            items = [dict(row) for row in result.mappings()]
            return {"total": int(total or 0), "items": items}

    async def counts(
        self,
        *,
        dept: str | None = None,
        category: str | None = None,
        q: str | None = None,
    ) -> dict[str, int]:
        """按状态聚合计数（与列表同过滤、不含 status 条件），含 2 小时临期待办。"""

        filters, params = _list_filters(dept=dept, category=category, q=q)
        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    f"""
                        SELECT p.status,count(*) n,
                          count(*) FILTER (
                            WHERE p.expires_at<=now()+interval '2 hours'
                          ) urgent
                        {CASE_SOURCE} WHERE 1=1{filters} GROUP BY p.status
                        """
                ),
                params,
            )
            by_status = {
                str(row["status"]): (int(row["n"]), int(row["urgent"]))
                for row in result.mappings()
            }
            pending, pending_urgent = by_status.get("pending", (0, 0))
            return {
                "pending": pending,
                "approved": by_status.get("approved", (0, 0))[0],
                "rejected": by_status.get("rejected", (0, 0))[0],
                "expired": by_status.get("expired", (0, 0))[0],
                "pending_urgent": pending_urgent,
            }

    async def get_detail(self, approval_id: int) -> dict[str, object] | None:
        """单条审批详情；审批域唯一的正文解密点，由详情端点配合敏感读审计调用。"""

        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    f"SELECT {ITEM_COLUMNS},b.display_content_enc {CASE_SOURCE} WHERE p.id=:id"
                ),
                {"id": approval_id},
            )
            row = result.mappings().one_or_none()
            if row is None:
                return None
            item = dict(row)
            item["content"] = decrypt_batch_display_content(
                self.crypto,
                item.pop("display_content_enc"),
                str(item["batch_no"]),
            )
            return item

    async def get(self, approval_id: int) -> ApprovalCase | None:
        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(f"{CASE_SELECT} WHERE p.id=:id"), {"id": approval_id}
            )
            row = result.mappings().one_or_none()
            return _case(row) if row is not None else None

    async def transition(
        self,
        approval_id: int,
        *,
        action: str,
        principal: SecurityPrincipal,
        reason: str | None,
        expected_generation: int,
    ) -> ApprovalCase | None:
        approval_status = "approved" if action == "approve" else "rejected"
        engine = self._engine()
        async with engine.begin() as connection:
            # 先锁批次再锁审批，与改期、过期同一顺序，避免交叉死锁。
            locked = await connection.execute(
                text(
                    """
                        SELECT b.id AS batch_id, b.status AS batch_status, b.scheduled_at
                        FROM approval p
                        JOIN sms_batch b ON b.id=p.batch_id
                        WHERE p.id=:id
                        FOR UPDATE OF b
                        """
                ),
                {"id": approval_id},
            )
            locked_row = locked.mappings().one_or_none()
            if locked_row is None:
                return None
            await connection.execute(
                text("SELECT id FROM approval WHERE id=:id FOR UPDATE"),
                {"id": approval_id},
            )
            result = await connection.execute(
                text(
                    """
                        UPDATE approval SET
                          status=:approval_status,
                          approver=:approver,
                          approver_account_id=:approver_account_id,
                          approver_identity_id=:approver_identity_id,
                          reason=:reason,decided_at=now()
                        WHERE id=:id AND status='pending'
                          AND generation=:expected_generation
                          AND expires_at>clock_timestamp()
                          AND applicant_account_id IS NOT NULL
                          AND applicant_account_id<>:approver_account_id
                          AND :batch_status='pending_approval'
                        RETURNING batch_id
                        """
                ),
                {
                    "id": approval_id,
                    "approval_status": approval_status,
                    "approver": principal.login_name,
                    "approver_account_id": principal.account_id,
                    "approver_identity_id": principal.identity_id,
                    "reason": reason,
                    "expected_generation": expected_generation,
                    "batch_status": locked_row["batch_status"],
                },
            )
            batch_id = result.scalar_one_or_none()
            if batch_id is None:
                return None
            await connection.execute(
                text(
                    """
                        UPDATE sms_batch SET status=CASE WHEN :action='approve'
                          THEN CASE WHEN scheduled_at IS NULL THEN 'queued' ELSE 'scheduled' END
                          ELSE 'rejected' END,updated_at=now() WHERE id=:batch_id
                        """
                ),
                {"action": action, "batch_id": batch_id},
            )
            if action == "reject":
                await enqueue_batch_finished(connection, int(batch_id))
            await connection.execute(
                text(
                    """
                        INSERT INTO audit_log(
                          actor,actor_subject_kind,actor_account_id,actor_identity_id,
                          role,action,object_type,object_id,after_val
                        )
                        VALUES(
                          :actor,'human',:actor_account_id,:actor_identity_id,
                          :role,'approval_decision','approval',
                          CAST(CAST(:id AS bigint) AS text),
                          jsonb_build_object(
                            'actor_account_id',CAST(:actor_account_id AS bigint),
                            'actor_identity_id',CAST(:actor_identity_id AS bigint),
                            'decision',CAST(:decision AS text),
                            'generation',CAST(:generation AS integer),
                            'scheduled_at',CAST(:scheduled_at AS text)
                          ))
                        """
                ),
                {
                    "actor": principal.login_name,
                    "actor_account_id": principal.account_id,
                    "actor_identity_id": principal.identity_id,
                    "role": principal.role,
                    "id": approval_id,
                    "decision": action,
                    "generation": expected_generation,
                    "scheduled_at": _audit_time(locked_row["scheduled_at"]),
                },
            )
            current = await connection.execute(
                text(f"{CASE_SELECT} WHERE p.id=:id"), {"id": approval_id}
            )
            row = current.mappings().one()
            case = _case(row)
            if action == "approve" and case.batch_status == "queued":
                enqueue_ready = True
                if case.category == "market":
                    window_result = await connection.execute(
                        text("SELECT value FROM sys_config WHERE key='market_send_window'")
                    )
                    window = str(window_result.scalar() or DEFAULT_MARKET_WINDOW).strip()
                    status, deferred, scheduled_at = coerce_market_dispatch(
                        datetime.now(UTC),
                        window,
                        None,
                    )
                    if status == "scheduled":
                        await connection.execute(
                            text(
                                """
                                    UPDATE sms_batch
                                    SET status='scheduled',
                                        scheduled_at=:scheduled_at,
                                        deferred_reason=:deferred_reason,
                                        updated_at=now()
                                    WHERE id=:batch_id AND status='queued'
                                    """
                            ),
                            {
                                "batch_id": batch_id,
                                "scheduled_at": scheduled_at,
                                "deferred_reason": deferred,
                            },
                        )
                        enqueue_ready = False
                        case = replace(
                            case,
                            batch_status="scheduled",
                            deferred_reason=deferred,
                        )
                if enqueue_ready:
                    await enqueue_outbox(
                        connection,
                        OutboxEventSpec(
                            event_type="batch.ready",
                            aggregate_type="sms_batch",
                            aggregate_id=case.batch_no,
                            task_name="app.tasks.send.process_batch",
                            queue=queue_for_category(case.category),
                            args=(case.batch_no,),
                            dedup_key=f"approval:{approval_id}:approved",
                        ),
                    )
            if action == "reject":
                from app.services.send_inflight import request_inflight_release_for_batch

                await request_inflight_release_for_batch(
                    connection,
                    batch_id=int(batch_id),
                    reason="batch-rejected",
                )
                release_event = f"approval:{approval_id}:rejected"
                if not await request_usage_release_for_batch(
                    connection,
                    batch_id=int(batch_id),
                    event_id=release_event,
                ):
                    await enqueue_outbox(
                        connection,
                        OutboxEventSpec(
                            event_type="quota.compensation",
                            aggregate_type="approval",
                            aggregate_id=str(approval_id),
                            task_name="app.tasks.outbox.compensate_quota",
                            queue="realtime",
                            args=(
                                case.app_id,
                                case.dept,
                                case.category,
                                case.quota_date,
                                case.quota_cost,
                                release_event,
                            ),
                            dedup_key=release_event,
                        ),
                    )
            return case

    async def expire_due(self) -> list[ApprovalCase]:
        """先锁批次再锁审批，跳过忙单，每单独立提交状态、释放和通知。"""

        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    """
                        SELECT p.id FROM approval p JOIN sms_batch b ON b.id=p.batch_id
                        WHERE p.status='pending' AND p.expires_at<=now()
                          AND b.status='pending_approval'
                        ORDER BY p.expires_at,p.id LIMIT 500
                        """
                )
            )
            approval_ids = [int(value) for value in result.scalars()]
        cases: list[ApprovalCase] = []
        for approval_id in approval_ids:
            completed_case: ApprovalCase | None = None
            try:
                async with alert_transaction(engine) as connection:
                    locked = await connection.execute(
                        text("""
                            SELECT b.id FROM approval p JOIN sms_batch b ON b.id=p.batch_id
                            WHERE p.id=:approval_id AND b.status='pending_approval'
                            FOR UPDATE OF b SKIP LOCKED
                        """),
                        {"approval_id": approval_id},
                    )
                    batch_id = locked.scalar_one_or_none()
                    if batch_id is None:
                        continue
                    result = await connection.execute(
                        text("""
                            WITH due AS MATERIALIZED (
                              SELECT id FROM approval
                              WHERE id=:approval_id AND batch_id=:batch_id
                                AND status='pending' AND expires_at<=now()
                              FOR UPDATE SKIP LOCKED
                            ), expired AS (
                              UPDATE approval p SET status='expired',decided_at=now()
                              FROM due WHERE p.id=due.id
                              RETURNING p.id,p.batch_id,p.applicant,p.applicant_account_id,
                                p.applicant_identity_id,p.status,p.generation
                            )
                            UPDATE sms_batch b SET status='expired',updated_at=now()
                            FROM expired p
                            WHERE b.id=p.batch_id AND b.status='pending_approval'
                            RETURNING p.id approval_id,trim(b.batch_no) batch_no,p.applicant,
                              p.applicant_account_id,p.applicant_identity_id,b.app_id,b.dept,
                              to_char(b.created_at AT TIME ZONE 'Asia/Shanghai','YYYYMMDD')
                                quota_date,
                              b.quota_cost,b.category,p.status,b.status batch_status,p.generation
                        """),
                        {"approval_id": approval_id, "batch_id": batch_id},
                    )
                    row = result.mappings().one_or_none()
                    if row is None:
                        continue
                    case = _case(row)
                    await enqueue_batch_finished(connection, batch_id)
                    from app.services.send_inflight import request_inflight_release_for_batch

                    await request_inflight_release_for_batch(
                        connection,
                        batch_id=batch_id,
                        reason="batch-expired",
                    )
                    release_event = f"approval:{case.approval_id}:expired"
                    if not await request_usage_release_for_batch(
                        connection,
                        batch_id=batch_id,
                        event_id=release_event,
                    ):
                        await enqueue_outbox(
                            connection,
                            OutboxEventSpec(
                                event_type="quota.compensation",
                                aggregate_type="approval",
                                aggregate_id=str(case.approval_id),
                                task_name="app.tasks.outbox.compensate_quota",
                                queue="realtime",
                                args=(
                                    case.app_id,
                                    case.dept,
                                    case.category,
                                    case.quota_date,
                                    case.quota_cost,
                                    release_event,
                                ),
                                dedup_key=release_event,
                            ),
                        )
                    await notify_approval_expired(
                        case, AlertService(TransactionalAlertRepository(connection))
                    )
                    completed_case = case
            except (
                SQLAlchemyError,
                OSError,
                TimeoutError,
                RuntimeError,
                ValueError,
                KeyError,
                TypeError,
            ) as exc:
                LOGGER.error(
                    "approval expiry item failed",
                    extra={
                        "approval_id": approval_id,
                        "error_type": type(exc).__name__,
                    },
                )
                continue
            if completed_case is not None:
                cases.append(completed_case)
        return cases
