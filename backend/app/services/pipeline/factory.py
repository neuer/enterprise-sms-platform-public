"""发送受理流水线的标准依赖组装入口。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.runtime_resources import redis_client
from app.services.app_ratelimit import ApplicationRateLimiter
from app.services.crypto import CryptoService
from app.services.idempotency import IdempotencyCoordinator
from app.services.pipeline.contracts import PipelineConfig
from app.services.send_admission import resolve_send_admission_guard
from app.services.sign import SignResolver
from app.services.sign_repository import SqlSignRepository
from app.services.usage_ledger import UsageLedgerService
from app.settings import Settings, get_settings

if TYPE_CHECKING:
    from app.services.pipeline import SendPipeline


async def build_send_pipeline(
    *,
    dept: str,
    include_acceptance_limiter: bool = False,
    settings: Settings | None = None,
) -> SendPipeline:
    """按部门加载运行配置并组装完整的同步发送受理流水线。"""
    from app.services.pipeline import SendPipeline
    from app.services.pipeline_repository import SqlPipelineStore, SqlTemplateRenderer
    from app.services.queue import CeleryQueuePublisher

    explicit_settings = settings
    settings = settings or get_settings()
    store = SqlPipelineStore(settings)
    config = await store.load_config(dept)
    redis = redis_client(settings.redis_control_url)
    crypto = CryptoService.from_settings(settings)
    return SendPipeline(
        store=store,
        idempotency=IdempotencyCoordinator(redis, store),
        crypto=crypto,
        publisher=CeleryQueuePublisher(),
        templates=SqlTemplateRenderer(settings),
        signs=SignResolver(SqlSignRepository(settings)),
        acceptance_limiter=(
            ApplicationRateLimiter(redis) if include_acceptance_limiter else None
        ),
        usage_ledger=UsageLedgerService(redis, settings),
        admission_guard=resolve_send_admission_guard(explicit_settings),
        config=PipelineConfig.from_mapping(config),
    )
