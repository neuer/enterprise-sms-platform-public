"""callback_task 投递物料读取与应用授权双层租约仓储辅助。"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text

from app.core.runtime_resources import ManagedAsyncEngine
from app.services import callback_batch_event as batch_events
from app.services.callback import (
    CallbackMaterial,
    CallbackMessage,
    CallbackTaskRef,
    MessageReportData,
)
from app.services.callback_authority import CallbackAuthorityBusy, lock_callback_authority


class _SqlCallbackDeliveryMixin:
    """封装回调出站白名单策略读取、密文物料装载与应用级并发授权租约。"""

    def _engine(self) -> ManagedAsyncEngine:
        raise NotImplementedError

    async def callback_allow_cidrs(self) -> str:
        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text("SELECT value FROM sys_config WHERE key='callback_allow_cidrs'")
            )
            return str(result.scalar_one())

    async def load_material(
        self,
        task_id: int,
        lease_id: UUID,
    ) -> CallbackMaterial | None:
        engine = self._engine()
        async with engine.connect() as connection:
            task_result = await connection.execute(
                text(
                    """
                        SELECT t.id,t.event_id,t.correlation_id,t.app_id,a.name app_name,
                          t.event,t.url,t.batch_id,
                          t.message_ids,t.message_times,t.event_keys,t.callback_secret_enc,
                          t.callback_secret_key_version,t.signature_version
                        FROM callback_task t JOIN app a ON a.id=t.app_id
                        WHERE t.id=:task_id AND t.status='retrying'
                          AND t.lease_id=:lease_id AND t.lease_expires_at>now()
                          AND a.status=1 AND a.callback_url=t.url
                          AND a.callback_secret_enc=t.callback_secret_enc
                          AND (
                            t.event<>'message.report'
                            OR a.callback_report_enabled=true
                          )
                        """
                ),
                {"task_id": task_id, "lease_id": lease_id},
            )
            row = task_result.mappings().one_or_none()
            if row is None or row["batch_id"] is None:
                return None
            task = CallbackTaskRef(
                task_id=int(row["id"]),
                event_id=UUID(str(row["event_id"])),
                correlation_id=UUID(str(row["correlation_id"])),
                app_name=str(row["app_name"]),
                event=str(row["event"]),
                url=str(row["url"]),
                callback_secret_enc=bytes(row["callback_secret_enc"]),
                callback_secret_key_version=int(row["callback_secret_key_version"]),
                signature_version=int(row["signature_version"]),
                batch_id=int(row["batch_id"]),
                message_ids=tuple(int(value) for value in row["message_ids"]),
                message_times=tuple(row["message_times"]),
            )
            if task.event == "batch.finished":
                batch_result = await connection.execute(
                    text(batch_events.FINISHED_SNAPSHOT_SQL),
                    {"task_id": task.task_id},
                )
                batch_row = batch_result.mappings().one_or_none()
                if batch_row is None:
                    raise batch_events.CallbackSnapshotUnavailable("批次终态缺少冻结汇总")
                return CallbackMaterial(
                    task,
                    batch=batch_events.batch_from_snapshot(batch_row),
                )
            if task.event == "message.report":
                messages_result = await connection.execute(
                    text(
                        """
                            WITH refs AS (
                              SELECT * FROM unnest(
                                CAST(:message_ids AS bigint[]),
                                CAST(:message_times AS timestamptz[]),
                                CAST(:event_keys AS char(64)[])
                              ) WITH ORDINALITY AS r(id,created_at,event_key,ord)
                            )
                            SELECT trim(b.batch_no) batch_no,b.biz_id,m.phone_enc,
                              trim(m.phone_hmac) phone_hmac,m.key_version,
                              e.message_status status,e.report_desc,
                              e.report_time
                            FROM refs r JOIN sms_message m
                              ON m.id=r.id AND m.created_at=r.created_at
                            JOIN callback_report_event e
                              ON e.event_key=r.event_key
                            JOIN sms_batch b ON b.id=m.batch_id
                            ORDER BY r.ord
                            """
                    ),
                    {
                        "message_ids": list(task.message_ids),
                        "message_times": list(task.message_times),
                        "event_keys": list(row["event_keys"]),
                    },
                )
                rows = list(messages_result.mappings())
                if not rows:
                    raise ValueError("callback message references unavailable")
                return CallbackMaterial(
                    task,
                    message_report=MessageReportData(
                        str(rows[0]["batch_no"]),
                        str(rows[0]["biz_id"]) if rows[0]["biz_id"] is not None else None,
                        tuple(
                            CallbackMessage(
                                bytes(item["phone_enc"]),
                                str(item["phone_hmac"]),
                                int(item["key_version"]),
                                str(item["status"]),
                                str(item["report_desc"] or ""),
                                item["report_time"],
                            )
                            for item in rows
                        ),
                    ),
                )
            raise ValueError("unsupported callback event")

    async def acquire_authority(
        self,
        task_id: int,
        lease_id: UUID,
    ) -> bool:
        """短事务内锁定 app 并登记最长 30 秒的在途权限租约。"""

        engine = self._engine()
        async with engine.begin() as connection:
            app_result = await connection.execute(
                text(
                    """
                        SELECT t.app_id FROM callback_task t
                        WHERE t.id=:task_id
                        """
                ),
                {"task_id": task_id},
            )
            app_id = app_result.scalar_one_or_none()
            if app_id is None:
                return False
            await lock_callback_authority(connection, int(app_id))
            await connection.execute(
                text(
                    "DELETE FROM callback_authority_lease "
                    "WHERE app_id=:app_id AND expires_at<=now()"
                ),
                {"app_id": app_id},
            )
            inserted = await connection.execute(
                text(
                    """
                        INSERT INTO callback_authority_lease(
                          app_id,task_id,lease_id,expires_at
                        )
                        SELECT t.app_id,t.id,:lease_id,now()+interval '30 seconds'
                        FROM callback_task t JOIN app a ON a.id=t.app_id
                        WHERE t.id=:task_id AND t.status='retrying'
                          AND t.lease_id=:lease_id AND t.lease_expires_at>now()
                          AND a.status=1 AND a.callback_url=t.url
                          AND a.callback_secret_enc=t.callback_secret_enc
                          AND (t.event<>'message.report' OR a.callback_report_enabled=true)
                        ON CONFLICT DO NOTHING RETURNING app_id
                        """
                ),
                {"task_id": task_id, "lease_id": lease_id},
            )
            if inserted.scalar_one_or_none() is not None:
                return True
            busy = await connection.execute(
                text(
                    "SELECT 1 FROM callback_authority_lease "
                    "WHERE app_id=:app_id AND expires_at>now()"
                ),
                {"app_id": app_id},
            )
            if busy.scalar_one_or_none() is not None:
                raise CallbackAuthorityBusy("callback authority lease is busy")
            return False

    async def release_authority(self, task_id: int, lease_id: UUID) -> None:
        engine = self._engine()
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "DELETE FROM callback_authority_lease "
                    "WHERE task_id=:task_id AND lease_id=:lease_id"
                ),
                {"task_id": task_id, "lease_id": lease_id},
            )

    async def confirm_authority(self, task_id: int, lease_id: UUID) -> bool:
        """DNS 校验后再次串行化 app 变更，并把授权覆盖到有界 POST 完成。"""

        engine = self._engine()
        async with engine.begin() as connection:
            current = await connection.execute(
                text("SELECT app_id FROM callback_task WHERE id=:task_id"),
                {"task_id": task_id},
            )
            app_id = current.scalar_one_or_none()
            if app_id is None:
                return False
            await lock_callback_authority(connection, int(app_id))
            current = await connection.execute(
                text(
                    """
                        SELECT a.id FROM callback_task t JOIN app a ON a.id=t.app_id
                        WHERE t.id=:task_id AND t.status='retrying'
                          AND t.lease_id=:lease_id AND t.lease_expires_at>now()
                          AND a.status=1 AND a.callback_url=t.url
                          AND a.callback_secret_enc=t.callback_secret_enc
                          AND (t.event<>'message.report' OR a.callback_report_enabled=true)
                        """
                ),
                {"task_id": task_id, "lease_id": lease_id},
            )
            confirmed_app_id = current.scalar_one_or_none()
            if confirmed_app_id is None:
                return False
            renewed = await connection.execute(
                text(
                    """
                        UPDATE callback_authority_lease
                        SET expires_at=now()+interval '30 seconds'
                        WHERE app_id=:app_id AND task_id=:task_id
                          AND lease_id=:lease_id AND expires_at>now()
                        RETURNING app_id
                        """
                ),
                {
                    "app_id": confirmed_app_id,
                    "task_id": task_id,
                    "lease_id": lease_id,
                },
            )
            return renewed.scalar_one_or_none() is not None
