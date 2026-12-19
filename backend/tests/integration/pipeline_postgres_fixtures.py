"""发送流水线、在途配额、账本投影与下发剔除的 PostgreSQL 共享测试夹具。"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest_asyncio
from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.runtime_resources import (
    _set_audit_transaction_context,
    bind_connection_system_audit,
)
from app.services.send_inflight import (
    bind_in_flight_reservation,
    materialize_in_flight_reservation,
    reserve_in_flight_chunks,
)
from app.services.usage_ledger import (
    APPLY_PROJECTION_LUA,
    UsageLedgerService,
)
from app.services.usage_ledger.projection import (
    APPLY_PROJECTIONS_LUA,
    BEGIN_PROJECTION_REBUILD_LUA,
    PUBLISH_PROJECTION_READY_LUA,
    RENEW_PROJECTION_REBUILD_LUA,
)
from scripts_support.maintain_partitions import maintain
from tests.support.crypto_fixtures import make_crypto

if TYPE_CHECKING:
    from app.tasks.send import ChunkPayload


async def prepare_partitioned_db(engine: Any) -> None:
    """在系统审计签名上下文中确保未来 3 个月消息与上行分区已就绪。"""
    async with engine.begin() as connection:
        await bind_connection_system_audit(
            connection,
            actor_name="partition-maintenance",
            action="partition.maintenance",
            producer_domain="api",
        )
        await maintain(connection, future_months=3)


_prepare_db = prepare_partitioned_db


async def insert_app_on_conn(
    connection: Any,
    nonce: str,
    *,
    name_prefix: str = "app",
    api_key_hash: str = "b" * 64,
    max_in_flight_chunks: int | None = None,
    blacklist_check: bool | None = None,
) -> int:
    """在既有事务连接中插入合成测试应用，仅显式覆盖传入的可选列。"""
    columns = ["name", "dept", "api_key_hash", "api_key_prefix", "created_by"]
    values = [":name", "'平台部'", ":api_key_hash", ":api_key_prefix", "'test'"]
    params: dict[str, Any] = {
        "name": f"{name_prefix}-{nonce}",
        "api_key_hash": api_key_hash,
        "api_key_prefix": nonce[:8],
    }
    if max_in_flight_chunks is not None:
        columns.append("max_in_flight_chunks")
        values.append(":max_in_flight_chunks")
        params["max_in_flight_chunks"] = max_in_flight_chunks
    if blacklist_check is not None:
        columns.append("blacklist_check")
        values.append(":blacklist_check")
        params["blacklist_check"] = blacklist_check
    statement = (
        f"INSERT INTO app({','.join(columns)}) "
        f"VALUES({','.join(values)}) RETURNING id"
    )
    return int((await connection.execute(text(statement), params)).scalar_one())


async def insert_app(
    engine: Any,
    nonce: str,
    *,
    name_prefix: str = "app",
    api_key_hash: str = "b" * 64,
    max_in_flight_chunks: int | None = None,
    blacklist_check: bool | None = None,
) -> int:
    """开启独立事务插入合成测试应用并返回 app_id。"""
    async with engine.begin() as connection:
        return await insert_app_on_conn(
            connection,
            nonce,
            name_prefix=name_prefix,
            api_key_hash=api_key_hash,
            max_in_flight_chunks=max_in_flight_chunks,
            blacklist_check=blacklist_check,
        )


async def insert_split_app(engine: Any, nonce: str, *, limit: int = 200) -> int:
    """插入带指定 max_in_flight_chunks 上限的拆分测试应用。"""
    return await insert_app(
        engine,
        nonce,
        name_prefix="split",
        api_key_hash="c" * 64,
        max_in_flight_chunks=limit,
    )


async def insert_dispatch_app(
    connection: Any,
    nonce: str,
    *,
    blacklist_check: bool,
) -> int:
    """在既有事务连接中插入带显式黑名单开关的下发测试应用。"""
    return await insert_app_on_conn(
        connection,
        nonce,
        name_prefix="dispatch",
        api_key_hash=(nonce + nonce)[:64],
        blacklist_check=blacklist_check,
    )


async def inflight_balance(engine: Any, app_id: int) -> int:
    """读取指定应用的 send_inflight_balance.reserved_chunks（要求行存在）。"""
    async with engine.connect() as connection:
        value = (
            await connection.execute(
                text(
                    "SELECT reserved_chunks FROM send_inflight_balance "
                    "WHERE app_id=:app_id"
                ),
                {"app_id": app_id},
            )
        ).scalar_one()
    return int(value)


async def inflight_balance_or_none(engine: Any, app_id: int) -> int | None:
    """读取指定应用的 send_inflight_balance.reserved_chunks（允许尚未建行）。"""
    async with engine.connect() as connection:
        value = (
            await connection.execute(
                text(
                    "SELECT reserved_chunks FROM send_inflight_balance "
                    "WHERE app_id=:app_id"
                ),
                {"app_id": app_id},
            )
        ).scalar_one_or_none()
    return None if value is None else int(value)


class NoDisposeEngine:
    """包裹共享 AsyncEngine 并屏蔽 dispose，防止业务服务提前关闭测试池。"""

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    def begin(self) -> Any:
        return self._engine.begin()

    def connect(self) -> Any:
        return self._engine.connect()

    async def dispose(self) -> None:
        return None


_NoDisposeEngine = NoDisposeEngine


class BoundLedger(UsageLedgerService):
    """绑定显式测试 AsyncEngine 的配额/频控账本服务。"""

    def __init__(self, redis: Any, settings: Any, engine: Any) -> None:
        super().__init__(redis, settings, clock=lambda: datetime.now(UTC))
        self._bound_engine = engine

    def _engine(self) -> Any:
        return self._bound_engine


class ProjectionRedis:
    """模拟控制面 Redis 投影 Lua 协议与故障注入的内存替身。"""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.fail = False
        self.fail_eval = False

    async def get(self, name: str) -> str | None:
        if self.fail:
            raise ConnectionError("synthetic redis outage")
        return self.values.get(name)

    async def set(self, name: str, value: Any, **kwargs: Any) -> bool:
        if self.fail:
            raise ConnectionError("synthetic redis outage")
        if kwargs.get("nx") and name in self.values:
            return False
        self.values[name] = str(value)
        return True

    async def mget(self, keys: Sequence[str]) -> list[str | None]:
        if self.fail:
            raise ConnectionError("synthetic redis outage")
        return [self.values.get(key) for key in keys]

    async def eval(self, script: str, numkeys: int, *args: Any) -> int:
        if self.fail or self.fail_eval:
            raise ConnectionError("synthetic redis outage")
        if script == BEGIN_PROJECTION_REBUILD_LUA:
            barrier, ready, token, _ttl = args
            self.values[str(barrier)] = str(token)
            self.values.pop(str(ready), None)
            return 1
        if script == RENEW_PROJECTION_REBUILD_LUA:
            barrier, token, _ttl = args
            return int(self.values.get(str(barrier)) == str(token))
        if script == PUBLISH_PROJECTION_READY_LUA:
            keys, arguments = args[:numkeys], args[numkeys:]
            owner = self.values.get(str(keys[0]))
            token = str(arguments[0])
            if (not token and owner is not None) or (token and owner != token):
                return 0
            for key in keys[1:]:
                self.values[str(key)] = "1"
            if token:
                self.values.pop(str(keys[0]), None)
            return 1
        if script == APPLY_PROJECTION_LUA:
            assert numkeys == 2
            key, version_key, value, version, _expires_at = args
            rows = [(key, version_key, value, version)]
        else:
            assert script == APPLY_PROJECTIONS_LUA and numkeys % 2 == 0
            keys = args[:numkeys]
            values = args[numkeys:]
            rows = [
                (
                    keys[index * 2],
                    keys[index * 2 + 1],
                    values[index * 3],
                    values[index * 3 + 1],
                )
                for index in range(numkeys // 2)
            ]
        applied = 0
        for key, version_key, value, version in rows:
            current_version = int(self.values.get(str(version_key), "-1"))
            if current_version > int(version):
                continue
            self.values[str(key)] = str(value)
            self.values[str(version_key)] = str(version)
            applied += 1
        return applied


async def _chunk_status(engine: Any, chunk_id: int) -> str:
    """查询指定 chunk 的当前状态。"""
    async with engine.connect() as connection:
        return str(
            (
                await connection.execute(
                    text("SELECT status FROM sms_chunk WHERE id=:id"),
                    {"id": chunk_id},
                )
            ).scalar_one()
        )


async def _seed_parent(
    engine: Any,
    *,
    app_id: int | None,
    limit: int,
    channel: str = "api",
    status: str = "submitting",
    phones: int = 4,
    explicit_batch_id: int | None = None,
) -> tuple[int, int, ChunkPayload]:
    """构造含在途预留与 usage_chunk_allocation 的父级 chunk。"""
    from app.tasks.send import ChunkPayload

    nonce = uuid4().hex
    batch_no = nonce
    custom_id = nonce
    async with engine.begin() as connection:
        reserved = (
            await reserve_in_flight_chunks(
                connection,
                app_id=app_id,
                estimated=1,
                limit=limit,
            )
            if app_id is not None
            else None
        )
        batch_id = int(
            (
                await connection.execute(
                    text(
                        """
                        INSERT INTO sms_batch(
                          batch_no,category,channel,app_id,dept,content,
                          display_content_enc,send_content_enc,status,total,
                          segments
                        ) VALUES(
                          :batch_no,'notice',:channel,:app_id,'平台部','[encrypted]',
                          :cipher,:cipher,'sending',:phones,1
                        ) RETURNING id
                        """
                    ),
                    {
                        "batch_no": batch_no,
                        "app_id": app_id,
                        "channel": channel,
                        "cipher": b"synthetic-ciphertext",
                        "phones": phones,
                    },
                )
            ).scalar_one()
        )
        if explicit_batch_id is not None:
            await connection.execute(
                text("UPDATE sms_batch SET id=:target WHERE id=:previous"),
                {"target": explicit_batch_id, "previous": batch_id},
            )
            batch_id = explicit_batch_id
        if reserved is not None and app_id is not None:
            await bind_in_flight_reservation(
                connection,
                reservation_id=reserved.id,
                generation=reserved.generation,
                batch_id=batch_id,
                app_id=app_id,
            )
        chunk_id = int(
            (
                await connection.execute(
                    text(
                        """
                        INSERT INTO sms_chunk(
                          batch_id,chunk_no,custom_id,phone_count,status
                        ) VALUES (
                          :batch_id,1,:custom_id,:phones,:status
                        ) RETURNING id
                        """
                    ),
                    {
                        "batch_id": batch_id,
                        "custom_id": custom_id,
                        "phones": phones,
                        "status": status,
                    },
                )
            ).scalar_one()
        )
        await connection.execute(
            text(
                """
                INSERT INTO usage_chunk_allocation (
                  chunk_id, batch_id, recipient_count, segment_count,
                  request_count, app_id
                ) VALUES (
                  :chunk_id, :batch_id, :phones, :phones, 1, :app_id
                )
                """
            ),
            {
                "chunk_id": chunk_id,
                "batch_id": batch_id,
                "phones": phones,
                "app_id": app_id,
            },
        )
        for index in range(phones):
            await connection.execute(
                text(
                    """
                    INSERT INTO sms_message(
                      batch_id,chunk_id,phone_enc,phone_hmac,phone_mask,key_version
                    ) VALUES (
                      :batch_id,:chunk_id,:phone_enc,:phone_hmac,:phone_mask,1
                    )
                    """
                ),
                {
                    "batch_id": batch_id,
                    "chunk_id": chunk_id,
                    "phone_enc": b"synthetic-phone",
                    "phone_hmac": f"{index:064x}",
                    "phone_mask": "138****0000",
                },
            )
        if reserved is not None:
            await materialize_in_flight_reservation(
                connection,
                batch_id=batch_id,
                actual_chunks=1,
                limit=limit,
            )
    payload = ChunkPayload(
        chunk_id=chunk_id,
        batch_id=batch_id,
        custom_id=custom_id,
        phones=tuple("1" * 11 for _ in range(phones)),
        content="",
        template_id="",
        sign_name="",
    )
    return reserved.id if reserved is not None else 0, chunk_id, payload


@pytest_asyncio.fixture
async def split_env() -> AsyncIterator[AsyncEngine]:
    """初始化带分区维护与审计上下文钩子的拆分/恢复测试引擎。"""
    database_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    engine = create_async_engine(database_url, hide_parameters=True)
    await prepare_partitioned_db(engine)
    sync_engine: Any = engine.sync_engine
    if not getattr(sync_engine, "_sms_inflight_audit_begin", False):
        event.listen(sync_engine, "begin", _set_audit_transaction_context)
        sync_engine._sms_inflight_audit_begin = True
    try:
        yield engine
    finally:
        if getattr(sync_engine, "_sms_inflight_audit_begin", False):
            event.remove(sync_engine, "begin", _set_audit_transaction_context)
            sync_engine._sms_inflight_audit_begin = False
        await engine.dispose()


async def seed_dispatch_batch(
    connection: Any,
    *,
    app_id: int,
    category: str,
    status: str,
    phones: list[str],
    reservation: bool,
) -> tuple[int, int, str]:
    """在既有事务连接中构造待下发批次、分片与加密号码明细。"""
    crypto = make_crypto(b"k")
    batch_no = uuid4().hex
    protected = [crypto.protect_phone(phone) for phone in phones]
    reservation_id = uuid4() if reservation else None
    if reservation_id is not None:
        await connection.execute(
            text(
                """
                INSERT INTO usage_reservation(
                  id,request_key,app_id,dept,category,usage_date,state,quota_cost
                ) VALUES(
                  :id,:key,:app_id,'平台部',:category,DATE '2026-10-27','committed',:cost
                )
                """
            ),
            {
                "id": reservation_id,
                "key": f"acceptance:{reservation_id}",
                "app_id": app_id,
                "category": category,
                "cost": len(phones),
            },
        )
        await connection.execute(
            text(
                """
                INSERT INTO usage_quota_entry(
                  reservation_id,dimension_kind,dimension_value,usage_date,
                  amount,projection_key,expires_at
                ) VALUES(
                  :id,'app',:app_id,DATE '2026-10-27',:amount,:projection_key,:expires
                )
                """
            ),
            {
                "id": reservation_id,
                "app_id": str(app_id),
                "amount": len(phones),
                "projection_key": f"quota:app:{reservation_id.hex}",
                "expires": datetime.now(UTC) + timedelta(days=1),
            },
        )
        await connection.execute(
            text(
                """
                INSERT INTO usage_projection(
                  dimension_key,kind,usage_date,window_key,value,expires_at
                ) VALUES(
                  :key,'quota',DATE '2026-10-27','20261027',:amount,:expires
                )
                """
            ),
            {
                "key": f"quota:app:{reservation_id.hex}",
                "amount": len(phones),
                "expires": datetime.now(UTC) + timedelta(days=1),
            },
        )
    batch_id = int(
        (
            await connection.execute(
                text(
                    """
                    INSERT INTO sms_batch(
                      batch_no,channel,app_id,dept,content,category,
                      display_content_enc,send_content_enc,status,total,
                      usage_reservation_id
                    ) VALUES(
                      :batch_no,'api',:app_id,'平台部','[encrypted]',:category,
                      :content,:content,'sending',:total,:reservation_id
                    ) RETURNING id
                    """
                ),
                {
                    "batch_no": batch_no,
                    "app_id": app_id,
                    "category": category,
                    "content": b"cipher-content",
                    "total": len(phones),
                    "reservation_id": reservation_id,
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
                      batch_id,chunk_no,custom_id,phone_count,status
                    ) VALUES(:batch_id,1,:custom_id,:total,:status)
                    RETURNING id
                    """
                ),
                {
                    "batch_id": batch_id,
                    "custom_id": uuid4().hex,
                    "total": len(phones),
                    "status": status,
                },
            )
        ).scalar_one()
    )
    for item in protected:
        await connection.execute(
            text(
                """
                INSERT INTO sms_message(
                  batch_id,chunk_id,phone_enc,phone_hmac,phone_mask,key_version,status
                ) VALUES(
                  :batch_id,:chunk_id,:phone_enc,:phone_hmac,:phone_mask,:key_version,'pending'
                )
                """
            ),
            {
                "batch_id": batch_id,
                "chunk_id": chunk_id,
                "phone_enc": item.phone_enc,
                "phone_hmac": item.phone_hmac,
                "phone_mask": item.phone_mask,
                "key_version": item.key_version,
            },
        )
    return batch_id, chunk_id, batch_no
