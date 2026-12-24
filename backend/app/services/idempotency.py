"""Redis 快速索引与 PostgreSQL 事实源协同的幂等合同。"""

from __future__ import annotations

import asyncio
import hashlib
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from time import monotonic
from typing import Protocol, TypedDict
from uuid import UUID, uuid4

from app.core.redis_eval import RedisEval
from app.core.sensitive_text import PHONE_IN_METADATA, reject_phone_business_id
from app.services.app_ratelimit import ControlPlaneUnavailable

IDEMPOTENCY_TTL_S = 86400  # Redis 快速索引 TTL；DB 事实源按 scheduled_at+安全窗口延长
IDEMPOTENCY_CLAIM_TTL_S = 30
IDEMPOTENCY_WAIT_ATTEMPTS = 100
IDEMPOTENCY_WAIT_INTERVAL_S = 0.05
IDEMPOTENCY_WAIT_MARGIN_S = 5
IDEMPOTENCY_CONTROL_TIMEOUT_S = 1.0


def resend_supplement_biz_id(intent_id: UUID) -> str:
    """保留合法旧键；数字碰撞时用非 hex 字母替换 1，保持 32 位且无碰撞。"""

    value = intent_id.hex
    return value.replace("1", "g") if PHONE_IN_METADATA.search(value) else value


def uncertain_resend_biz_id(resolution_id: int, generation: int) -> str:
    """由数据库主键生成完整操作键；长 ID 使用无截断的十六进制编码。"""

    if not 0 < resolution_id < 2**63 or not 0 < generation < 2**31:
        raise ValueError("uncertain effect identity invalid")
    legacy = f"manual-resend:{resolution_id}:{generation}"
    return legacy if len(legacy) <= 32 else f"ur:{resolution_id:x}:{generation:x}"


@dataclass(frozen=True, slots=True)
class IdempotencyScope:
    """稳定幂等主体：API 为 app，Web 为稳定账号/身份。"""

    kind: str
    id: str

    def __post_init__(self) -> None:
        if self.kind not in {
            "app",
            "account",
            "resend",
            "resend-extra",
            "web-legacy",
            "uncertain-resend",
            "notify_bridge",
        }:
            raise ValueError("idempotency scope kind invalid")
        if self.kind == "notify_bridge" and (
            type(self.id) is not str
            or not self.id.isascii()
            or not self.id.isdecimal()
            or self.id.startswith("0")
            or len(self.id) > 19
            or int(self.id) > 2**63 - 1
        ):
            raise ValueError("bridge scope requires a canonical app ID")
        if not self.id or len(self.id) > 64:
            raise ValueError("idempotency scope id invalid")

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.id}"


def usage_request_key(scope: IdempotencyScope, biz_id: str, date_key: str) -> str:
    """把账本请求键绑定到与幂等相同的稳定主体，且不暴露主体或业务键。"""

    if not biz_id or len(biz_id) > 32:
        raise ValueError("biz_id length must be 1..32")
    if len(date_key) != 8 or not date_key.isdigit():
        raise ValueError("date_key must be YYYYMMDD")
    digest = hashlib.sha256(
        b"sms-platform:usage-request:v2\x00"
        + scope.key.encode("utf-8")
        + b"\x00"
        + biz_id.encode("utf-8")
    ).hexdigest()
    return f"acceptance:v2:{digest}:{date_key}"


@dataclass(frozen=True, slots=True)
class IdempotencyFingerprint:
    """PostgreSQL 中的版本化请求 HMAC；旧记录没有该事实。"""

    digest: str
    key_version: int
    format_version: int = 2
    frozen_sign: str | None = None


class IdempotencyConflict(RuntimeError):
    """业务键已用于不同请求或原结果不可验证，禁止静默新建发送。"""


class IdempotencyCoordinationTimeout(RuntimeError):
    """等待中的幂等 owner 持续存活，协调窗口已耗尽。"""


async def _state_call[T](operation: Awaitable[T]) -> T:
    """依赖失败统一返回安全的不可用语义，原结果冲突保持可识别。"""
    try:
        return await operation
    except (IdempotencyConflict, IdempotencyCoordinationTimeout, ControlPlaneUnavailable):
        raise
    except Exception as exc:
        raise ControlPlaneUnavailable("幂等事实源或控制面不可用") from exc


async def _control_call[T](operation: Awaitable[T]) -> T:
    """控制 Redis 无响应时有界失败；数据库事务保留原有独立期限。"""

    async def bounded() -> T:
        async with asyncio.timeout(IDEMPOTENCY_CONTROL_TIMEOUT_S):
            return await operation

    return await _state_call(bounded())


@dataclass(frozen=True, slots=True)
class IdempotencyClaimView:
    token: str
    fingerprint: str
    generation: int


class IdempotencyClaimRow(TypedDict):
    """CLAIM_RESULT_SQL 结果行：数据库 Claim 权威事实及其结果可信度判定。"""

    token: str
    fingerprint: str | None
    generation: int
    state: str
    batch_id: int | None
    lease_valid: bool | None
    result_id: int | None
    result_verified: bool | None
    result_protected: bool | None


CLAIM_RELEASE_LUA = """
local current = redis.call('GET', KEYS[1])
if current == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""

CLAIM_RENEW_LUA = """
local current = redis.call('GET', KEYS[1])
if current == ARGV[1] then
  return redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 0
"""

CLAIM_PROJECT_LUA = """
local current = redis.call('GET', KEYS[1])
local payload = ARGV[1]
local ttl = tonumber(ARGV[2])
local new_gen = tonumber(ARGV[3])
if current == false then
  redis.call('SET', KEYS[1], payload, 'EX', ttl)
  return 1
end
if current == payload then
  redis.call('EXPIRE', KEYS[1], ttl)
  return 1
end
local sep1 = string.find(current, ':', 1, true)
if not sep1 then
  redis.call('SET', KEYS[1], payload, 'EX', ttl)
  return 1
end
local sep2 = string.find(current, ':', sep1 + 1, true)
if not sep2 then
  redis.call('SET', KEYS[1], payload, 'EX', ttl)
  return 1
end
local current_gen = tonumber(string.sub(current, sep2 + 1))
if current_gen == nil or current_gen < new_gen then
  redis.call('SET', KEYS[1], payload, 'EX', ttl)
  return 1
end
if current_gen > new_gen then
  return 0
end
-- 同代异常投影按数据库权威修复，比较和写入必须在同一 Lua 内完成。
redis.call('SET', KEYS[1], payload, 'EX', ttl)
return 1
"""


def parse_claim_payload(raw: str) -> IdempotencyClaimView:
    parts = str(raw).split(":", 2)
    if len(parts) < 3:
        return IdempotencyClaimView(str(raw), "", 1)
    return IdempotencyClaimView(parts[0], parts[1], int(parts[2]))


def claim_payload(view: IdempotencyClaimView) -> str:
    return f"{view.token}:{view.fingerprint}:{view.generation}"


def claim_view_from_row(row: IdempotencyClaimRow) -> IdempotencyClaimView:
    return IdempotencyClaimView(
        str(row["token"]).strip(),
        str(row.get("fingerprint") or ""),
        int(row["generation"]),
    )


def claim_row_is_live(row: IdempotencyClaimRow) -> bool:
    return str(row["state"]) == "active" and bool(row["lease_valid"])


class IdempotencyRedis(RedisEval, Protocol):
    async def get(self, key: str) -> str | None: ...

    async def set(self, key: str, value: str, *, nx: bool, ex: int) -> bool | None: ...

    async def delete(self, key: str) -> object: ...


class IdempotencyRepository(Protocol):
    async def exists(self, scope: IdempotencyScope, biz_id: str, batch_no: str) -> bool: ...

    async def find_existing(self, scope: IdempotencyScope, biz_id: str) -> str | None: ...

    async def find_request_fingerprint(
        self, scope: IdempotencyScope, biz_id: str
    ) -> IdempotencyFingerprint | None: ...


class IdempotencyCoordinator:
    """Redis 命中必须由数据库未过期记录确认，避免缓存孤儿误判。"""

    def __init__(
        self,
        redis: IdempotencyRedis,
        repository: IdempotencyRepository,
        *,
        claim_ttl_s: int = IDEMPOTENCY_CLAIM_TTL_S,
        heartbeat_interval_s: float | None = None,
        wait_attempts: int | None = None,
        wait_interval_s: float = IDEMPOTENCY_WAIT_INTERVAL_S,
        sleeper: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        selected_heartbeat = (
            claim_ttl_s / 3 if heartbeat_interval_s is None else heartbeat_interval_s
        )
        if claim_ttl_s < 1 or not 0 < selected_heartbeat < claim_ttl_s or wait_interval_s < 0:
            raise ValueError("invalid idempotency wait bounds")
        if wait_attempts is None:
            if wait_interval_s == 0:
                raise ValueError("default idempotency wait interval must be positive")
            wait_attempts = (
                math.ceil((claim_ttl_s + IDEMPOTENCY_WAIT_MARGIN_S) / wait_interval_s) + 1
            )
        if wait_attempts < 1:
            raise ValueError("invalid idempotency wait bounds")
        self.redis = redis
        self.repository = repository
        self.claim_ttl_s = claim_ttl_s
        self.heartbeat_interval_s = selected_heartbeat
        self.wait_attempts = wait_attempts
        self.wait_interval_s = wait_interval_s
        self.sleeper = sleeper
        self.clock = clock
        self._renew_lock = asyncio.Lock()
        self._renewed_until: dict[tuple[str, str], float] = {}
        self._payloads: dict[str, str] = {}
        self._local_generations: dict[str, int] = {}

    @staticmethod
    def key(scope: IdempotencyScope, biz_id: str) -> str:
        reject_phone_business_id(biz_id, field_name="biz_id")
        if not biz_id or len(biz_id) > 32:
            raise ValueError("biz_id length must be 1..32")
        return f"idem:{scope.key}:{biz_id}"

    @classmethod
    def claim_key(cls, scope: IdempotencyScope, biz_id: str) -> str:
        cls.key(scope, biz_id)
        return f"idem:claim:{scope.key}:{biz_id}"

    @classmethod
    def frequency_result_key(cls, scope: IdempotencyScope, biz_id: str) -> str:
        """生成幂等请求的逐号码频控结果缓存键。"""

        cls.key(scope, biz_id)
        return f"idem:freq:{scope.key}:{biz_id}"

    @classmethod
    def quota_result_key(cls, scope: IdempotencyScope, biz_id: str, date_key: str) -> str:
        """生成限定到上海自然日的配额预扣结果键。"""

        cls.key(scope, biz_id)
        if len(date_key) != 8 or not date_key.isdigit():
            raise ValueError("date_key must be YYYYMMDD")
        return f"idem:quota:{scope.key}:{biz_id}:{date_key}"

    async def request_fingerprint(
        self, scope: IdempotencyScope, biz_id: str
    ) -> IdempotencyFingerprint | None:
        """返回 PostgreSQL 事实源中的版本化请求 HMAC；旧记录可能为空。"""

        self.key(scope, biz_id)
        return await _state_call(self.repository.find_request_fingerprint(scope, biz_id))

    async def lookup(self, scope: IdempotencyScope, biz_id: str) -> str | None:
        key = self.key(scope, biz_id)
        try:
            batch_no = await _control_call(self.redis.get(key))
        except Exception as exc:
            raise ControlPlaneUnavailable("幂等控制面不可用") from exc
        if batch_no is None:
            batch_no = await _state_call(self.repository.find_existing(scope, biz_id))
            if batch_no is not None:
                await self.remember(scope, biz_id, batch_no)
            return batch_no
        if await _state_call(self.repository.exists(scope, biz_id, batch_no)):
            return batch_no
        # 只删除刚核验的旧缓存值，保留已经由新请求发布的结果。
        await _control_call(self.redis.eval(CLAIM_RELEASE_LUA, 1, key, batch_no))
        return await _state_call(self.repository.find_existing(scope, biz_id))

    async def remember(self, scope: IdempotencyScope, biz_id: str, batch_no: str) -> None:
        await _control_call(
            self.redis.set(
                self.key(scope, biz_id),
                batch_no,
                nx=True,
                ex=IDEMPOTENCY_TTL_S,
            )
        )

    async def inspect(self, scope: IdempotencyScope, biz_id: str) -> IdempotencyClaimView | None:
        try:
            raw = await _control_call(self.redis.get(self.claim_key(scope, biz_id)))
        except Exception as exc:
            raise ControlPlaneUnavailable("幂等控制面不可用") from exc
        viewed = parse_claim_payload(str(raw)) if raw else None
        authority = await self._authority(scope, biz_id)
        if authority is None:
            return viewed
        if str(authority["state"]) == "completed" or not claim_row_is_live(authority):
            return None
        official = claim_view_from_row(authority)
        if (
            viewed is None
            or viewed.generation < official.generation
            or viewed.token != official.token
        ) and await self._project_view(scope, biz_id, official) == 0:
            return None
        return official

    def _payload_for(self, scope: IdempotencyScope, biz_id: str, token: str) -> str | None:
        key = self.claim_key(scope, biz_id)
        payload = self._payloads.get(key)
        if payload is not None and payload.startswith(f"{token}:"):
            return payload
        return None

    async def _authority(self, scope: IdempotencyScope, biz_id: str) -> IdempotencyClaimRow | None:
        loader = getattr(self.repository, "load_idempotency_claim", None)
        if loader is None:
            return None
        loaded: IdempotencyClaimRow | None = await _state_call(loader(scope, biz_id))
        return loaded.copy() if loaded is not None else None

    async def _project_view(
        self,
        scope: IdempotencyScope,
        biz_id: str,
        viewed: IdempotencyClaimView,
    ) -> int:
        payload = claim_payload(viewed)
        try:
            projected = int(
                await _control_call(
                    self.redis.eval(
                        CLAIM_PROJECT_LUA,
                        1,
                        self.claim_key(scope, biz_id),
                        payload,
                        self.claim_ttl_s,
                        viewed.generation,
                    )
                )
            )
        except Exception as exc:
            raise ControlPlaneUnavailable("幂等控制面不可用") from exc
        return projected

    async def claim(
        self,
        scope: IdempotencyScope,
        biz_id: str,
        *,
        fingerprint: str = "",
    ) -> str | None:
        token = uuid4().hex
        claim_key = self.claim_key(scope, biz_id)
        reserver = getattr(self.repository, "reserve_idempotency_claim", None)
        if reserver is not None:
            generation = await _state_call(
                reserver(
                    scope,
                    biz_id,
                    token=token,
                    fingerprint=fingerprint,
                    ttl_s=self.claim_ttl_s,
                )
            )
            if generation is None:
                return None
            viewed = IdempotencyClaimView(token, fingerprint, int(generation))
            if await self._project_view(scope, biz_id, viewed) != 1:
                return None
            self._payloads[claim_key] = claim_payload(viewed)
            return token
        generation = self._local_generations.get(claim_key, 0) + 1
        self._local_generations[claim_key] = generation
        payload = f"{token}:{fingerprint}:{generation}"
        try:
            acquired = await _control_call(
                self.redis.set(
                    claim_key,
                    payload,
                    nx=True,
                    ex=self.claim_ttl_s,
                )
            )
        except Exception as exc:
            raise ControlPlaneUnavailable("幂等控制面不可用") from exc
        if not acquired:
            return None
        self._payloads[claim_key] = payload
        return token

    async def wait(self, scope: IdempotencyScope, biz_id: str) -> str | None:
        """每轮读取当前权威租约，避免释放后的旧快照或 Redis 投影延长等待。"""

        claim_key = self.claim_key(scope, biz_id)
        live_checker = getattr(self.repository, "live_idempotency_claim", None)
        has_authority = getattr(self.repository, "load_idempotency_claim", None) is not None
        for attempt in range(self.wait_attempts):
            authority = await self._authority(scope, biz_id) if has_authority else None
            owned = await _control_call(self.redis.get(claim_key))
            if has_authority:
                live = authority is not None and claim_row_is_live(authority)
            else:
                live = owned is not None or (
                    live_checker is not None and await _state_call(live_checker(scope, biz_id))
                )
            if not live or attempt + 1 == self.wait_attempts:
                batch_no = await _state_call(self.repository.find_existing(scope, biz_id))
                if batch_no is not None:
                    await self.remember(scope, biz_id, batch_no)
                    return batch_no
                if not live:
                    # 返回后仍须经过数据库 CAS 取租约；这里不授予发送权。
                    return None
                raise IdempotencyCoordinationTimeout("idempotency wait timed out")
            if authority is not None and owned is None:
                await self._project_view(scope, biz_id, claim_view_from_row(authority))
            await self.sleeper(self.wait_interval_s)
        return None

    async def renew(self, scope: IdempotencyScope, biz_id: str, token: str) -> bool:
        payload = self._payload_for(scope, biz_id, token)
        if payload is None:
            viewed = await self.inspect(scope, biz_id)
            if viewed is None or viewed.token != token:
                return False
            payload = claim_payload(viewed)
        viewed = parse_claim_payload(payload)
        renewer = getattr(self.repository, "renew_idempotency_claim", None)
        if renewer is not None:
            renewed = await _state_call(
                renewer(
                    scope,
                    biz_id,
                    token=token,
                    fingerprint=viewed.fingerprint,
                    generation=viewed.generation,
                    ttl_s=self.claim_ttl_s,
                )
            )
            if not renewed:
                return False
            try:
                redis_ok = await _control_call(
                    self.redis.eval(
                        CLAIM_RENEW_LUA,
                        1,
                        self.claim_key(scope, biz_id),
                        payload,
                        self.claim_ttl_s,
                    )
                )
            except Exception as exc:
                raise ControlPlaneUnavailable("幂等控制面不可用") from exc
            if not redis_ok and await self._project_view(scope, biz_id, viewed) != 1:
                raise ControlPlaneUnavailable("幂等投影续租失败")
            return True
        renewed = await _control_call(
            self.redis.eval(
                CLAIM_RENEW_LUA,
                1,
                self.claim_key(scope, biz_id),
                payload,
                self.claim_ttl_s,
            )
        )
        return bool(renewed)

    async def renew_if_due(self, scope: IdempotencyScope, biz_id: str, token: str) -> bool:
        """合并同租约的主动检查和心跳；首检、到期及失败仍走权威续租。"""

        key = (self.claim_key(scope, biz_id), token)
        async with self._renew_lock:
            started = self.clock()
            if started < self._renewed_until.get(key, float("-inf")):
                return True
            self._renewed_until.pop(key, None)
            renewed = await self.renew(scope, biz_id, token)
            if renewed:
                # 从请求开始计时，数据库/Redis 的等待不延长本地可复用期限。
                self._renewed_until[key] = started + min(
                    self.heartbeat_interval_s, self.claim_ttl_s / 3
                )
            return renewed

    async def heartbeat(
        self,
        scope: IdempotencyScope,
        biz_id: str,
        token: str,
        lost: asyncio.Event,
    ) -> None:
        while not lost.is_set():
            try:
                await self.sleeper(self.heartbeat_interval_s)
                if not await self.renew_if_due(scope, biz_id, token):
                    lost.set()
                    return
            except asyncio.CancelledError:
                raise
            except Exception:
                lost.set()
                return

    async def release(self, scope: IdempotencyScope, biz_id: str, token: str) -> None:
        self._renewed_until.pop((self.claim_key(scope, biz_id), token), None)
        payload = self._payload_for(scope, biz_id, token)
        if payload is None:
            viewed = await self.inspect(scope, biz_id)
            if viewed is None or viewed.token != token:
                return
            payload = claim_payload(viewed)
        releaser = getattr(self.repository, "release_idempotency_claim", None)
        if releaser is not None:
            viewed = parse_claim_payload(payload)
            await _state_call(
                releaser(
                    scope,
                    biz_id,
                    token=token,
                    generation=viewed.generation,
                    reason="abandoned",
                )
            )
        await _control_call(
            self.redis.eval(
                CLAIM_RELEASE_LUA,
                1,
                self.claim_key(scope, biz_id),
                payload,
            )
        )
        self._payloads.pop(self.claim_key(scope, biz_id), None)
