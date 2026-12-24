"""复用 v1 的模板、签名、频控与计费步骤。最终提交只走受保护的桥接事务。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from typing import ClassVar, Never
from uuid import UUID

from sqlalchemy.exc import DBAPIError

from app.core.apikey import ApiAppContext
from app.core.auth.accounts import ApplicationPrincipal
from app.core.auth.notify import notify_pool
from app.core.runtime_resources import redis_client
from app.notify.bridge import Bridge, Disposition
from app.services.app_ratelimit import ApplicationRateLimiter, ApplicationRateLimitExceeded
from app.services.crypto import get_crypto_service
from app.services.idempotency import IdempotencyConflict, IdempotencyCoordinator, IdempotencyScope
from app.services.notify.sms_material import Rendered
from app.services.pipeline import SendPipeline
from app.services.pipeline.acceptance import _Acceptance
from app.services.pipeline.contracts import (
    AcceptCommitConflict,
    AcceptCommitUnknown,
    AllFiltered,
    BatchCommand,
    InFlightLimitExceeded,
    PipelineConfig,
    QuotaExemptionExpired,
    SendRequest,
    SensitiveWord,
    StoredBatch,
)
from app.services.pipeline_repository import SqlPipelineStore, SqlTemplateRenderer
from app.services.queue import CeleryQueuePublisher
from app.services.quota import QuotaExceeded
from app.services.send_admission import resolve_send_admission_guard
from app.services.sign import SignResolver
from app.services.sign_repository import SqlSignRepository
from app.services.usage_ledger import UsageLedgerService, UsageReservation
from app.settings import Settings


class _Store(SqlPipelineStore):
    _db_component: ClassVar[str | None] = "notify-accept"

    def __init__(self, settings: Settings, ref: Bridge) -> None:
        super().__init__(settings)
        self.ref = ref

    async def save(self, command: BatchCommand) -> StoredBatch:
        """保留 v1 命令组装，但不允许走原生存储路径。"""
        return await self.save_bridge(command, self.ref)


class _Templates(SqlTemplateRenderer):
    _db_component: ClassVar[str | None] = "notify-accept"


class _Signs(SqlSignRepository):
    _db_component: ClassVar[str | None] = "notify-accept"


class BridgeLedger(UsageLedgerService):
    _db_component: ClassVar[str | None] = "notify-accept"

    def __init__(self, settings: Settings, ref: Bridge) -> None:
        super().__init__(redis_client(settings.redis_control_url), settings)
        self.ref = ref

    async def start_reservation(
        self,
        *,
        request_key: str,
        app_id: int,
        dept: str,
        category: str,
        now: datetime | None = None,
        subject_kind: str = "api_app",
        bridge: Bridge | None = None,
    ) -> UsageReservation:
        """重用上海自然日与预留键计算，绑定当前短信租约。"""
        if bridge is not None:
            raise ValueError("unexpected lease override")
        return await super().start_reservation(
            request_key=request_key,
            app_id=app_id,
            dept=dept,
            category=category,
            now=now,
            subject_kind=subject_kind,
            bridge=self.ref,
        )

    async def request_unlinked_release(
        self, reservation_id: UUID, *, event_id: str, bridge: Bridge | None = None
    ) -> bool:
        """用原租约锁住独立预留的释放动作。旧进程不可退款给新租约。"""
        if bridge is not None:
            raise ValueError("unexpected lease override")
        return await super().request_unlinked_release(
            reservation_id, event_id=event_id, bridge=self.ref
        )


class BridgePipeline(SendPipeline):
    async def _recover_failed_save(
        self, acceptance: _Acceptance, command: BatchCommand, original: Exception
    ) -> Never:
        """原映射复核已在 save_bridge 内完成。未知结果与冲突均保留占用。"""
        if not isinstance(
            original, (AcceptCommitUnknown, AcceptCommitConflict, IdempotencyConflict)
        ):
            acceptance.allow_unbound_release = True
        raise original

    async def _arbitrate_cancelled_save(
        self, acceptance: _Acceptance, command: BatchCommand
    ) -> None:
        """提交时被取消必须保留占用，下一任仅可锁后核对。"""
        acceptance.allow_unbound_release = False

    @classmethod
    async def make(
        cls, app: ApiAppContext, ref: Bridge, settings: Settings, ledger: BridgeLedger
    ) -> BridgePipeline:
        store = _Store(settings, ref)
        redis = redis_client(settings.redis_control_url)
        return cls(
            store=store,
            idempotency=IdempotencyCoordinator(redis, store),
            crypto=get_crypto_service(),
            publisher=CeleryQueuePublisher(),
            templates=_Templates(settings, get_crypto_service()),
            signs=SignResolver(_Signs(settings)),
            acceptance_limiter=ApplicationRateLimiter(redis),
            usage_ledger=ledger,
            admission_guard=resolve_send_admission_guard(settings),
            config=PipelineConfig.from_mapping(await store.load_config(app.dept)),
        )

    async def run(
        self,
        ref: Bridge,
        app: ApiAppContext,
        request: SendRequest,
        rendered: Rendered,
        version: int | None,
    ) -> Disposition:
        """独立预占后依次筛查、预留、登记费用并在一个事务写入原生批次。"""
        version = version or self.crypto.active_version
        policy = self.resolve_policy(app, request)
        fp = self._request_hash(request, app, policy, key_version=version)
        subject = _Acceptance(
            app,
            request,
            None,
            None,
            None,
            None,
            IdempotencyScope("notify_bridge", str(app.app_id)),
            fp,
            version,
        )
        try:
            async with notify_pool("accept").begin() as db:
                if await ref.prepare(db, fp, version) != ref.biz:
                    return "release"
        except DBAPIError as err:
            if getattr(err.orig, "sqlstate", None) == "P6005":
                return "quota"
            raise
        await self._validate_acceptance(subject)
        await self._consume_request_limit(app, request)
        policy, original, sign = await self._prepare_acceptance(subject)
        # 旧开关只影响临时对象。绝不把这个对象传给存储。
        prepared = rendered.prepared
        if (
            sign != rendered.sign
            or original.send_content != prepared.send_content
            or original.segments != prepared.segments
        ):
            return "post_check"
        subject.inflight = await self._enforce_in_flight(app, request, recipient_count=1)
        try:
            try:
                filtered = await self._screen_recipients(subject, policy, prepared)
            except AllFiltered:
                return "blacklist"
            window = await self._start_usage_reservation(subject)
            try:
                accepted = await self._apply_frequency(subject, filtered, window)
            except AllFiltered:
                return "frequency"
            hold = await self._reserve_quota(subject, prepared, accepted, window)
            await self._persist_batch(subject, prepared, sign, filtered, accepted, hold)
            return "save"
        finally:
            if subject.allow_unbound_release:
                await asyncio.shield(self._cleanup_acceptance(subject))


async def deliver_sms(
    settings: Settings,
    ref: Bridge,
    app: ApiAppContext,
    phone: str,
    rendered: Rendered,
    template: int,
    category: str,
    version: int | None,
    ledger: BridgeLedger,
) -> Disposition:
    """短信仅使用模板形式的内部请求，不接受外部正文或伪造身份。"""
    request = SendRequest(
        category=category,
        mobiles=(phone,),
        template_id=template,
        template_params=rendered.params,
        sign_name=rendered.sign,
        biz_id=ref.biz,
        actor=ApplicationPrincipal(app.app_id, app.name, app.dept),
    )
    pipe = await BridgePipeline.make(
        app, replace(ref, template_stamp=rendered.stamp), settings, ledger
    )
    try:
        return await pipe.run(ref, app, request, rendered, version)
    except (QuotaExceeded, QuotaExemptionExpired):
        return "quota"
    except (ApplicationRateLimitExceeded, InFlightLimitExceeded):
        return "release"
    except SensitiveWord:
        return "post_check"
    except ValueError:
        return "post_check"
