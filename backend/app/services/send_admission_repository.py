"""发送准入快照：复用当前告警同一组 Outbox/uncertain/callback 与暂停键。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Protocol

from sqlalchemy import text

from app.core.redis_eval import RedisEval
from app.core.runtime_resources import ManagedAsyncEngine, database_engine, redis_client
from app.core.sql_repository import SqlRepositoryBase
from app.services.callback_admission import UNRESOLVED_CALLBACK_DEAD_SQL
from app.services.outbox import (
    OUTBOX_CAPACITY_ACTIVE_SQL,
    OUTBOX_CAPACITY_AGE_ELIGIBLE_SQL,
    OUTBOX_CAPACITY_AGE_SQL,
)
from app.services.send_admission import AppCallbackFacts, SendAdmissionFacts, SendAdmissionLimits
from app.settings import Settings

RECOVERY_BUDGET_LUA = """
local t = redis.call('TIME')
local now_sec = tonumber(t[1]) or 0
local epoch = tonumber(ARGV[7]) or 0
local latest_epoch = tonumber(redis.call('HGET', KEYS[1], 'epoch')) or 0
if epoch < latest_epoch then
  return 0
end
local last = tonumber(redis.call('HGET', KEYS[1], 'sec')) or 0
if last > 0 and now_sec < last then
  return 0
end
redis.call('HSET', KEYS[1], 'epoch', epoch)
if last ~= now_sec then
  redis.call('HSET', KEYS[1], 'sec', now_sec, 'b', 0, 'r', 0, 's', 0)
end
local b = (tonumber(redis.call('HGET', KEYS[1], 'b')) or 0) + (tonumber(ARGV[1]) or 0)
local r = (tonumber(redis.call('HGET', KEYS[1], 'r')) or 0) + (tonumber(ARGV[2]) or 0)
local s = (tonumber(redis.call('HGET', KEYS[1], 's')) or 0) + (tonumber(ARGV[3]) or 0)
if b > (tonumber(ARGV[4]) or 0) or r > (tonumber(ARGV[5]) or 0) or s > (tonumber(ARGV[6]) or 0) then
  return 0
end
redis.call('HSET', KEYS[1], 'b', b, 'r', r, 's', s)
return 1
"""


class AdmissionControlConflict(RuntimeError):
    """CAS 败者读到新鲜胜者；不等于控制面不可用。"""

    def __init__(self, winner: dict[str, object]) -> None:
        self.winner = winner
        super().__init__("admission control conflict")


class AdmissionControlRedis(RedisEval, Protocol):
    async def mget(self, *keys: str) -> list[str | None]: ...


class SqlSendAdmissionRepository(SqlRepositoryBase):
    """只读积压聚合 + 状态变化写入 alert_log；不读手机号、正文或 broker。"""

    _db_component = "api"

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        redis: AdmissionControlRedis | None = None,
        database_timeout_s: float = 2.0,
        control_timeout_s: float = 1.0,
    ) -> None:
        super().__init__(settings)
        self._explicit_redis = redis
        self.database_timeout_s = database_timeout_s
        self.control_timeout_s = control_timeout_s

    @property
    def redis(self) -> AdmissionControlRedis:
        """未显式注入时动态解析受管控制面 Redis，随生命周期关闭与 fork 重建。"""

        if self._explicit_redis is not None:
            return self._explicit_redis
        return redis_client(self.settings.redis_control_url)

    def _engine(self) -> ManagedAsyncEngine:
        component = (
            "worker"
            if getattr(self.settings, "sms_component", "api") == "worker"
            else self._db_component
        )
        return database_engine(self.settings.database_url, component=component)

    async def load(self) -> SendAdmissionFacts:
        """同一组 SQL/Redis 键与 current-alerts 对齐；uncertain 逾期固定 24 小时。"""

        engine = self._engine()
        async with asyncio.timeout(self.database_timeout_s), engine.connect() as connection:
            result = await connection.execute(
                text(
                    f"""
                    SELECT
                      (SELECT count(*) FROM outbox_event
                       WHERE {OUTBOX_CAPACITY_ACTIVE_SQL})
                        outbox_active,
                      (SELECT count(*) FROM outbox_event
                       WHERE ({OUTBOX_CAPACITY_ACTIVE_SQL})
                         AND event_type <> 'callback.ready') outbox_shared_active,
                      (SELECT EXTRACT(EPOCH FROM (now()-min({OUTBOX_CAPACITY_AGE_SQL})))
                       FROM outbox_event
                       WHERE {OUTBOX_CAPACITY_AGE_ELIGIBLE_SQL})
                        outbox_oldest_age_s,
                      (SELECT count(*) FROM outbox_event
                       WHERE state='dead') outbox_dead,
                      (SELECT count(*) FROM sms_chunk
                       WHERE status='uncertain'
                         AND uncertain_since <= now()-interval '24 hours')
                        uncertain_overdue,
                      (SELECT count(*) FROM callback_task
                       WHERE {UNRESOLVED_CALLBACK_DEAD_SQL}) callback_dead,
                      (SELECT NOT EXISTS (
                         SELECT 1 FROM send_runtime_heartbeat h
                         WHERE h.component='send-realtime'
                           AND h.lease_until >= now()
                       )) realtime_heartbeat_stale,
                      (SELECT NOT EXISTS (
                         SELECT 1 FROM send_runtime_heartbeat h
                         WHERE h.component='send-bulk'
                           AND h.lease_until >= now()
                       )) bulk_heartbeat_stale,
                      (SELECT NOT EXISTS (
                         SELECT 1 FROM send_runtime_heartbeat h
                         WHERE h.component='outbox-dispatcher'
                           AND h.lease_until >= now()
                       )) dispatcher_heartbeat_stale
                    """
                )
            )
            row = result.mappings().one()

        async with asyncio.timeout(self.control_timeout_s):
            values = await self.redis.mget(
                "queue:paused:realtime",
                "queue:paused:bulk",
                "alert:vendor:consecutive_failures",
            )
        try:
            failures = int(values[2]) if values[2] is not None else 0
        except (TypeError, ValueError):
            raise ValueError("vendor failure counter is invalid") from None
        if failures < 0:
            raise ValueError("vendor failure counter is invalid")
        oldest = row["outbox_oldest_age_s"]
        enforce_heartbeat = bool(getattr(self.settings, "is_production", False))
        return SendAdmissionFacts(
            outbox_active=max(0, int(row["outbox_active"] or 0)),
            outbox_shared_active=max(0, int(row["outbox_shared_active"] or 0)),
            outbox_oldest_age_s=max(0, int(oldest or 0)),
            outbox_dead=max(0, int(row["outbox_dead"] or 0)),
            uncertain_overdue=max(0, int(row["uncertain_overdue"] or 0)),
            callback_dead=max(0, int(row["callback_dead"] or 0)),
            realtime_paused=bool(values[0]),
            bulk_paused=bool(values[1]),
            vendor_failures=failures,
            realtime_heartbeat_stale=(
                enforce_heartbeat and int(row["realtime_heartbeat_stale"] or 0) > 0
            ),
            bulk_heartbeat_stale=(enforce_heartbeat and int(row["bulk_heartbeat_stale"] or 0) > 0),
            dispatcher_heartbeat_stale=(
                enforce_heartbeat and int(row["dispatcher_heartbeat_stale"] or 0) > 0
            ),
        )

    async def load_app_callbacks(self, app_id: int) -> AppCallbackFacts:
        """按已认证应用计算全部未完成回调和 dead，空结果不能掩盖数据库故障。"""

        if type(app_id) is not int or app_id < 1:
            raise ValueError("callback admission requires a positive application id")
        async with asyncio.timeout(self.database_timeout_s), self._engine().connect() as connection:
            row = (
                (
                    await connection.execute(
                        text(f"""
                        SELECT count(*) FILTER (WHERE status IN ('pending','retrying')) active,
                               count(*) FILTER (WHERE {UNRESOLVED_CALLBACK_DEAD_SQL}) dead
                        FROM callback_task
                        WHERE app_id=:app_id AND status IN ('pending','retrying','dead')
                    """),
                        {"app_id": app_id},
                    )
                )
                .mappings()
                .one()
            )
        return AppCallbackFacts(active=int(row["active"]), dead=int(row["dead"]))

    async def load_control_state(self) -> dict[str, object] | None:
        engine = self._engine()
        async with engine.connect() as connection:
            row = (
                (
                    await connection.execute(
                        text(
                            """
                        SELECT state, reason_code, state_epoch, hold_until,
                               valid_until, now() AS db_now
                        FROM send_admission_state WHERE scope='send'
                        """
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
        return dict(row) if row is not None else None

    async def save_control_state(
        self,
        *,
        state: str,
        reason: str,
        hold_until: datetime | None,
        epoch: int,
    ) -> dict[str, object]:
        if state == "open" and hold_until is not None:
            raise ValueError("open admission state cannot carry a recovery hold")
        if reason == "recovery_hold" and state != "degraded":
            raise ValueError("recovery_hold must be a degraded admission state")
        if reason == "recovery_hold" and hold_until is None:
            raise ValueError("recovery_hold requires an explicit deadline")
        if reason == "capacity_hysteresis" and state not in {"closed", "degraded"}:
            raise ValueError("capacity_hysteresis must retain a restricted capacity state")
        engine = self._engine()
        async with engine.begin() as connection:
            updated = await connection.execute(
                text(
                    """
                    INSERT INTO send_admission_state (
                      scope, state, reason_code, state_epoch, hold_until,
                      valid_until, observed_at, updated_at
                    ) VALUES (
                      'send', :state, :reason, :epoch, :hold_until,
                      now() + interval '15 seconds', now(), now()
                    )
                    ON CONFLICT (scope) DO UPDATE SET
                      state=EXCLUDED.state,
                      reason_code=EXCLUDED.reason_code,
                      state_epoch=CASE
                        WHEN send_admission_state.state IS DISTINCT FROM EXCLUDED.state
                          OR send_admission_state.reason_code
                             IS DISTINCT FROM EXCLUDED.reason_code
                          OR send_admission_state.hold_until
                             IS DISTINCT FROM EXCLUDED.hold_until
                        THEN send_admission_state.state_epoch + 1
                        ELSE send_admission_state.state_epoch
                      END,
                      hold_until=EXCLUDED.hold_until,
                      valid_until=EXCLUDED.valid_until,
                      observed_at=now(),
                      updated_at=now()
                    WHERE (
                      send_admission_state.valid_until < now()
                      OR send_admission_state.state_epoch = :epoch
                    )
                    AND (
                      send_admission_state.valid_until < now()
                      OR (
                        send_admission_state.state
                          IS NOT DISTINCT FROM EXCLUDED.state
                        AND send_admission_state.reason_code
                          IS NOT DISTINCT FROM EXCLUDED.reason_code
                        AND send_admission_state.hold_until
                          IS NOT DISTINCT FROM EXCLUDED.hold_until
                      )
                      OR (
                        CASE send_admission_state.state
                          WHEN 'closed' THEN 2
                          WHEN 'degraded' THEN 1
                          ELSE 0
                        END
                        <=
                        CASE EXCLUDED.state
                          WHEN 'closed' THEN 2
                          WHEN 'degraded' THEN 1
                          ELSE 0
                        END
                      )
                    )
                    RETURNING state, reason_code, state_epoch, hold_until,
                              valid_until, now() AS db_now
                    """
                ),
                {
                    "state": state,
                    "reason": reason,
                    "epoch": epoch,
                    "hold_until": hold_until,
                },
            )
            row = updated.mappings().one_or_none()
            if row is not None:
                saved = dict(row)
                saved["outcome"] = "saved"
                return saved
            winner_row = (
                (
                    await connection.execute(
                        text(
                            """
                        SELECT state, reason_code, state_epoch, hold_until,
                               valid_until, now() AS db_now
                        FROM send_admission_state WHERE scope='send'
                        """
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
        if winner_row is None:
            raise RuntimeError("admission control state missing after conflict")
        winner = dict(winner_row)
        winner["outcome"] = "adopted"
        raise AdmissionControlConflict(winner)

    async def consume_recovery_budget(
        self,
        *,
        epoch: int,
        batches: int,
        recipients: int,
        segments: int,
        limits: SendAdmissionLimits,
    ) -> bool:
        """所有状态版本共享同一秒预算，reason 变化不补发额度。

        单个固定大小 hash 保留最高 epoch 围栏；旧版本不能重新取得预算。
        不设置 TTL，避免空闲后旧 generation 复活。control Redis 故障失败关闭。
        """

        if epoch < 1 or batches < 1 or recipients < 1 or segments < 1:
            raise ValueError("recovery budget inputs must be positive")
        key = "admission:recovery:window"
        args = (
            str(batches),
            str(recipients),
            str(segments),
            str(limits.recovery_accept_batches_per_second),
            str(limits.recovery_accept_recipients_per_second),
            str(limits.recovery_accept_segments_per_second),
            str(epoch),
        )
        try:
            async with asyncio.timeout(max(self.control_timeout_s, 2.0)):
                allowed = await self.redis.eval(RECOVERY_BUDGET_LUA, 1, key, *args)
        except Exception as exc:
            raise RuntimeError("recovery budget control plane unavailable") from exc
        return bool(int(allowed))

    async def record_transition(
        self,
        *,
        previous: str | None,
        state: str,
        reason: str,
        version: int,
        facts: SendAdmissionFacts,
    ) -> None:
        """状态变化写入 alert_log；四小时内同键去重，渠道仅 log-sink。"""

        level = "crit" if state == "closed" else "warn" if state == "degraded" else "info"
        titles = {
            "closed": "发送通道已关闭",
            "degraded": "发送通道已降级",
            "open": "发送通道已恢复",
        }
        reason_titles = {
            "dispatcher_heartbeat_stale": "outbox dispatcher stale",
            "send_lanes_heartbeat_stale": "send lanes heartbeat stale",
            "realtime_heartbeat_stale": "realtime sender stale",
            "bulk_heartbeat_stale": "bulk sender stale",
        }
        engine = self._engine()
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                    INSERT INTO alert_log(
                      alert_type,level,title,detail,channels,dedup_key
                    )
                    SELECT
                      'send_admission',:level,:title,
                      CAST(:detail AS jsonb),'log-sink',CAST(:dedup_key AS varchar)
                    WHERE NOT EXISTS (
                      SELECT 1 FROM alert_log
                      WHERE dedup_key=CAST(:dedup_key AS varchar)
                        AND created_at>=now()-interval '4 hours'
                    )
                    """
                ),
                {
                    "level": level,
                    "title": reason_titles.get(reason, titles.get(state, "发送通道状态变化")),
                    "detail": json.dumps(
                        {
                            "previous": previous,
                            "state": state,
                            "reason": reason,
                            "version": version,
                            "outbox_active": facts.outbox_active,
                            "outbox_shared_active": facts.outbox_shared_active,
                            "outbox_oldest_age_s": facts.outbox_oldest_age_s,
                            "outbox_dead": facts.outbox_dead,
                            "uncertain_overdue": facts.uncertain_overdue,
                            "callback_dead": facts.callback_dead,
                            "realtime_paused": facts.realtime_paused,
                            "bulk_paused": facts.bulk_paused,
                            "vendor_failures": facts.vendor_failures,
                            "realtime_heartbeat_stale": facts.realtime_heartbeat_stale,
                            "bulk_heartbeat_stale": facts.bulk_heartbeat_stale,
                            "dispatcher_heartbeat_stale": facts.dispatcher_heartbeat_stale,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    "dedup_key": f"send_admission:{state}:{reason}",
                },
            )
