"""发送受理流水线的 PostgreSQL 事实源与模板读取。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.core.auth.accounts import ActorPrincipal, UncertainEffectPrincipal
from app.core.runtime_resources import (
    ManagedAsyncEngine,
    database_engine,
    redis_client,
)
from app.services.blacklist import RedisBlacklistCache
from app.services.blacklist_repository import SqlBlacklistRepository
from app.services.content_protection import decrypt_template_content
from app.services.crypto import CryptoService
from app.services.idempotency import (
    IdempotencyClaimRow,
    IdempotencyFingerprint,
    IdempotencyScope,
)
from app.services.idempotency_claim_sql import (
    RELEASE_IDEMPOTENCY_CLAIM_SQL,
    RENEW_IDEMPOTENCY_CLAIM_SQL,
    RESERVE_IDEMPOTENCY_CLAIM_SQL,
)
from app.services.idempotency_lifecycle import (
    CLAIM_RESULT_SQL,
    claim_row_from_mapping,
    reclaim_completed_result,
    require_completed_result,
)
from app.services.idempotency_lifecycle import (
    IDEMPOTENCY_LIVE_SQL as IDEMPOTENCY_LIVE_SQL,
)
from app.services.outbox_repository import enqueue_outbox as enqueue_outbox
from app.services.pipeline import BatchCommand, BatchResponse, StoredBatch
from app.services.pipeline_repository_insert import insert_pipeline_batch
from app.services.pipeline_sensitive_audit import audit_sensitive_hit
from app.services.runtime_policy import CONFIG_SPECS
from app.services.sensitive import SENSITIVE_WORD_REVISION_KEY, sensitive_word_index
from app.services.template import render_template
from app.services.usage_ledger import shanghai_day
from app.settings import Settings, get_settings

if TYPE_CHECKING:
    from app.services.send_inflight import AcceptCommitResolution, InFlightReservation

PIPELINE_CONFIG_KEYS = tuple(sorted(set(CONFIG_SPECS) | {"vendor_batch_size"}))


class SqlPipelineStore:
    """在同一事务创建批次、消息三列、幂等记录与无 PII 审计。"""

    def __init__(
        self,
        settings: Settings | None = None,
        crypto: CryptoService | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.crypto = crypto

    def _engine(self) -> ManagedAsyncEngine:
        return database_engine(self.settings.database_url)

    async def load_config(self, dept: str) -> dict[str, str]:
        """每次读取策略所需键与当前部门配额，不跨请求缓存配置或凭据。"""

        async with self._engine().connect() as connection:
            config_result = await connection.execute(
                text("SELECT key, value FROM sys_config WHERE key=ANY(CAST(:keys AS text[]))"),
                {"keys": PIPELINE_CONFIG_KEYS},
            )
            config = {str(row["key"]): str(row["value"]) for row in config_result.mappings()}
            quota_result = await connection.execute(
                text("SELECT daily_quota FROM dept_quota WHERE dept=:dept"),
                {"dept": dept},
            )
            config["dept_daily_quota"] = str(quota_result.scalar_one_or_none() or 0)
            return config

    async def read_dept_quota_usage(self, dept: str, *, now: datetime | None = None) -> int:
        """读取部门当日配额投影绝对值；usage_projection 与事实同事务一致，无行即零。

        只读路径，供发送预检展示配额摘要；发送入口的配额判定仍以
        usage_ledger 串行事实为准，二者不得互相替代。
        """

        date_key, _, _ = shanghai_day(now or datetime.now(UTC))
        async with self._engine().connect() as connection:
            value = await connection.scalar(
                text(
                    """
                    SELECT value FROM usage_projection
                    WHERE dimension_key=:key AND expires_at>now()
                    """
                ),
                {"key": f"quota:dept:{dept}:{date_key}"},
            )
            return int(value or 0)

    async def response_for(self, batch_no: str) -> BatchResponse:
        async with self._engine().connect() as connection:
            result = await connection.execute(
                text(
                    """
                        SELECT b.batch_no, b.total, b.removed_duplicate,
                               b.removed_blacklist, b.removed_freq, b.segments,
                               b.quota_cost, b.status, b.deferred_reason,
                               b.scheduled_at, i.expires_at
                        FROM sms_batch b
                        LEFT JOIN idempotency_record i ON i.batch_id=b.id
                        WHERE b.batch_no=:batch_no
                        """
                ),
                {"batch_no": batch_no},
            )
            row = result.mappings().one()
            return BatchResponse(
                batch_no=str(row["batch_no"]).strip(),
                idempotent=True,
                accepted=int(row["total"]),
                removed_duplicate=int(row["removed_duplicate"]),
                removed_blacklist=int(row["removed_blacklist"]),
                removed_freq_limit=int(row["removed_freq"]),
                est_segments=int(row["segments"]),
                quota_cost=int(row["quota_cost"]),
                status=str(row["status"]),
                deferred_reason=(
                    str(row["deferred_reason"]) if row["deferred_reason"] is not None else None
                ),
                scheduled_at=row["scheduled_at"],
                idempotency_expires_at=row.get("expires_at"),
            )

    async def reserve_in_flight_chunks(
        self,
        app_id: int,
        estimated: int,
        limit: int,
    ) -> InFlightReservation:
        if estimated < 1 or limit < 1:
            raise ValueError("in-flight reservation bounds invalid")
        from app.services.send_inflight import (
            InFlightInvariantViolation,
            conservation_error,
            mark_conservation_blocked,
            reserve_in_flight_chunks,
        )

        try:
            async with self._engine().begin() as connection:
                return await reserve_in_flight_chunks(
                    connection,
                    app_id=app_id,
                    estimated=estimated,
                    limit=limit,
                )
        except InFlightInvariantViolation:
            async with self._engine().begin() as connection:
                await mark_conservation_blocked(connection, app_id)
            raise
        except IntegrityError as exc:
            if not conservation_error(exc):
                raise
            async with self._engine().begin() as connection:
                await mark_conservation_blocked(connection, app_id)
            raise InFlightInvariantViolation("reserve") from exc

    async def release_in_flight_reservation(
        self,
        reservation_id: int,
        generation: int,
        reason: str,
        app_id: int | None = None,
    ) -> bool:
        from app.services.send_inflight import (
            InFlightInvariantViolation,
            conservation_error,
            mark_conservation_blocked,
            release_in_flight_reservation,
        )

        try:
            async with self._engine().begin() as connection:
                return await release_in_flight_reservation(
                    connection,
                    reservation_id=reservation_id,
                    generation=generation,
                    reason=reason,
                    app_id=app_id,
                )
        except (InFlightInvariantViolation, IntegrityError) as exc:
            if isinstance(exc, IntegrityError) and not conservation_error(exc):
                raise
            if app_id is not None:
                async with self._engine().begin() as connection:
                    await mark_conservation_blocked(connection, app_id)
            if isinstance(exc, InFlightInvariantViolation):
                raise
            raise InFlightInvariantViolation("release") from exc

    async def release_unbound_acceptance_reservation(
        self,
        reservation_id: int,
        generation: int,
        app_id: int,
    ) -> bool:
        from app.services.send_inflight import (
            InFlightInvariantViolation,
            conservation_error,
            mark_conservation_blocked,
            release_unbound_acceptance_reservation,
        )

        try:
            async with self._engine().begin() as connection:
                return await release_unbound_acceptance_reservation(
                    connection,
                    reservation_id=reservation_id,
                    generation=generation,
                    app_id=app_id,
                )
        except (InFlightInvariantViolation, IntegrityError) as exc:
            if isinstance(exc, IntegrityError) and not conservation_error(exc):
                raise
            async with self._engine().begin() as connection:
                await mark_conservation_blocked(connection, app_id)
            if isinstance(exc, InFlightInvariantViolation):
                raise
            raise InFlightInvariantViolation("release") from exc

    async def resolve_ambiguous_acceptance_commit(
        self,
        *,
        reservation_id: int,
        generation: int,
        app_id: int,
        scope_kind: str,
        scope_id: str,
        biz_id: str,
        request_hash: str,
    ) -> AcceptCommitResolution:
        from app.services.send_inflight import resolve_ambiguous_acceptance_commit

        try:
            async with self._engine().begin() as connection:
                return await resolve_ambiguous_acceptance_commit(
                    connection,
                    reservation_id=reservation_id,
                    generation=generation,
                    app_id=app_id,
                    scope_kind=scope_kind,
                    scope_id=scope_id,
                    biz_id=biz_id,
                    request_hash=request_hash,
                )
        except (SQLAlchemyError, OSError, TimeoutError, RuntimeError, ValueError):
            from app.services.send_inflight import AcceptCommitResolution

            return AcceptCommitResolution("UNKNOWN")

    async def blacklisted(self, phone_hmacs: set[str]) -> set[str]:
        if not phone_hmacs:
            return set()
        repository = SqlBlacklistRepository(self.settings)
        return await RedisBlacklistCache(redis_client(self.settings.redis_control_url)).matches(
            phone_hmacs,
            repository.all_hmacs,
        )

    async def sensitive_hits(self, content: str) -> list[str]:
        return await sensitive_word_index.match(
            content,
            self._sensitive_words,
            self._sensitive_word_revision,
        )

    async def _sensitive_word_revision(self) -> int:
        async with self._engine().connect() as connection:
            result = await connection.execute(
                text("SELECT value FROM sys_config WHERE key=:key"),
                {"key": SENSITIVE_WORD_REVISION_KEY},
            )
            value = result.scalar_one_or_none()
            return int(value) if value is not None else 0

    async def _sensitive_words(self) -> list[str]:
        async with self._engine().connect() as connection:
            result = await connection.execute(text("SELECT word FROM sensitive_word"))
            return [str(value) for value in result.scalars()]

    async def audit_sensitive_hit(self, principal: ActorPrincipal, hit_count: int) -> None:
        """沿真实认证主体记录命中数量；受控重发额外核对双人决议与来源。"""

        async with self._engine().begin() as connection:
            await audit_sensitive_hit(connection, principal, hit_count)

    async def reserve_idempotency_claim(
        self,
        scope: IdempotencyScope,
        biz_id: str,
        *,
        token: str,
        fingerprint: str,
        ttl_s: int,
    ) -> int | None:
        """占用 Claim；完成态仅在同事务证明结果已退役后推进代次。"""

        async with self._engine().begin() as connection:
            await connection.execute(text("SET LOCAL lock_timeout='1s'"))
            await connection.execute(text("SET LOCAL statement_timeout='5s'"))
            params = {
                "scope_kind": scope.kind,
                "scope_id": scope.id,
                "biz_id": biz_id,
                "token": token,
                "fingerprint": fingerprint,
                "ttl_s": ttl_s,
            }
            previous = (
                (
                    await connection.execute(
                        text("""
                SELECT state,batch_id FROM idempotency_claim
                WHERE scope_kind=:scope_kind AND scope_id=:scope_id AND biz_id=:biz_id
            """),
                        params,
                    )
                )
                .mappings()
                .one_or_none()
            )
            if previous is not None and previous["state"] == "completed":
                return await reclaim_completed_result(connection, params, previous["batch_id"])

            row = (
                await connection.execute(
                    text(RESERVE_IDEMPOTENCY_CLAIM_SQL),
                    {
                        "scope_kind": scope.kind,
                        "scope_id": scope.id,
                        "biz_id": biz_id,
                        "token": token,
                        "fingerprint": fingerprint,
                        "ttl_s": ttl_s,
                    },
                )
            ).scalar_one_or_none()
        return int(row) if row is not None else None

    async def renew_idempotency_claim(
        self,
        scope: IdempotencyScope,
        biz_id: str,
        *,
        token: str,
        fingerprint: str,
        generation: int,
        ttl_s: int,
        clock_margin_s: int = 1,
    ) -> bool:
        """权威续租；旧 generation/token 不得改写新 owner。"""

        async with self._engine().begin() as connection:
            row = (
                await connection.execute(
                    text(RENEW_IDEMPOTENCY_CLAIM_SQL),
                    {
                        "scope_kind": scope.kind,
                        "scope_id": scope.id,
                        "biz_id": biz_id,
                        "token": token,
                        "fingerprint": fingerprint,
                        "generation": generation,
                        "ttl_s": ttl_s,
                        "margin_s": clock_margin_s,
                    },
                )
            ).scalar_one_or_none()
        return row is not None

    async def release_idempotency_claim(
        self,
        scope: IdempotencyScope,
        biz_id: str,
        *,
        token: str,
        generation: int,
        reason: str = "abandoned",
    ) -> bool:
        """仅释放仍 active 且未绑定批次的 Claim。"""

        async with self._engine().begin() as connection:
            row = (
                await connection.execute(
                    text(RELEASE_IDEMPOTENCY_CLAIM_SQL),
                    {
                        "scope_kind": scope.kind,
                        "scope_id": scope.id,
                        "biz_id": biz_id,
                        "token": token,
                        "generation": generation,
                        "reason": reason[:32],
                    },
                )
            ).scalar_one_or_none()
        return row is not None

    async def load_idempotency_claim(
        self,
        scope: IdempotencyScope,
        biz_id: str,
    ) -> IdempotencyClaimRow | None:
        """区分有效工作、真正过期结果与来源不足的完成操作。"""
        async with self._engine().connect() as connection:
            row = (
                (
                    await connection.execute(
                        text(CLAIM_RESULT_SQL),
                        {
                            "scope_kind": scope.kind,
                            "scope_id": scope.id,
                            "biz_id": biz_id,
                        },
                    )
                )
                .mappings()
                .one_or_none()
            )
        if row is None:
            return None
        claim = claim_row_from_mapping(row)
        require_completed_result(claim)
        return claim

    async def live_idempotency_claim(self, scope: IdempotencyScope, biz_id: str) -> bool:
        async with self._engine().connect() as connection:
            exists = (
                await connection.execute(
                    text(
                        """
                        SELECT 1 FROM idempotency_claim
                        WHERE scope_kind=:scope_kind AND scope_id=:scope_id
                          AND biz_id=:biz_id
                          AND state='active'
                          AND expires_at > now()
                        """
                    ),
                    {
                        "scope_kind": scope.kind,
                        "scope_id": scope.id,
                        "biz_id": biz_id,
                    },
                )
            ).scalar_one_or_none()
        return exists is not None

    async def verify_uncertain_effect(self, principal: UncertainEffectPrincipal) -> None:
        """仅接受数据库中仍有效的双人处置 generation，禁止伪造系统主体。"""

        async with self._engine().connect() as connection:
            row = (
                await connection.execute(
                    text(
                        """
                        SELECT 1
                        FROM sms_uncertain_resolution r
                        JOIN sms_chunk c ON c.id=r.chunk_id
                        WHERE r.id=:resolution_id
                          AND r.effect_generation=:generation
                          AND r.proposer_account_id=:proposer
                          AND r.confirmer_account_id=:confirmer
                          AND r.proposer_account_id <> r.confirmer_account_id
                          AND r.state IN (
                            'approved','effect_pending','applying',
                            'retryable_effect_error'
                          )
                          AND c.status='unknown_terminal'
                        """
                    ),
                    {
                        "resolution_id": principal.resolution_id,
                        "generation": principal.effect_generation,
                        "proposer": principal.proposer_account_id,
                        "confirmer": principal.confirmer_account_id,
                    },
                )
            ).scalar_one_or_none()
        if row is None:
            raise ValueError("system resend principal is not forgeable")

    async def exists(self, scope: IdempotencyScope, biz_id: str, batch_no: str) -> bool:
        async with self._engine().connect() as connection:
            result = await connection.execute(
                text(
                    """
                        SELECT EXISTS (
                          SELECT 1 FROM idempotency_record i
                          JOIN sms_batch b ON b.id=i.batch_id
                          WHERE i.scope_kind=:scope_kind AND i.scope_id=:scope_id
                            AND i.biz_id=:biz_id
                            AND
                    """
                    + IDEMPOTENCY_LIVE_SQL
                    + """
                            AND b.batch_no=:batch_no
                        )
                    """
                ),
                {
                    "scope_kind": scope.kind,
                    "scope_id": scope.id,
                    "biz_id": biz_id,
                    "batch_no": batch_no,
                },
            )
            return bool(result.scalar_one())

    async def find_existing(self, scope: IdempotencyScope, biz_id: str) -> str | None:
        async with self._engine().connect() as connection:
            result = await connection.execute(
                text(
                    """
                        SELECT b.batch_no FROM idempotency_record i
                        JOIN sms_batch b ON b.id=i.batch_id
                        WHERE i.scope_kind=:scope_kind AND i.scope_id=:scope_id
                          AND i.biz_id=:biz_id
                          AND
                    """
                    + IDEMPOTENCY_LIVE_SQL
                    + """
                    """
                ),
                {"scope_kind": scope.kind, "scope_id": scope.id, "biz_id": biz_id},
            )
            value = result.scalar_one_or_none()
            return str(value).strip() if value is not None else None

    async def find_request_fingerprint(
        self,
        scope: IdempotencyScope,
        biz_id: str,
    ) -> IdempotencyFingerprint | None:
        async with self._engine().connect() as connection:
            result = await connection.execute(
                text(
                    """
                    SELECT i.request_hash,i.request_hash_key_version,
                      i.fingerprint_format_version,b.sign_name AS frozen_sign
                    FROM idempotency_record i
                    JOIN sms_batch b ON b.id=i.batch_id
                    WHERE i.scope_kind=:scope_kind AND i.scope_id=:scope_id
                      AND i.biz_id=:biz_id
                      AND
                    """
                    + IDEMPOTENCY_LIVE_SQL
                    + """
                    """
                ),
                {"scope_kind": scope.kind, "scope_id": scope.id, "biz_id": biz_id},
            )
            row = result.mappings().one_or_none()
            if (
                row is None
                or row["request_hash"] is None
                or row["request_hash_key_version"] is None
            ):
                return None
            raw_format = row.get("fingerprint_format_version")
            frozen = row.get("frozen_sign")
            return IdempotencyFingerprint(
                str(row["request_hash"]).strip(),
                int(row["request_hash_key_version"]),
                1 if raw_format is None else int(raw_format),
                str(frozen) if frozen else None,
            )

    _insert = insert_pipeline_batch

    async def save(self, command: BatchCommand) -> StoredBatch:
        batch_no = command.batch_no
        try:
            async with self._engine().begin() as connection:
                inserted = await self._insert(connection, command, batch_no)
                if isinstance(inserted, StoredBatch):
                    return inserted
            return StoredBatch(
                batch_no,
                False,
                outbox_persisted=command.status == "queued",
            )
        except IntegrityError:
            if command.biz_id:
                scope = IdempotencyScope(command.scope_kind, command.scope_id)
                existing = await self.find_existing(scope, command.biz_id)
                if existing is not None:
                    return StoredBatch(existing, True)
            if command.resend_of and command.resend_supplement_id is None:
                existing_resend = await self.find_resend_child(command.resend_of)
                if existing_resend is not None:
                    return StoredBatch(existing_resend, True)
            raise

    async def find_resend_child(self, source_batch_no: str) -> str | None:
        """按唯一 resend_of 事实返回已创建的失败重发子批次。"""

        async with self._engine().connect() as connection:
            result = await connection.execute(
                text(
                    """
                    SELECT trim(child.batch_no)
                    FROM sms_resend_action action
                    JOIN sms_batch source ON source.id=action.source_batch_id
                    JOIN sms_batch child ON child.id=action.child_batch_id
                    WHERE source.batch_no=CAST(:source_batch_no AS char(32))
                    """
                ),
                {"source_batch_no": source_batch_no},
            )
            value = result.scalar_one_or_none()
            return str(value) if value is not None else None


class SqlTemplateRenderer:
    """只渲染厂商已审核通过的模板。"""

    def __init__(
        self,
        settings: Settings | None = None,
        crypto: CryptoService | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.crypto = crypto

    def _crypto(self) -> CryptoService:
        if self.crypto is None:
            self.crypto = CryptoService.from_settings(self.settings)
        return self.crypto

    async def render(
        self,
        template_id: int,
        params: Sequence[str],
        dept: str,
    ) -> str:
        # 保留 dept 形参兼容发送端口；模板按平台 ID 全局解析。
        del dept
        binding_guard = (
            ""
            if bool(getattr(self.settings, "vendor_mock", False))
            else """AND vendor_template_id ~ '^[1-9][0-9]{0,9}$'
              AND (length(vendor_template_id)<10
                OR vendor_template_id<='2147483647')"""
        )
        async with database_engine(self.settings.database_url).connect() as connection:
            result = await connection.execute(
                text(
                    f"""
                        SELECT content_enc, var_specs FROM sms_template
                        WHERE id=:template_id
                          AND vendor_state='approved'
                          {binding_guard}
                        """
                ),
                {"template_id": template_id},
            )
            row = result.mappings().one_or_none()
            if row is None:
                raise ValueError("模板不存在或尚未审核通过")
            return render_template(
                decrypt_template_content(self._crypto(), row["content_enc"], template_id),
                cast(list[dict[str, object]], row["var_specs"] or []),
                params,
            )
