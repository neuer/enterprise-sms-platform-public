"""运维中心只读安全元数据的 PostgreSQL 仓储。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.core.audit import AuditEvent, insert_audit
from app.core.auth.accounts import SecurityPrincipal
from app.core.redis_eval import RedisEval
from app.core.runtime_resources import (
    ManagedAsyncEngine,
    bind_connection_audit_subject,
    bind_connection_system_audit,
    database_engine,
)
from app.services.ops import (
    PausedBatch,
    QueueResumeCheck,
    QueueSnapshot,
    queue_resume_facts,
)
from app.services.ops_repository_queries import _SqlOpsQueriesMixin
from app.services.queue_pause import parse_queue_pause_claim
from app.services.raw_lease import (
    CLAIM_LEASE_PREDICATE_SQL,
    CLAIM_LEASE_SET_SQL,
    FENCED_TERMINAL_SQL,
    RAW_LEASE_SECONDS,
    SYSTEM_REPLAY_AUDIT_COMPLETED,
    SYSTEM_REPLAY_AUDIT_PENDING,
    RawLeaseLost,
    RawProcessingLease,
    commit_fenced_raw_update,
    lease_from_row,
    new_lease_id,
    require_lease,
)
from app.services.raw_parse import (
    RawParseDisposition,
    claim_eligibilities,
    mark_error_column_values,
)
from app.services.raw_replay import (
    RawReplayClaim,
    RawReplayConflict,
)
from app.settings import Settings, get_settings

__all__ = [
    "SqlOpsRepository",
    "_is_unique_violation",
    "bind_connection_audit_subject",
    "bind_connection_system_audit",
    "insert_audit",
]


def _is_unique_violation(error: BaseException) -> bool:
    """只认 PostgreSQL unique_violation，避免把触发器/载荷约束当幂等。"""

    current: object | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        code = getattr(current, "pgcode", None) or getattr(current, "sqlstate", None)
        if code == "23505":
            return True
        nxt = getattr(current, "orig", None)
        if nxt is None and isinstance(current, BaseException):
            nxt = current.__cause__ or current.__context__
        current = nxt
    return False


class OpsControlRedis(RedisEval, Protocol):
    async def mget(self, *keys: str) -> Sequence[str | None]: ...


class SqlOpsRepository(_SqlOpsQueriesMixin):
    """查询绝不选择 raw 密文或 unmatched 号码保护字段。"""

    def __init__(
        self,
        settings: Settings | None = None,
        redis: OpsControlRedis | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.redis: OpsControlRedis = redis or Redis.from_url(
            self.settings.redis_control_url,
            decode_responses=True,
        )

    def _engine(self) -> ManagedAsyncEngine:
        return database_engine(self.settings.database_url)

    async def audit_job_trigger(
        self,
        job_name: str,
        *,
        actor: str,
        ip: str,
        principal: SecurityPrincipal,
    ) -> None:
        """手动触发审计必须用接口已验证的人类主体显式绑定后再落库。

        独立 `engine.begin()` 不能只靠 begin 事件里的 ContextVar 签名：
        事务 XID 或主体上下文一旦没带进 INSERT，`enforce_live_audit_principal`
        会以 check violation 拒绝 `legacy_unknown` 行，接口就变成 500。
        这里按其它写路径显式 bind + insert_audit；主体来自 JWT，不回读 ContextVar。
        """

        if principal.actor_name != actor:
            raise RuntimeError("job trigger audit principal unavailable")
        engine = self._engine()
        async with engine.begin() as connection:
            await bind_connection_audit_subject(
                connection,
                subject_kind="human",
                actor_name=principal.login_name,
                account_id=principal.account_id,
                identity_id=principal.identity_id,
            )
            await insert_audit(
                connection,
                AuditEvent(
                    principal=principal,
                    role=principal.role,
                    ip=ip,
                    action="job_trigger",
                    object_type="job",
                    object_id=job_name,
                    after={"status": "requested"},
                ),
            )

    async def queue_snapshot(self) -> QueueSnapshot:
        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    """
                        SELECT
                          (SELECT balance FROM balance_snapshot
                           ORDER BY fetched_at DESC,id DESC LIMIT 1) balance,
                          COALESCE((SELECT value::integer FROM sys_config
                            WHERE key='balance_alert_threshold'),10000) threshold
                        """
                )
            )
            row = result.mappings().one()
        values = await self.redis.mget(
            "queue:paused:realtime",
            "queue:paused:bulk",
        )
        return QueueSnapshot(
            parse_queue_pause_claim(values[0]),
            parse_queue_pause_claim(values[1]),
            int(row["balance"]) if row["balance"] is not None else None,
            int(row["threshold"]),
            realtime_claim=values[0],
            bulk_claim=values[1],
        )

    async def resume_batches(
        self,
        *,
        actor: str,
        ip: str,
        principal: SecurityPrincipal,
        force: bool,
        check: QueueResumeCheck,
    ) -> tuple[PausedBatch, ...]:
        """同事务恢复批次，并按本次检查写入数据库效果审计。"""

        if principal.actor_name != actor:
            raise RuntimeError("queue resume audit principal unavailable")
        engine = self._engine()
        async with engine.begin() as connection:
            await bind_connection_audit_subject(
                connection,
                subject_kind="human",
                actor_name=principal.login_name,
                account_id=principal.account_id,
                identity_id=principal.identity_id,
            )
            result = await connection.execute(
                text(
                    """
                        UPDATE sms_batch SET status='queued',updated_at=now()
                        WHERE status='balance_blocked'
                        RETURNING trim(batch_no) batch_no,category
                        """
                )
            )
            batches = tuple(
                PausedBatch(str(row["batch_no"]), str(row["category"]))
                for row in result.mappings()
            )
            await insert_audit(
                connection,
                AuditEvent(
                    principal=principal,
                    role=principal.role,
                    ip=ip,
                    action="queue_resume",
                    object_type="queue",
                    object_id="all",
                    after=queue_resume_facts(check, len(batches), force=force),
                ),
            )
            return batches

    async def clear_queue_pauses(self, snapshot: QueueSnapshot) -> bool:
        """只清除已核验的精确暂停代次；新停止信号必须保留。"""

        def _claim_arg(claim: str | bytes | None) -> str:
            if claim is None:
                return ""
            return claim.decode("utf-8") if isinstance(claim, bytes) else claim

        script = """
        for i=1,2 do
          local value=redis.call('GET',KEYS[i])
          if ARGV[i*2-1]=='0' then
            if value then return 0 end
          elseif not value or value~=ARGV[i*2] then
            return 0
          end
        end
        redis.call('DEL',KEYS[1],KEYS[2])
        return 1
        """
        return bool(
            await self.redis.eval(
                script,
                2,
                "queue:paused:realtime",
                "queue:paused:bulk",
                "0" if snapshot.realtime_claim is None else "1",
                _claim_arg(snapshot.realtime_claim),
                "0" if snapshot.bulk_claim is None else "1",
                _claim_arg(snapshot.bulk_claim),
            )
        )

    async def claim_raw_for_replay(
        self,
        raw_id: int,
        *,
        allow_manual: bool = True,
        principal: SecurityPrincipal | None = None,
        ip: str | None = None,
    ) -> RawReplayClaim | None:
        if allow_manual and (principal is None or ip is None):
            raise RuntimeError("raw replay intent principal unavailable")
        allowed = claim_eligibilities(allow_manual=allow_manual)
        eligibility_sql = ", ".join(f"'{item}'" for item in allowed)
        capture_sql = "'complete','complete_too_large'" if allow_manual else "'complete'"
        lease_id = new_lease_id()
        engine = self._engine()
        async with engine.begin() as connection:
            result = await connection.execute(
                text(
                    f"""
                        WITH claimed AS (
                          UPDATE raw_vendor_log
                          SET {CLAIM_LEASE_SET_SQL.strip()},
                            replay_attempts=replay_attempts+1
                          WHERE id=:raw_id AND processed=false
                            AND capture_state IN ({capture_sql})
                            AND replay_eligibility IN ({eligibility_sql})
                            AND (
                            {CLAIM_LEASE_PREDICATE_SQL.strip()}
                            )
                          RETURNING id,source,payload_enc,payload_sha256,
                            key_version,processed,item_count,http_status,
                            content_encoding,capture_state,parse_state,
                            replay_eligibility,error,processing_lease_id,
                            processing_lease_epoch,processing_lease_expires_at,
                            system_replay_audit_state
                        )
                        SELECT id,source,payload_enc,payload_sha256,key_version,
                          processed,item_count,http_status,content_encoding,
                          capture_state,parse_state,replay_eligibility,error,
                          processing_lease_id,processing_lease_epoch,
                          processing_lease_expires_at,system_replay_audit_state,
                          true claimed
                        FROM claimed
                        UNION ALL
                        SELECT id,source,payload_enc,payload_sha256,key_version,
                          processed,item_count,http_status,content_encoding,
                          capture_state,parse_state,replay_eligibility,error,
                          processing_lease_id,processing_lease_epoch,
                          processing_lease_expires_at,system_replay_audit_state,
                          false claimed
                        FROM raw_vendor_log
                        WHERE id=:raw_id
                          AND NOT EXISTS (SELECT 1 FROM claimed)
                        LIMIT 1
                        """
                ),
                {
                    "raw_id": raw_id,
                    "lease_id": str(lease_id),
                    "lease_seconds": RAW_LEASE_SECONDS,
                },
            )
            row = result.mappings().one_or_none()
            if row is None:
                return None
            claimed = bool(row["claimed"])
            lease = None
            if claimed:
                lease = lease_from_row(row) or RawProcessingLease(int(row["id"]), lease_id, 1)
            if claimed and allow_manual:
                assert principal is not None
                assert lease is not None
                await bind_connection_audit_subject(
                    connection,
                    subject_kind="human",
                    actor_name=principal.login_name,
                    account_id=principal.account_id,
                    identity_id=principal.identity_id,
                )
                await insert_audit(
                    connection,
                    AuditEvent(
                        principal=principal,
                        role=principal.role,
                        ip=ip,
                        action="raw_replay_requested",
                        object_type="raw_vendor_log",
                        object_id=str(raw_id),
                        after={"lease_epoch": lease.epoch},
                    ),
                )
            return RawReplayClaim(
                record=self._raw_replay_record(row),
                claimed=claimed,
                lease=lease,
            )

    async def mark_replay_error(
        self,
        raw_id: int,
        error: str,
        *,
        lease: RawProcessingLease | None = None,
        exc: BaseException | None = None,
    ) -> None:
        message = error[:256]
        columns = mark_error_column_values(message, exc=exc)
        token = require_lease(lease, raw_id)
        engine = self._engine()
        await commit_fenced_raw_update(
            engine,
            FENCED_TERMINAL_SQL,
            {
                "id": raw_id,
                "processed": False,
                "error": message,
                "parse_state": columns["parse_state"],
                "replay_eligibility": columns["replay_eligibility"],
                "lease_id": str(token.lease_id),
                "epoch": token.epoch,
            },
            lease=token,
        )

    async def apply_raw_reevaluation(
        self,
        raw_id: int,
        *,
        expected_processed: bool,
        expected_parse_state: str,
        expected_eligibility: str,
        disposition: RawParseDisposition,
        error: str | None,
        actor: str,
        ip: str,
        principal: SecurityPrincipal,
        before: dict[str, object],
        after: dict[str, object],
    ) -> None:
        """同一事务写入解析面资格与 raw_reevaluate 审计；失败全部回滚。"""

        if principal.actor_name != actor:
            raise RuntimeError("raw reevaluate audit principal unavailable")
        if expected_processed and (
            disposition.parse_state != "processed" or disposition.replay_eligibility != "never"
        ):
            raise RawReplayConflict("已处理 raw 不得改回可重放状态")
        engine = self._engine()
        async with engine.begin() as connection:
            await bind_connection_audit_subject(
                connection,
                subject_kind="human",
                actor_name=principal.login_name,
                account_id=principal.account_id,
                identity_id=principal.identity_id,
            )
            current = (
                (
                    await connection.execute(
                        text(
                            """
                            SELECT processed,parse_state,replay_eligibility,
                              (
                                processing_lease_id IS NOT NULL
                                AND processing_lease_expires_at>now()
                              ) AS live_lease
                            FROM raw_vendor_log
                            WHERE id=:raw_id
                            FOR UPDATE
                            """
                        ),
                        {"raw_id": raw_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if current is None:
                raise RawReplayConflict("原始报文不存在")
            already_applied = (
                bool(current["processed"]) == expected_processed
                and str(current["parse_state"]) == disposition.parse_state
                and str(current["replay_eligibility"]) == disposition.replay_eligibility
            )
            if already_applied:
                existing_audit = await connection.scalar(
                    text(
                        """
                            SELECT 1 FROM audit_log
                            WHERE action='raw_reevaluate'
                              AND object_type='raw_vendor_log'
                              AND object_id=CAST(CAST(:raw_id AS bigint) AS text)
                            LIMIT 1
                            """
                    ),
                    {"raw_id": raw_id},
                )
                if existing_audit is not None:
                    return
            if bool(current["live_lease"]):
                raise RawLeaseLost("raw processing lease held")
            result = await connection.execute(
                text(
                    """
                        UPDATE raw_vendor_log
                        SET parse_state=:parse_state,
                            replay_eligibility=:replay_eligibility,
                            error=:error
                        WHERE id=:raw_id
                          AND processed=:expected_processed
                          AND parse_state=:expected_parse_state
                          AND replay_eligibility=:expected_eligibility
                          AND (
                            processing_lease_id IS NULL
                            OR processing_lease_expires_at IS NULL
                            OR processing_lease_expires_at<=now()
                          )
                        """
                ),
                {
                    "raw_id": raw_id,
                    "parse_state": disposition.parse_state,
                    "replay_eligibility": disposition.replay_eligibility,
                    "error": error,
                    "expected_processed": expected_processed,
                    "expected_parse_state": expected_parse_state,
                    "expected_eligibility": expected_eligibility,
                },
            )
            if getattr(result, "rowcount", 1) == 0:
                raise RawReplayConflict("raw 状态已变化，请刷新后重试")
            await insert_audit(
                connection,
                AuditEvent(
                    principal=principal,
                    role=principal.role,
                    ip=ip,
                    action="raw_reevaluate",
                    object_type="raw_vendor_log",
                    object_id=str(raw_id),
                    before=before,
                    after=after,
                ),
            )

    async def audit_raw_replay(
        self,
        raw_id: int,
        *,
        source: str,
        items: int,
        actor: str,
        ip: str,
        system_producer: bool = False,
        principal: SecurityPrincipal | None = None,
        lease_epoch: int | None = None,
    ) -> None:
        """记录 raw 重放审计。

        人类路径必须用接口已验证的 SecurityPrincipal 显式绑定后再
        insert_audit；禁止只写 actor 字符串。后台任务（reconcile
        自动重放）没有认证会话，必须绑定 system 生产者上下文并以
        actor_subject_kind='system' 落库，且不得混入人类主体。
        """

        if system_producer:
            if principal is not None:
                raise RuntimeError("system raw replay cannot bind a human principal")
        elif principal is None or principal.actor_name != actor:
            raise RuntimeError("raw replay audit principal unavailable")
        engine = self._engine()
        async with engine.begin() as connection:
            if system_producer:
                epoch = lease_epoch
                if epoch is None:
                    epoch = int(
                        await connection.scalar(
                            text(
                                """
                                    SELECT processing_lease_epoch
                                    FROM raw_vendor_log WHERE id=:raw_id
                                    """
                            ),
                            {"raw_id": raw_id},
                        )
                        or 0
                    )
                producer_domain = self.settings.audit_producer_domain or "realtime"
                await bind_connection_system_audit(
                    connection,
                    actor_name=actor,
                    action="raw_replay",
                    producer_domain=producer_domain,
                )
                # sms_send 只有 audit_log INSERT，没有 SELECT。冲突推断
                # 会触发表级读权限检查；重复写入只吞 unique_violation。
                try:
                    async with connection.begin_nested():
                        await connection.execute(
                            text(
                                """
                                    INSERT INTO audit_log(
                                      actor,actor_subject_kind,role,action,object_type,
                                      object_id,after_val
                                    ) VALUES (
                                      :actor,'system','system','raw_replay',
                                      'raw_vendor_log',
                                      CAST(CAST(:raw_id AS bigint) AS text),
                                      jsonb_build_object(
                                        'source',CAST(:source AS text),
                                        'items',CAST(:items AS integer),
                                        'lease_epoch',CAST(:lease_epoch AS bigint),
                                        'producer_domain',CAST(:producer_domain AS text)
                                      )
                                    )
                                    """
                            ),
                            {
                                "actor": actor,
                                "raw_id": raw_id,
                                "source": source,
                                "items": items,
                                "lease_epoch": epoch,
                                "producer_domain": producer_domain,
                            },
                        )
                except IntegrityError as error:
                    if not _is_unique_violation(error):
                        raise
                completed = await connection.execute(
                    text(
                        """
                            UPDATE raw_vendor_log
                            SET system_replay_audit_state=:completed
                            WHERE id=:raw_id
                              AND system_replay_audit_state=:pending
                            """
                    ),
                    {
                        "raw_id": raw_id,
                        "pending": SYSTEM_REPLAY_AUDIT_PENDING,
                        "completed": SYSTEM_REPLAY_AUDIT_COMPLETED,
                    },
                )
                if getattr(completed, "rowcount", 0) == 0:
                    state = await connection.scalar(
                        text(
                            """
                                SELECT system_replay_audit_state
                                FROM raw_vendor_log WHERE id=:raw_id
                                """
                        ),
                        {"raw_id": raw_id},
                    )
                    if state != SYSTEM_REPLAY_AUDIT_COMPLETED:
                        raise RuntimeError("system raw replay audit incomplete")
                return
            assert principal is not None
            await bind_connection_audit_subject(
                connection,
                subject_kind="human",
                actor_name=principal.login_name,
                account_id=principal.account_id,
                identity_id=principal.identity_id,
            )
            intent_id = await connection.scalar(
                text(
                    """
                    SELECT a.id FROM audit_log a JOIN raw_vendor_log r
                      ON a.object_id=CAST(r.id AS text)
                    WHERE r.id=:raw_id AND a.object_type='raw_vendor_log'
                      AND a.action='raw_replay_requested' AND a.actor_subject_kind='human'
                      AND a.after_val->>'lease_epoch'=CAST(r.processing_lease_epoch AS text)
                    ORDER BY a.id DESC LIMIT 1
                """
                ),
                {"raw_id": raw_id},
            )
            if intent_id is None:
                raise RuntimeError("raw replay original intent unavailable")
            await insert_audit(
                connection,
                AuditEvent(
                    principal=principal,
                    role=principal.role,
                    ip=ip,
                    action="raw_replay",
                    object_type="raw_vendor_log",
                    object_id=str(raw_id),
                    after={"source": source, "items": items, "intent_audit_id": int(intent_id)},
                ),
            )
