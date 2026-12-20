"""发送分片的准备与受控解密载荷：按批次切分片、装配调用载荷。"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.services.crypto import CryptoService, EncryptionContext
from app.settings import Settings
from app.tasks.send import (
    ChunkPayload,
)
from app.tasks.send_repository.contracts import SendTransactionEngine


async def _plan_pending_chunks(
    connection: AsyncConnection,
    *,
    batch_id: int,
    batch_no: str,
    batch_size: int,
    expected: int,
    reservation_id: UUID | None,
    segments: int,
    app_id: int | None,
) -> list[int]:
    """持有批次锁且无历史分片时，按消息复合主键分组并原子绑定用量和明细。"""

    # 新分区的统计信息可能滞后。用复合主键回查明细，按片号直接取 ID，
    # 避免对每条明细反复扫描同一批次的所有行和分片。
    result = await connection.execute(
        text("""
            WITH numbered AS MATERIALIZED (
              SELECT id,created_at,batch_id,status,CAST(
                (row_number() OVER (ORDER BY id,created_at)-1)/CAST(:size AS bigint)+1
                AS integer
              ) AS chunk_no
              FROM sms_message
              WHERE batch_id=:batch_id AND chunk_id IS NULL AND status='pending'
            ), created AS (
              INSERT INTO sms_chunk(batch_id,chunk_no,custom_id,phone_count)
              SELECT :batch_id,chunk_no,
                     CAST(:prefix AS text)||lpad(CAST(chunk_no AS text),8,'0'),count(*)::int
              FROM numbered GROUP BY chunk_no ORDER BY chunk_no
              RETURNING id,chunk_no,phone_count
            ), allocated AS (
              INSERT INTO usage_chunk_allocation(
                chunk_id,batch_id,reservation_id,recipient_count,segment_count,request_count,app_id
              )
              SELECT id,:batch_id,CAST(:reservation_id AS uuid),phone_count,
                     CAST(:segments AS integer)*phone_count,
                     CASE WHEN chunk_no=1 THEN 1 ELSE 0 END,CAST(:app_id AS bigint)
              FROM created RETURNING chunk_id
            ), planned AS MATERIALIZED (
              SELECT array_agg(c.id ORDER BY c.chunk_no) AS chunk_ids,
                     sum(c.phone_count) AS recipients
              FROM created c JOIN allocated a ON a.chunk_id=c.id
            ), assigned AS (
              UPDATE sms_message m SET chunk_id=(SELECT chunk_ids FROM planned)[n.chunk_no]
              FROM numbered n
              WHERE m.id=n.id AND m.created_at=n.created_at AND m.batch_id=n.batch_id
                AND m.status=n.status AND m.chunk_id IS NULL
              RETURNING m.id
            )
            SELECT chunk_ids,recipients,(SELECT count(*) FROM assigned) AS assigned FROM planned
        """),
        {
            "batch_id": batch_id,
            "prefix": batch_no[:24],
            "size": batch_size,
            "reservation_id": reservation_id,
            "segments": segments,
            "app_id": app_id,
        },
    )
    plan = result.mappings().one()
    if expected < 1 or plan["recipients"] != expected or plan["assigned"] != expected:
        raise RuntimeError("分片用量或待发送明细与批次数量不符")
    return [int(value) for value in plan["chunk_ids"]]


class ChunkPayloadMixin:
    """SqlChunkStore 的分片准备与载荷装配；号码只在内存中受控解密。"""

    crypto: CryptoService
    settings: Settings

    if TYPE_CHECKING:
        # 由 SqlChunkStore 提供；运行时不定义桩，方法解析仍走 SqlChunkStore 的实现。
        def _engine(self) -> SendTransactionEngine: ...

        @staticmethod
        def lane_for(category: str) -> str: ...

        @staticmethod
        async def _enqueue_chunk_ready(
            connection: AsyncConnection,
            chunk_ids: list[int],
            lane: str,
        ) -> None: ...

    async def _payload(
        self,
        connection: AsyncConnection,
        chunk_id: int,
    ) -> ChunkPayload:
        result = await connection.execute(
            text(
                """
                SELECT c.id chunk_id, c.batch_id, c.custom_id,c.retry_count,
                       c.status chunk_status, c.parent_chunk_id,
                       COALESCE(c.selected_vendor,'zhihui') selected_vendor,
                       COALESCE(c.route_generation,1) route_generation,
                       c.next_vendor, COALESCE(c.route_policy_version,1) route_policy_version,
                       c.failover_from_attempt_id,
                       trim(b.batch_no) batch_no,b.send_content_enc,b.sign_name,
                       b.category,b.is_test, t.vendor_template_id
                FROM sms_chunk c
                JOIN sms_batch b ON b.id=c.batch_id
                LEFT JOIN sms_template t ON t.id=b.template_id
                WHERE c.id=:chunk_id
                """
            ),
            {"chunk_id": chunk_id},
        )
        row = result.mappings().one()
        phones_result = await connection.execute(
            text(
                """
                SELECT m.phone_enc, trim(m.phone_hmac) phone_hmac, m.key_version
                FROM sms_message m
                WHERE m.batch_id=:batch_id AND m.chunk_id=:chunk_id AND m.status='pending'
                ORDER BY m.id, m.created_at
                """
            ),
            {"chunk_id": chunk_id, "batch_id": int(row["batch_id"])},
        )
        phone_rows = list(phones_result.mappings())
        phones = tuple(
            self.crypto.decrypt_phone(
                bytes(item["phone_enc"]),
                int(item["key_version"]),
                str(item["phone_hmac"]),
            )
            for item in phone_rows
        )
        return ChunkPayload(
            chunk_id=int(row["chunk_id"]),
            batch_id=int(row["batch_id"]),
            custom_id=str(row["custom_id"]).strip(),
            phones=phones,
            content=self.crypto.decrypt_bound_packed_text(
                bytes(row["send_content_enc"]),
                EncryptionContext(
                    domain="sms-content",
                    table="sms_batch",
                    column="send_content_enc",
                    object_id=str(row["batch_no"]),
                ),
            ),
            template_id=(
                str(row["vendor_template_id"]) if row["vendor_template_id"] is not None else ""
            ),
            sign_name=str(row["sign_name"] or ""),
            retry_count=int(row["retry_count"]),
            selected_vendor=str(row.get("selected_vendor") or "zhihui"),
            route_generation=max(1, int(row.get("route_generation") or 1)),
            category=str(row.get("category") or "notice"),
            is_test=bool(row["is_test"]),
            parent_chunk_id=(
                int(row["parent_chunk_id"]) if row.get("parent_chunk_id") is not None else None
            ),
            status=str(row.get("chunk_status") or "pending"),
            next_vendor=(str(row["next_vendor"]) if row.get("next_vendor") is not None else None),
            route_policy_version=max(1, int(row.get("route_policy_version") or 1)),
            failover_from_attempt_id=(
                int(row["failover_from_attempt_id"])
                if row.get("failover_from_attempt_id") is not None
                else None
            ),
        )

    async def load_chunk(self, chunk_id: int) -> tuple[ChunkPayload, str] | None:
        engine = self._engine()
        async with engine.connect() as connection:
            status_result = await connection.execute(
                text(
                    """
                        SELECT c.status, b.category, b.status batch_status
                        FROM sms_chunk c
                        JOIN sms_batch b ON b.id=c.batch_id
                        WHERE c.id=:chunk_id
                          AND b.status IN ('queued','sending')
                          AND (c.status='pending' OR (
                            c.status IN ('retrying','failover_pending')
                            AND (c.retry_not_before IS NULL OR c.retry_not_before<=now())
                          ))
                        """
                ),
                {"chunk_id": chunk_id},
            )
            row = status_result.mappings().one_or_none()
            if (
                row is None
                or row["status"] not in {"pending", "retrying", "failover_pending"}
                or row["batch_status"] not in {"queued", "sending"}
            ):
                return None
            return (
                await self._payload(connection, chunk_id),
                self.lane_for(str(row["category"])),
            )

    async def prepare_chunks(
        self,
        batch_no: str,
        batch_size: int,
    ) -> tuple[list[int], str]:
        """规划分片并登记 child Outbox；事务内只处理元数据，不解密手机号。"""

        if batch_size < 1:
            raise ValueError("vendor_batch_size must be positive")
        engine = self._engine()
        async with engine.begin() as connection:
            batch_result = await connection.execute(
                text(
                    "SELECT id, category, status, app_id, "
                    "usage_reservation_id, segments, total FROM sms_batch "
                    "WHERE batch_no=:batch_no FOR UPDATE"
                ),
                {"batch_no": batch_no},
            )
            batch = batch_result.mappings().one_or_none()
            if batch is None:
                raise RuntimeError("批次状态不允许发送")
            if str(batch["status"]) in {
                "completed", "completed_unknown", "cancelled", "rejected", "expired",
            }:
                # 子分片可能先于 batch.ready 的完成确认进入终态；遗留事件只确认完成。
                return [], self.lane_for(str(batch["category"]))
            if str(batch["status"]) not in {"queued", "sending"}:
                raise RuntimeError("批次状态不允许发送")
            batch_id = int(batch["id"])
            existing = await connection.execute(
                text(
                    """
                        SELECT id FROM sms_chunk WHERE batch_id=:batch_id
                          AND (status='pending' OR (
                            status IN ('retrying','failover_pending')
                            AND (retry_not_before IS NULL OR retry_not_before<=now())
                          )) ORDER BY chunk_no FOR UPDATE SKIP LOCKED
                        """
                ),
                {"batch_id": batch_id},
            )
            chunk_ids = [int(value) for value in existing.scalars()]
            if not chunk_ids:
                any_chunks = await connection.execute(
                    text("SELECT EXISTS(SELECT 1 FROM sms_chunk WHERE batch_id=:batch_id)"),
                    {"batch_id": batch_id},
                )
                if any_chunks.scalar_one():
                    if str(batch["status"]) == "queued":
                        await connection.execute(
                            text(
                                "UPDATE sms_batch SET status='sending',updated_at=now() "
                                "WHERE id=:id AND status='queued'"
                            ),
                            {"id": batch_id},
                        )
                    return [], self.lane_for(str(batch["category"]))
                chunk_ids = await _plan_pending_chunks(
                    connection,
                    batch_id=batch_id,
                    batch_no=batch_no,
                    batch_size=batch_size,
                    expected=int(batch["total"]),
                    reservation_id=batch["usage_reservation_id"],
                    segments=int(batch["segments"]),
                    app_id=batch["app_id"],
                )
                await connection.execute(
                    text("UPDATE sms_batch SET status='sending',updated_at=now() WHERE id=:id"),
                    {"id": batch_id},
                )
                from app.services.send_inflight import materialize_in_flight_reservation

                app_limit = 200
                if batch["app_id"] is not None:
                    limit_row = await connection.execute(
                        text("SELECT max_in_flight_chunks FROM app WHERE id=:app_id"),
                        {"app_id": batch["app_id"]},
                    )
                    loaded_limit = limit_row.scalar_one_or_none()
                    if loaded_limit is not None:
                        app_limit = max(1, int(loaded_limit))
                await materialize_in_flight_reservation(
                    connection,
                    batch_id=batch_id,
                    actual_chunks=len(chunk_ids),
                    limit=app_limit,
                )
            elif str(batch["status"]) == "queued":
                await connection.execute(
                    text(
                        "UPDATE sms_batch SET status='sending',updated_at=now() "
                        "WHERE id=:id AND status='queued'"
                    ),
                    {"id": batch_id},
                )
            lane = self.lane_for(str(batch["category"]))
            await self._enqueue_chunk_ready(connection, chunk_ids, lane)
            return chunk_ids, lane
