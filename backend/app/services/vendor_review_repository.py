"""签名与模板共用的审核状态批量写回和审计。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.audit import AuditEvent, insert_audit
from app.core.auth.principal_context import current_audit_principal
from app.core.runtime_resources import bind_connection_system_audit
from app.services.vendor_review import VendorStateUpdate, normalize_vendor_reject_reason

# 表、列及更新时间表达式均来自固定映射，厂商响应只参与绑定参数。
_TARGETS = {
    "sign": ("sms_sign", "vendor_sign_id", ""),
    "template": ("sms_template", "vendor_template_id", ",updated_at=now()"),
}


async def apply_vendor_states(
    connection: AsyncConnection,
    kind: Literal["sign", "template"],
    states: Sequence[VendorStateUpdate],
) -> int:
    """按本地 ID 顺序加锁，跳过改绑、过时和未变化的记录，只审计真实变更。"""

    table, vendor_column, timestamp = _TARGETS[kind]
    ids = [row[0] for row in states]
    if len(set(ids)) != len(ids):
        # UPDATE FROM 有多条匹配时并不保证取哪一条。
        raise ValueError(f"duplicate local {kind} id")
    changes = await connection.execute(
        text(f"""
            WITH locked AS MATERIALIZED (
              SELECT s.id,s.vendor_id,s.version,s.state,s.reason
              FROM unnest(
                CAST(:ids AS bigint[]),CAST(:vendor_ids AS text[]),
                CAST(:versions AS bigint[]),CAST(:states AS text[]),CAST(:reasons AS text[])
              ) AS s(id,vendor_id,version,state,reason)
              JOIN {table} t ON t.id=s.id
              WHERE t.vendor_state IN ('pending','approved','rejected')
                AND t.{vendor_column}=s.vendor_id AND t.xmin::text::bigint=s.version
                AND (t.vendor_state IS DISTINCT FROM s.state
                  OR t.vendor_reject_reason IS DISTINCT FROM s.reason)
              ORDER BY t.id FOR UPDATE OF t
            )
            UPDATE {table} t
            SET vendor_state=s.state,vendor_reject_reason=s.reason{timestamp}
            FROM locked s
            WHERE t.id=s.id AND t.{vendor_column}=s.vendor_id
              AND t.xmin::text::bigint=s.version
            RETURNING t.id,t.vendor_state
        """),
        {
            "ids": ids,
            "vendor_ids": [row[1] for row in states],
            "versions": [row[2] for row in states],
            "states": [row[3] for row in states],
            "reasons": [
                normalize_vendor_reject_reason(state, reason)
                for _, _, _, state, reason in states
            ],
        },
    )
    changed = [(int(r["id"]), str(r["vendor_state"])) for r in changes.mappings()]
    if not changed:
        return 0

    action = f"{kind}_sync"
    principal = current_audit_principal()
    if principal is None:
        # 签名绑定事务、生产者和动作，同一事务内每个对象仍独立通过审计触发器。
        await bind_connection_system_audit(
            connection, actor_name="vendor-state-sync", action=action
        )
        await connection.execute(
            text("""
                INSERT INTO audit_log(
                  actor,actor_subject_kind,role,action,object_type,object_id,after_val
                )
                SELECT 'vendor-state-sync','system','system',:action,:kind,CAST(id AS text),
                       jsonb_build_object('vendor_state',state)
                FROM unnest(CAST(:ids AS bigint[]),CAST(:states AS text[])) AS u(id,state)
                ORDER BY id
            """),
            {
                "action": action,
                "kind": kind,
                "ids": [i for i, _ in changed],
                "states": [state for _, state in changed],
            },
        )
    else:
        for object_id, state in changed:
            await insert_audit(
                connection,
                AuditEvent(
                    principal=principal,
                    action=action,
                    object_type=kind,
                    object_id=str(object_id),
                    role=getattr(principal, "role", None),
                    after={"vendor_state": state},
                ),
            )
    return len(changed)
