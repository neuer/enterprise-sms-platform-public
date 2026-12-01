"""厂商提交终态化、安全故障切换与回执投影的共享测试夹具。"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import text

from app.services.crypto import CryptoService
from app.services.report_ingest import ProtectedReport
from tests.integration.pipeline_postgres_fixtures import (
    insert_app,
    prepare_partitioned_db,
)
from tests.support.crypto_fixtures import make_crypto

if TYPE_CHECKING:
    from app.tasks.send import ChunkPayload
    from app.tasks.send_repository import SqlChunkStore

_prepare_db = prepare_partitioned_db


def _report(
    crypto: CryptoService,
    *,
    event_key: str,
    custom_id: str,
    status: int,
    event_time: datetime,
) -> ProtectedReport:
    """构造受保护的厂商状态报告测试记录。"""
    protected = crypto.protect_phone("13800138000")
    states = {0: "unknown", 1: "delivered", 2: "failed", 99: "failed"}
    return ProtectedReport(
        event_key=event_key,
        vendor_task_id=crypto.stable_hmac_fingerprint(
            f"vendor-{custom_id}".encode(), domain="vendor-task-id"
        )[1],
        custom_id=crypto.stable_hmac_fingerprint(
            custom_id.encode(), domain="vendor-custom-id"
        )[1],
        match_custom_id=custom_id,
        phone_enc=protected.phone_enc,
        phone_hmac=protected.phone_hmac,
        phone_mask=protected.phone_mask,
        key_version=protected.key_version,
        report_status=status,
        message_status=states.get(status, "other"),
        report_desc=f"status-{status}",
        report_time=event_time,
        phone_hmacs=tuple(crypto.hmac_candidates("13800138000").values()),
    )


def _settings(database_url: Any) -> Any:
    return cast(Any, SimpleNamespace(database_url=database_url))


def _store(database_url: Any, registry: Any = None) -> SqlChunkStore:
    from app.tasks.send_repository import SqlChunkStore

    return SqlChunkStore(
        make_crypto(b"v"),
        settings=_settings(database_url),
        redis=cast(Any, object()),
        registry=registry,
    )


class MemoryRedis:
    """供 SendWorker 路由控制面读取使用的内存 Redis 替身。"""

    def __init__(self) -> None:
        self.data: dict[str, object] = {}

    async def mget(self, keys: list[str]) -> list[object]:
        return [self.data.get(key) for key in keys]

    async def get(self, key: str) -> object:
        return self.data.get(key)

    async def set(self, key: str, value: object, ex: int | None = None) -> None:
        del ex
        self.data[key] = value

    async def eval(self, script: str, n: int, *args: object) -> int:
        del script
        keys = args[:n]
        value = args[n] if len(args) > n else "1"
        for key in keys:
            self.data[str(key)] = value
        return 1


def _worker_store(database_url: Any, registry: Any = None) -> SqlChunkStore:
    from app.tasks.send_repository import SqlChunkStore

    return SqlChunkStore(
        make_crypto(b"v"),
        settings=_settings(database_url),
        redis=cast(Any, MemoryRedis()),
        registry=registry,
    )


def _payload(
    chunk_id: int,
    batch_id: int,
    nonce: str,
    index: int,
    **kwargs: Any,
) -> ChunkPayload:
    from app.tasks.send import ChunkPayload

    return ChunkPayload(
        chunk_id=chunk_id,
        batch_id=batch_id,
        custom_id=f"{nonce[:24]}{index:08d}",
        phones=("13800138000",),
        content="通知内容",
        template_id="",
        sign_name="【青鸾】",
        **kwargs,
    )


async def _insert_app(engine: Any, nonce: str) -> int:
    return await insert_app(engine, nonce, name_prefix="finalize")


async def _seed_chunk(
    engine: Any,
    *,
    app_id: int,
    nonce: str,
    index: int,
    status: str = "submitting",
    vendor_task_id: str | None = None,
    submitted_at: bool = False,
    message_status: str = "pending",
    batch_status: str = "sending",
    category: str = "notice",
) -> tuple[int, int]:
    """构造单条加密消息与分片的厂商提交测试数据。"""
    custom_id = f"{nonce[:24]}{index:08d}"
    protected = make_crypto(b"v").protect_phone("13800138000")
    async with engine.begin() as connection:
        batch_id = int(
            (
                await connection.execute(
                    text(
                        """
                        INSERT INTO sms_batch(
                          batch_no,channel,app_id,dept,content,category,
                          display_content_enc,send_content_enc,status,total
                        ) VALUES(
                          :batch_no,'api',:app_id,'平台部','[encrypted]',:category,
                          :content_enc,:content_enc,:status,1
                        ) RETURNING id
                        """
                    ),
                    {
                        "batch_no": custom_id,
                        "app_id": app_id,
                        "content_enc": b"cipher-content",
                        "status": batch_status,
                        "category": category,
                    },
                )
            ).scalar_one()
        )
        chunk_id = int(
            (
                await connection.execute(
                    text(
                        """
                        INSERT INTO sms_chunk(
                          batch_id,chunk_no,custom_id,vendor_task_id,
                          phone_count,status,submitted_at,submitting_since
                        ) VALUES(
                          :batch_id,1,:custom_id,:vendor_task_id,
                          1,:status,
                          CASE WHEN :submitted_at THEN now() ELSE NULL END,
                          now()
                        ) RETURNING id
                        """
                    ),
                    {
                        "batch_id": batch_id,
                        "custom_id": custom_id,
                        "vendor_task_id": vendor_task_id,
                        "status": status,
                        "submitted_at": submitted_at,
                    },
                )
            ).scalar_one()
        )
        await connection.execute(
            text(
                """
                INSERT INTO sms_message(
                  batch_id,chunk_id,phone_enc,phone_hmac,phone_mask,
                  key_version,status
                ) VALUES(
                  :batch_id,:chunk_id,:phone_enc,:phone_hmac,:phone_mask,
                  :key_version,:message_status
                )
                """
            ),
            {
                "batch_id": batch_id,
                "chunk_id": chunk_id,
                "phone_enc": protected.phone_enc,
                "phone_hmac": protected.phone_hmac,
                "phone_mask": protected.phone_mask,
                "key_version": protected.key_version,
                "message_status": message_status,
            },
        )
    return batch_id, chunk_id


async def _snapshot(engine: Any, chunk_id: int) -> dict[str, Any]:
    async with engine.connect() as connection:
        row = (
            (
                await connection.execute(
                    text(
                        """
                        SELECT c.status AS chunk_status, c.vendor_task_id,
                               c.route_generation, c.next_vendor,
                               c.failover_from_attempt_id, a.outcome, a.generation,
                               a.safe_to_failover, a.vendor_id,
                               (
                                 SELECT m.status FROM sms_message m
                                 WHERE m.chunk_id=c.id
                                 ORDER BY m.id LIMIT 1
                               ) AS message_status
                        FROM sms_chunk c
                        LEFT JOIN sms_vendor_attempt a ON a.chunk_id=c.id
                        WHERE c.id=:chunk_id
                        ORDER BY a.generation DESC NULLS LAST
                        LIMIT 1
                        """
                    ),
                    {"chunk_id": chunk_id},
                )
            )
            .mappings()
            .one()
        )
    return dict(row)


async def _cleanup(
    engine: Any,
    *,
    app_id: int | None,
    batch_ids: list[int],
    chunk_ids: list[int],
) -> None:
    async with engine.begin() as connection:
        if chunk_ids:
            await connection.execute(
                text("DELETE FROM sms_vendor_attempt WHERE chunk_id=ANY(:ids)"),
                {"ids": chunk_ids},
            )
            await connection.execute(
                text("DELETE FROM sms_message WHERE chunk_id=ANY(:ids)"),
                {"ids": chunk_ids},
            )
            await connection.execute(
                text("DELETE FROM sms_chunk WHERE id=ANY(:ids)"),
                {"ids": chunk_ids},
            )
        if batch_ids:
            await connection.execute(
                text("DELETE FROM sms_batch WHERE id=ANY(:ids)"),
                {"ids": batch_ids},
            )
        if app_id is not None:
            await connection.execute(
                text("DELETE FROM app WHERE id=:app_id"),
                {"app_id": app_id},
            )
