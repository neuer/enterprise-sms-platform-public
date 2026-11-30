"""AD 会话策略：PostgreSQL 权威 revision，Redis 只接受单调 CAS。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, cast

from redis.exceptions import RedisError

from app.core.auth.backends import SessionStateUnavailable
from app.core.auth.observability import (
    observe_session_policy_conflict,
    observe_session_policy_publish,
    observe_session_policy_revisions,
    observe_session_policy_snapshot_age,
)

AD_SESSION_POLICY_KEY = "auth:ad:session-policy"
MIN_ACCEPTED_POLICY_KEY = "auth:ad:min-accepted-policy-revision"
MIN_AD_SESSION_MAX_AGE_MINUTES = 15
MAX_AD_SESSION_MAX_AGE_MINUTES = 10_080

POLICY_CAS_LUA = r"""
-- auth-session-policy-cas-v1
local function redis_type(key)
  local current = redis.call('TYPE', key)
  if type(current) == 'table' then
    return current['ok']
  end
  return current
end

local function fields_from_string(raw)
  if not raw then
    return nil
  end
  local sep = string.find(raw, ':', 1, true)
  if not sep then
    return nil
  end
  return {
    revision = string.sub(raw, 1, sep - 1),
    ad_session_max_age_minutes = string.sub(raw, sep + 1),
    updated_at_epoch = '0',
  }
end

local function current_fields(key)
  local kind = redis_type(key)
  if kind == 'hash' then
    local current = redis.call('HGETALL', key)
    if #current == 0 then
      return nil
    end
    local fields = {}
    for i = 1, #current, 2 do
      fields[current[i]] = current[i + 1]
    end
    return fields
  end
  if kind == 'string' then
    return fields_from_string(redis.call('GET', key))
  end
  return nil
end

local function write_hash(key, revision, minutes, epoch)
  redis.call('DEL', key)
  redis.call('HSET', key,
    'revision', revision,
    'ad_session_max_age_minutes', minutes,
    'updated_at_epoch', epoch)
  redis.call('PERSIST', key)
end

local incoming_revision = tonumber(ARGV[1])
local incoming_minutes = ARGV[2]
local incoming_epoch = ARGV[3]
if incoming_revision == nil or incoming_revision < 1 then
  return {0, 'invalid'}
end

local fields = current_fields(KEYS[1])
if fields == nil then
  write_hash(KEYS[1], ARGV[1], incoming_minutes, incoming_epoch)
  return {1, 'accepted'}
end

local current_revision = tonumber(fields['revision'])
if current_revision == nil then
  return {0, 'conflict'}
end
if incoming_revision > current_revision then
  write_hash(KEYS[1], ARGV[1], incoming_minutes, incoming_epoch)
  return {1, 'accepted'}
end
if incoming_revision == current_revision then
  if fields['ad_session_max_age_minutes'] == incoming_minutes then
    return {1, 'idempotent'}
  end
  return {0, 'conflict'}
end
return {0, 'stale'}
"""

POLICY_LOAD_LUA = r"""
-- auth-session-policy-load-v1
local function redis_type(key)
  local current = redis.call('TYPE', key)
  if type(current) == 'table' then
    return current['ok']
  end
  return current
end

local kind = redis_type(KEYS[1])
if kind == 'hash' then
  return redis.call('HGETALL', KEYS[1])
end
if kind == 'string' then
  return redis.call('GET', KEYS[1])
end
return false
"""

POLICY_MIN_ACCEPTED_LUA = r"""
-- auth-session-policy-min-accepted-v1
local incoming = tonumber(ARGV[1])
if incoming == nil or incoming < 1 then
  return {0, 'invalid'}
end
local current = tonumber(redis.call('GET', KEYS[1]))
if current == nil or incoming > current then
  redis.call('SET', KEYS[1], ARGV[1])
  redis.call('PERSIST', KEYS[1])
  return {1, 'accepted'}
end
if incoming == current then
  return {1, 'idempotent'}
end
return {1, 'kept'}
"""


class AuthSessionPolicyLoader(Protocol):
    """签发、Access 验证与 Refresh 验证共用的最小策略合同。"""

    async def load(self) -> AuthSessionPolicy: ...


class AuthSessionPolicyConflict(SessionStateUnavailable):
    """同 revision 内容冲突、旧 revision 回滚或 Redis 策略状态不可用。"""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"AD session policy {reason}")


@dataclass(frozen=True, slots=True)
class AuthSessionPolicy:
    """认证热路径只消费这个最小快照，不解析完整 sys_config。"""

    revision: int
    ad_session_max_age_minutes: int
    updated_at_epoch: int = 0
    min_accepted_policy_revision: int = 1

    def __post_init__(self) -> None:
        if self.revision < 1:
            raise ValueError("AD session policy revision is invalid")
        if not (
            MIN_AD_SESSION_MAX_AGE_MINUTES
            <= self.ad_session_max_age_minutes
            <= MAX_AD_SESSION_MAX_AGE_MINUTES
        ):
            raise ValueError("AD session policy max age is invalid")
        if (
            self.min_accepted_policy_revision < 1
            or self.min_accepted_policy_revision > self.revision
        ):
            raise ValueError("AD session policy min accepted revision is invalid")


def _text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


def _mapping(raw: object) -> dict[str, str]:
    if isinstance(raw, dict):
        return {_text(key): _text(value) for key, value in raw.items()}
    if isinstance(raw, (list, tuple)) and raw and len(raw) % 2 == 0:
        return {_text(raw[index]): _text(raw[index + 1]) for index in range(0, len(raw), 2)}
    raise SessionStateUnavailable("AD session policy unavailable")


def parse_auth_session_policy(raw: object) -> AuthSessionPolicy:
    """解析 Redis HASH 或迁移期 `revision:minutes` 旧字符串。"""

    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    if isinstance(raw, str) and ":" in raw and not raw.startswith("{"):
        revision_text, minutes_text = raw.split(":", 1)
        return AuthSessionPolicy(int(revision_text), int(minutes_text))
    mapping = _mapping(raw)
    return AuthSessionPolicy(
        int(mapping["revision"]),
        int(mapping["ad_session_max_age_minutes"]),
        int(mapping.get("updated_at_epoch") or 0),
    )


def effective_ad_deadline(
    auth_time: float,
    token_deadline: float,
    policy: AuthSessionPolicy,
) -> float:
    """缩短立即收紧既有会话；延长不改已签发 deadline。"""

    return min(token_deadline, auth_time + policy.ad_session_max_age_minutes * 60)


type _AsyncStoreCall = Callable[..., Awaitable[object]]
_STORE_ERRORS = (RedisError, OSError, TimeoutError, RuntimeError, ValueError, TypeError)


async def _load_min_accepted_revision(store: object) -> int:
    getter = getattr(store, "get", None)
    if not callable(getter):
        return 1
    try:
        raw = await cast(_AsyncStoreCall, getter)(MIN_ACCEPTED_POLICY_KEY)
    except SessionStateUnavailable:
        raise
    except _STORE_ERRORS:
        raise SessionStateUnavailable("AD session policy unavailable") from None
    if raw is None or raw is False or raw == "" or raw == b"":
        return 1
    try:
        return int(_text(raw))
    except (TypeError, ValueError, UnicodeError):
        raise SessionStateUnavailable("AD session policy unavailable") from None


async def load_auth_session_policy(store: object) -> AuthSessionPolicy:
    """读取当前策略；缺失、畸形或冲突一律失败关闭。"""

    eval_script = getattr(store, "eval", None)
    raw: object
    try:
        if callable(eval_script):
            raw = await cast(_AsyncStoreCall, eval_script)(
                POLICY_LOAD_LUA, 1, AD_SESSION_POLICY_KEY
            )
        else:
            getter = getattr(store, "get", None)
            if not callable(getter):
                raise SessionStateUnavailable("AD session policy unavailable")
            raw = await cast(_AsyncStoreCall, getter)(AD_SESSION_POLICY_KEY)
    except SessionStateUnavailable:
        raise
    except _STORE_ERRORS:
        raise SessionStateUnavailable("AD session policy unavailable") from None
    if raw is None or raw is False or raw == "" or raw == b"" or raw == [] or raw == {}:
        raise SessionStateUnavailable("AD session policy unavailable")
    try:
        parsed = parse_auth_session_policy(raw)
        min_accepted = await _load_min_accepted_revision(store)
        policy = AuthSessionPolicy(
            parsed.revision,
            parsed.ad_session_max_age_minutes,
            parsed.updated_at_epoch,
            min_accepted,
        )
    except SessionStateUnavailable:
        raise
    except (KeyError, TypeError, ValueError, UnicodeError):
        raise SessionStateUnavailable("AD session policy unavailable") from None
    observe_session_policy_revisions(redis_revision=policy.revision)
    if policy.updated_at_epoch > 0:
        observe_session_policy_snapshot_age(policy.updated_at_epoch)
    return policy


def _cas_result(value: object) -> tuple[int, str]:
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        try:
            return int(value[0]), _text(value[1])
        except (TypeError, ValueError, UnicodeError):
            raise SessionStateUnavailable("AD session policy unavailable") from None
    raise SessionStateUnavailable("AD session policy unavailable")


def eval_memory_session_policy(
    values: dict[str, object],
    script: str,
    args: tuple[object, ...],
) -> object | None:
    """与 Lua 相同的内存语义，供测试 Fake Redis 复用。"""

    if "auth-session-policy-cas-v1" in script:
        incoming = AuthSessionPolicy(
            int(_text(args[1])),
            int(_text(args[2])),
            int(_text(args[3])),
        )
        key = str(args[0])
        current_raw = values.get(key)
        current = None
        if current_raw is not None:
            try:
                current = parse_auth_session_policy(current_raw)
            except (SessionStateUnavailable, KeyError, TypeError, ValueError, UnicodeError):
                return [0, "conflict"]
        try:
            outcome = apply_policy_cas(current, incoming)
        except AuthSessionPolicyConflict as error:
            return [0, error.reason]
        if outcome == "accepted":
            values[key] = {
                "revision": incoming.revision,
                "ad_session_max_age_minutes": incoming.ad_session_max_age_minutes,
                "updated_at_epoch": incoming.updated_at_epoch,
            }
        return [1, outcome]
    if "auth-session-policy-load-v1" in script:
        return values.get(str(args[0]))
    if "auth-session-policy-min-accepted-v1" in script:
        incoming_revision = int(_text(args[1]))
        revision_key = str(args[0])
        current_raw = values.get(revision_key)
        current_revision = int(_text(current_raw)) if current_raw is not None else None
        if current_revision is None or incoming_revision > current_revision:
            values[revision_key] = incoming_revision
            return [1, "accepted"]
        if incoming_revision == current_revision:
            return [1, "idempotent"]
        return [1, "kept"]
    return None


def apply_policy_cas(
    current: AuthSessionPolicy | None,
    incoming: AuthSessionPolicy,
) -> str:
    """与 Lua 相同的比较规则，供无 Redis 的单测复用。"""

    if current is None:
        return "accepted"
    if incoming.revision > current.revision:
        return "accepted"
    if (
        incoming.revision == current.revision
        and incoming.ad_session_max_age_minutes == current.ad_session_max_age_minutes
    ):
        return "idempotent"
    if incoming.revision == current.revision:
        raise AuthSessionPolicyConflict("conflict")
    raise AuthSessionPolicyConflict("stale")


def compare_authoritative_policy(
    postgres: AuthSessionPolicy,
    redis: AuthSessionPolicy | None,
) -> str:
    """比较权威行与 Redis 快照；超前或同版本冲突必须失败关闭。"""

    observe_session_policy_revisions(
        postgres_revision=postgres.revision,
        redis_revision=None if redis is None else redis.revision,
    )
    if redis is None:
        return "missing"
    if redis.revision < postgres.revision:
        return "behind"
    if redis.revision > postgres.revision:
        observe_session_policy_conflict("ahead")
        return "ahead"
    if redis.ad_session_max_age_minutes != postgres.ad_session_max_age_minutes:
        observe_session_policy_conflict("mismatch")
        return "conflict"
    if redis.min_accepted_policy_revision < postgres.min_accepted_policy_revision:
        return "behind"
    if redis.min_accepted_policy_revision > postgres.min_accepted_policy_revision:
        observe_session_policy_conflict("ahead")
        return "ahead"
    return "aligned"


async def publish_auth_session_policy(store: object, policy: AuthSessionPolicy) -> str:
    """原子发布更高 revision；旧 revision 不能覆盖新值。"""

    eval_script = getattr(store, "eval", None)
    if not callable(eval_script):
        raise SessionStateUnavailable("AD session policy unavailable")
    try:
        raw = await cast(_AsyncStoreCall, eval_script)(
            POLICY_CAS_LUA,
            1,
            AD_SESSION_POLICY_KEY,
            str(policy.revision),
            str(policy.ad_session_max_age_minutes),
            str(policy.updated_at_epoch),
        )
    except SessionStateUnavailable:
        observe_session_policy_publish("unavailable")
        raise
    except _STORE_ERRORS:
        observe_session_policy_publish("unavailable")
        raise SessionStateUnavailable("AD session policy unavailable") from None
    status, outcome = _cas_result(raw)
    if status == 1:
        await _publish_min_accepted_revision(store, policy.min_accepted_policy_revision)
        observe_session_policy_publish(outcome)
        observe_session_policy_revisions(redis_revision=policy.revision)
        return outcome
    observe_session_policy_publish(outcome)
    observe_session_policy_conflict(outcome)
    raise AuthSessionPolicyConflict(outcome)


async def _publish_min_accepted_revision(store: object, revision: int) -> None:
    """独立键单调抬升最低签发世代，旧二进制 CAS 不会把它删掉。"""

    eval_script = getattr(store, "eval", None)
    if not callable(eval_script):
        raise SessionStateUnavailable("AD session policy unavailable")
    try:
        raw = await cast(_AsyncStoreCall, eval_script)(
            POLICY_MIN_ACCEPTED_LUA,
            1,
            MIN_ACCEPTED_POLICY_KEY,
            str(revision),
        )
    except SessionStateUnavailable:
        raise
    except _STORE_ERRORS:
        raise SessionStateUnavailable("AD session policy unavailable") from None
    status, _outcome = _cas_result(raw)
    if status != 1:
        raise SessionStateUnavailable("AD session policy unavailable")


class RedisAuthSessionPolicyLoader:
    """只读 Redis 快照；缺失或损坏失败关闭，不发布策略。"""

    def __init__(self, store: object) -> None:
        self.store = store

    async def load(self) -> AuthSessionPolicy:
        return await load_auth_session_policy(self.store)
