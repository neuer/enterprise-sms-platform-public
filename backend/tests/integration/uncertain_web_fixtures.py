"""未知结果人工处置、Web 重发与补发共享的 PostgreSQL + Redis 集成测试夹具。"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
import pytest_asyncio
from redis.asyncio import Redis
from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.auth.accounts import SecurityPrincipal
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.core.runtime_resources import _set_audit_transaction_context
from app.services.crypto import CryptoService, EncryptionContext
from app.services.idempotency import IdempotencyCoordinator
from app.services.pipeline import PipelineConfig, SendPipeline
from app.services.pipeline_repository import SqlPipelineStore
from app.services.uncertain_resolution import UncertainResolutionService
from app.services.usage_ledger import UsageLedgerService
from app.services.usage_subject import SYSTEM_UNCERTAIN_RESEND_APP_NAME
from app.settings import get_settings
from tests.integration.audit_fixtures import _create_admin
from tests.integration.pipeline_postgres_fixtures import (
    BoundLedger,
    NoDisposeEngine,
    ProjectionRedis,
    prepare_partitioned_db,
)
from tests.support.crypto_fixtures import make_crypto

UNCERTAIN_WEB_POSTGRES_MARK = pytest.mark.skipif(
    "OUTBOX_POSTGRES_DSN" not in os.environ or "AUTH_GUARD_REDIS_URL" not in os.environ,
    reason="requires isolated migrated PostgreSQL and Redis 7",
)

_NoDisposeEngine = NoDisposeEngine
_prepare_db = prepare_partitioned_db


def _phone(nonce: str, seed: int) -> str:
    return f"138{(int(nonce[:8], 16) + seed) % 10**8:08d}"


class EngineBoundStore(SqlPipelineStore):
    """绑定本地 AsyncEngine 并挂载事务审计上下文钩子的流水线存储。"""

    def __init__(self, engine: Any, settings: Any) -> None:
        super().__init__(settings=settings, crypto=make_crypto(b"v"))
        self._bound_engine = engine
        sync_engine: Any = engine.sync_engine
        if not getattr(sync_engine, "_sms_uncertain_audit_begin", False):
            event.listen(sync_engine, "begin", _set_audit_transaction_context)
            sync_engine._sms_uncertain_audit_begin = True

    def _engine(self) -> Any:
        return self._bound_engine


class ResendEngineBoundStore(EngineBoundStore):
    """屏蔽黑名单与敏感词查询的 Web 重发测试流水线存储。"""

    async def blacklisted(self, phone_hmacs: set[str]) -> set[str]:
        del phone_hmacs
        return set()

    async def sensitive_hits(self, content: str) -> list[str]:
        del content
        return []


class PolicyStore(EngineBoundStore):
    """支持黑名单与敏感词开关注入的策略流水线存储。"""

    def __init__(self, engine: Any, settings: Any) -> None:
        super().__init__(engine, settings)
        self.blocked: set[str] = set()
        self.sensitive = False

    async def blacklisted(self, phone_hmacs: set[str]) -> set[str]:
        return self.blocked & phone_hmacs

    async def sensitive_hits(self, content: str) -> list[str]:
        del content
        return ["违禁"] if self.sensitive else []


class EngineBoundLedger(UsageLedgerService):
    """绑定测试 AsyncEngine 的实时 Redis 账本服务。"""

    def __init__(self, engine: Any, redis: Any, settings: Any) -> None:
        super().__init__(redis, settings)
        self._bound_engine = engine

    def _engine(self) -> Any:
        return self._bound_engine


class EngineBoundResolution(UncertainResolutionService):
    """绑定不销毁测试池的未知结果人工处置服务。"""

    def __init__(self, engine: Any, crypto: CryptoService) -> None:
        super().__init__(crypto)
        self._bound_engine = NoDisposeEngine(engine)

    def _engine(self) -> Any:
        return self._bound_engine


class BoundResolution(UncertainResolutionService):
    """使用占位 settings 并绑定测试池的未知结果人工处置服务。"""

    def __init__(self, crypto: CryptoService, engine: Any) -> None:
        super().__init__(crypto, settings=cast(Any, SimpleNamespace(database_url="unused")))
        self._bound_engine = NoDisposeEngine(engine)

    def _engine(self) -> Any:
        return self._bound_engine


class FakePublisher:
    """记录批次入队事件的内存发布器。"""

    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    async def enqueue(self, batch_no: str, queue: str) -> None:
        self.events.append((batch_no, queue))


def _resend_pipeline(
    store: ResendEngineBoundStore,
    ledger: BoundLedger,
    crypto: CryptoService,
    redis: Redis,
) -> SendPipeline:
    return SendPipeline(
        store=store,
        idempotency=IdempotencyCoordinator(cast(Any, redis), store),
        crypto=crypto,
        publisher=FakePublisher(),
        usage_ledger=ledger,
        config=PipelineConfig(dept_daily_quota=0),
    )


def _pipeline(
    store: SqlPipelineStore,
    ledger: UsageLedgerService,
    redis: Any,
    *,
    admission: Any = None,
    frequency: Any | None = None,
) -> SendPipeline:
    del frequency
    return SendPipeline(
        store=store,
        idempotency=IdempotencyCoordinator(redis, store),
        crypto=make_crypto(b"v"),
        publisher=FakePublisher(),
        usage_ledger=ledger,
        admission_guard=admission,
        config=PipelineConfig(),
    )


@pytest_asyncio.fixture
async def resend_env() -> AsyncIterator[Any]:
    """构造 Web 重发与补发共用的隔离数据库和 Redis 流水线环境。"""
    database_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    engine = create_async_engine(database_url, hide_parameters=True)
    await prepare_partitioned_db(engine)
    settings = cast(
        Any,
        SimpleNamespace(
            database_url=database_url,
            redis_control_url=os.environ["AUTH_GUARD_REDIS_URL"],
            vendor_mock=True,
        ),
    )
    store = ResendEngineBoundStore(engine, settings)
    ledger = BoundLedger(ProjectionRedis(), settings, engine)
    crypto = make_crypto(b"v")
    redis = Redis.from_url(os.environ["AUTH_GUARD_REDIS_URL"], decode_responses=True)
    try:
        yield SimpleNamespace(
            engine=engine,
            store=store,
            ledger=ledger,
            crypto=crypto,
            pipeline=_resend_pipeline(store, ledger, crypto, redis),
            settings=settings,
        )
    finally:
        sync_engine: Any = engine.sync_engine
        if getattr(sync_engine, "_sms_uncertain_audit_begin", False):
            event.remove(sync_engine, "begin", _set_audit_transaction_context)
            sync_engine._sms_uncertain_audit_begin = False
        await redis.aclose()
        await engine.dispose()


async def _system_app_id(engine: Any) -> int:
    async with engine.connect() as connection:
        value = await connection.scalar(
            text(
                """
                SELECT id FROM app
                WHERE name=:name AND usage_subject_kind='system_effect'
                """
            ),
            {"name": SYSTEM_UNCERTAIN_RESEND_APP_NAME},
        )
    if value is None:
        raise AssertionError("system-uncertain-resend app missing")
    app_id = int(value)
    if app_id < 1:
        raise AssertionError("system-uncertain-resend app_id must be positive")
    return app_id


async def _insert_unknown(
    engine: Any,
    crypto: CryptoService,
    *,
    channel: str,
    dept: str,
    app_id: int | None,
    phone: str,
    category: str = "notice",
    content: str = "人工重发通知",
) -> tuple[int, int]:
    """插入处于 completed_unknown / unknown_terminal 终态的待处置源批次与分片。"""
    batch_no = uuid4().hex
    custom_id = uuid4().hex
    display = crypto.encrypt_bound_packed_text(
        content,
        EncryptionContext(
            domain="sms-display-content",
            table="sms_batch",
            column="display_content_enc",
            object_id=batch_no,
        ),
    )
    send = crypto.encrypt_bound_packed_text(
        content,
        EncryptionContext(
            domain="sms-content",
            table="sms_batch",
            column="send_content_enc",
            object_id=batch_no,
        ),
    )
    protected = crypto.protect_phone(phone)
    async with engine.begin() as connection:
        batch_id = int(
            (
                await connection.execute(
                    text(
                        """
                        INSERT INTO sms_batch(
                          batch_no,category,channel,app_id,creator,dept,content,
                          display_content_enc,send_content_enc,segments,quota_cost,
                          status,total,unknown_cnt
                        ) VALUES(
                          :batch_no,:category,:channel,:app_id,'integration',:dept,
                          '[encrypted]',:display,:send,1,1,'completed_unknown',1,1
                        ) RETURNING id
                        """
                    ),
                    {
                        "batch_no": batch_no,
                        "category": category,
                        "channel": channel,
                        "app_id": app_id,
                        "dept": dept,
                        "display": display,
                        "send": send,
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
                          batch_id,chunk_no,custom_id,phone_count,status,
                          unknown_terminal_at
                        ) VALUES(
                          :batch_id,1,:custom_id,1,'unknown_terminal',now()
                        ) RETURNING id
                        """
                    ),
                    {"batch_id": batch_id, "custom_id": custom_id},
                )
            ).scalar_one()
        )
        await connection.execute(
            text(
                """
                INSERT INTO sms_message(
                  batch_id,chunk_id,phone_enc,phone_hmac,phone_mask,key_version,status
                ) VALUES(
                  :batch_id,:chunk_id,:enc,:hmac,:mask,:version,'unknown'
                )
                """
            ),
            {
                "batch_id": batch_id,
                "chunk_id": chunk_id,
                "enc": protected.phone_enc,
                "hmac": protected.phone_hmac,
                "mask": protected.phone_mask,
                "version": protected.key_version,
            },
        )
    return batch_id, chunk_id


async def _approve(
    service: UncertainResolutionService,
    chunk_id: int,
    proposer: SecurityPrincipal,
    confirmer: SecurityPrincipal,
) -> int:
    """完成未知分片 resend_new_batch 的双人提议与确认。"""
    proposed = await service.propose(chunk_id, "resend_new_batch", proposer)
    confirmed = await service.confirm(proposed.id, confirmer)
    assert confirmed.source_dept not in {None, "", "web"} or confirmed.source_channel == "web"
    return confirmed.id


@pytest_asyncio.fixture
async def env() -> AsyncIterator[Any]:
    """构造带双合成管理员与系统重发主体的未知处置完整测试环境。"""
    database_url = make_url(os.environ["OUTBOX_POSTGRES_DSN"])
    engine = create_async_engine(database_url, hide_parameters=True)
    await prepare_partitioned_db(engine)
    redis = Redis.from_url(os.environ["AUTH_GUARD_REDIS_URL"], decode_responses=True)
    settings = cast(
        Any,
        SimpleNamespace(
            database_url=database_url,
            redis_control_url=os.environ["AUTH_GUARD_REDIS_URL"],
            vendor_mock=True,
        ),
    )
    store = PolicyStore(engine, settings)
    ledger = EngineBoundLedger(engine, redis, settings)
    crypto = make_crypto(b"v")
    service = EngineBoundResolution(engine, crypto)
    nonce = uuid4().hex
    proposer = await _create_admin(engine, f"u633a{nonce[:8]}")
    confirmer = await _create_admin(engine, f"u633b{nonce[:8]}")
    system_app_id = await _system_app_id(engine)
    try:
        yield SimpleNamespace(
            engine=engine,
            redis=redis,
            settings=settings,
            store=store,
            ledger=ledger,
            service=service,
            proposer=proposer,
            confirmer=confirmer,
            system_app_id=system_app_id,
            nonce=nonce,
        )
    finally:
        sync_engine: Any = engine.sync_engine
        if getattr(sync_engine, "_sms_uncertain_audit_begin", False):
            event.remove(sync_engine, "begin", _set_audit_transaction_context)
            sync_engine._sms_uncertain_audit_begin = False
        await redis.aclose()
        await engine.dispose()


async def _send_runtime(env: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """只在官方一次性库创建 sms_send 合成登录并绑定 realtime 系统审计密钥。"""
    password = uuid4().hex
    key = bytes.fromhex("35" * 32)
    async with env.engine.begin() as connection:
        await connection.execute(
            text(f"ALTER ROLE sms_send WITH LOGIN PASSWORD '{password}'")
        )
        await connection.execute(
            text(
                "INSERT INTO audit_context_signing_key(key_kind,key_material,updated_at) "
                "VALUES ('system:realtime',:key,now()) ON CONFLICT (key_kind) DO UPDATE "
                "SET key_material=EXCLUDED.key_material,updated_at=now()"
            ),
            {"key": key},
        )
    settings = get_settings().model_copy(update={"audit_producer_domain": "realtime"})
    monkeypatch.setattr("app.settings.get_settings", lambda: settings)
    key_reads: list[str] = []

    def read_key(name: str) -> bytes:
        key_reads.append(name)
        assert name == "audit_system_realtime_context_key"
        return key

    monkeypatch.setattr("app.core.runtime_resources._audit_context_key", read_key)
    url = env.settings.database_url.set(username="sms_send", password=password)
    engine = create_async_engine(url, hide_parameters=True)
    store_settings = SimpleNamespace(
        database_url=url,
        redis_control_url=env.settings.redis_control_url,
        vendor_mock=True,
    )
    store = PolicyStore(engine, store_settings)
    ledger = EngineBoundLedger(engine, env.redis, store_settings)
    return SimpleNamespace(
        engine=engine,
        service=EngineBoundResolution(engine, make_crypto(b"v")),
        pipeline=_pipeline(store, ledger, env.redis),
        key_reads=key_reads,
    )


async def _apply_as_send(
    runtime: Any,
    resolution_id: int,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    """模拟无人类请求上下文的 Outbox worker 应用未知处置副作用。"""

    async def pipeline(
        *,
        dept: str,
        include_acceptance_limiter: bool = False,
        settings: object = None,
    ) -> SendPipeline:
        del dept, include_acceptance_limiter, settings
        return cast(SendPipeline, runtime.pipeline)

    monkeypatch.setattr("app.services.pipeline.factory.build_send_pipeline", pipeline)
    with audit_principal_scope(), correlation_scope(uuid4()):
        return await runtime.service.apply_effect(resolution_id)
