"""HMAC 黑名单管理与仅含 phone_hmac 的 Redis SET 缓存。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from types import TracebackType
from typing import Protocol, TypeVar
from uuid import uuid4

from redis.exceptions import LockError, RedisError

from app.core.auth.accounts import SecurityPrincipal
from app.core.query_bounds import ensure_page_offset
from app.core.redis_eval import RedisEval
from app.core.sensitive_text import reject_phone_in_text
from app.services.crypto import PHONE_PATTERN, CryptoService

# 主表是事实源。旧记录可能缺少别名，常规记录的同值别名无需重复返回。
BLACKLIST_DIGESTS_SQL = """
    SELECT blacklist_digest,hmac_digest FROM blacklist_hmac_alias
    WHERE hmac_digest<>blacklist_digest
    UNION ALL
    SELECT phone_hmac,phone_hmac FROM blacklist
"""

# 别名主键以版本开头。按摘要匹配时先定位每个版本的首条记录，再查 (版本, 摘要)。
# 两个分支都显式限定摘要，避免预编译通用计划按每条回复反复扫描整张别名表。
# digest 只填固定列或绑定参数表达式。调用方按存在性或归属判断，允许同一归属多次命中。
BLACKLIST_OWNERS_SQL = """
    SELECT phone_hmac FROM blacklist WHERE phone_hmac={digest}
    UNION ALL
    SELECT ba.blacklist_digest FROM blacklist_hmac_alias ba
    WHERE ba.hmac_digest={digest} AND ba.hmac_key_version=ANY(ARRAY(
        WITH RECURSIVE versions(version) AS (
          SELECT min(hmac_key_version) FROM blacklist_hmac_alias
          UNION ALL
          SELECT (
            SELECT min(hmac_key_version) FROM blacklist_hmac_alias
            WHERE hmac_key_version>v.version
          )
          FROM versions v WHERE v.version IS NOT NULL
        )
        SELECT version FROM versions WHERE version IS NOT NULL
    ))
"""
BLACKLIST_HITS_SQL = f"""
    SELECT candidate.digest
    FROM unnest(CAST(:digests AS char(64)[])) AS candidate(digest)
    WHERE EXISTS ({BLACKLIST_OWNERS_SQL.format(digest="candidate.digest")})
"""

BLACKLIST_KEY = "blacklist:phone_hmacs"
BLACKLIST_LOADED_KEY = "blacklist:phone_hmacs:loaded"
BLACKLIST_LOCK_KEY = "blacklist:phone_hmacs:lock"
# 每次传输至多 256 KiB 的十六进制摘要，同时给 Redis Lua 的 unpack 留出栈余量。
_PUBLISH_BATCH_SIZE = 4096
# 先验租约再写入。每批都检查同一个持有者，避免旧加载者在续期失败后覆盖新快照。
# 批次之间保持 loaded 缺失；任何中断都只能留下不可读的部分集合。
BLACKLIST_PUBLISH_LUA = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
if redis.call('GET', KEYS[2]) then return 0 end
if ARGV[2] == '1' then redis.call('DEL', KEYS[3]) end
if #ARGV > 3 then redis.call('SADD', KEYS[3], unpack(ARGV, 4)) end
if ARGV[3] == '1' then redis.call('SET', KEYS[2], '1') end
return 1
"""
BLACKLIST_MATCH_LUA = """
if not redis.call('GET', KEYS[1]) then return false end
local result = {}
for offset = 1, #ARGV, 1024 do
    local finish = math.min(offset + 1023, #ARGV)
    local flags = redis.call('SMISMEMBER', KEYS[2], unpack(ARGV, offset, finish))
    for _, flag in ipairs(flags) do result[#result + 1] = flag end
end
return result
"""
VALID_SOURCES = frozenset({"manual", "reply_optout", "import"})
MAX_PAGE_SIZE = 100
T = TypeVar("T")


class BlacklistCacheUnavailable(RuntimeError):
    """黑名单缓存锁或集合不可用；调用方必须 fail-closed 返回 503。"""


@dataclass(frozen=True, slots=True)
class BlacklistEntry:
    phone_hmac: str
    phone_enc: bytes
    phone_mask: str
    key_version: int
    source: str
    remark: str | None
    created_at: datetime | None = None
    hmac_candidates: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True, slots=True)
class BlacklistPage:
    total: int
    items: list[BlacklistEntry]


@dataclass(frozen=True, slots=True)
class BlacklistUpsertResult:
    """批量加黑结果：added 为新增号码数，updated 为已存在并更新来源/备注的号码数。"""

    added: int
    updated: int


@dataclass(frozen=True, slots=True)
class BlacklistAddResult:
    entries: list[BlacklistEntry]
    added: int
    updated: int


class BlacklistRepository(Protocol):
    async def list_page(
        self,
        *,
        source: str | None,
        keyword: str | None,
        page: int,
        size: int,
    ) -> BlacklistPage: ...

    async def all_hmacs(self) -> set[str]: ...

    async def upsert_many(
        self,
        entries: list[BlacklistEntry],
        *,
        principal: SecurityPrincipal,
        ip: str,
        source: str,
    ) -> BlacklistUpsertResult: ...

    async def delete(
        self,
        phone_hmac: str,
        *,
        principal: SecurityPrincipal,
        ip: str,
    ) -> bool: ...


class BlacklistCache(Protocol):
    async def invalidate(self) -> None: ...

    async def matches(
        self,
        candidates: set[str],
        loader: Callable[[], Awaitable[set[str]]],
    ) -> set[str]: ...

    async def mutate(self, callback: Callable[[], Awaitable[T]]) -> T: ...


class _AsyncRedisLock(Protocol):
    async def acquire(self, *, token: str) -> bool: ...

    def release(self) -> Awaitable[object]: ...

    def extend(self, additional_time: float, *, replace_ttl: bool = False) -> Awaitable[object]: ...


class BlacklistRedis(RedisEval, Protocol):
    async def delete(self, *names: str) -> object: ...

    async def get(self, name: str) -> object: ...

    def lock(
        self,
        name: str,
        *,
        timeout: float | None = None,
        blocking_timeout: float | None = None,
    ) -> _AsyncRedisLock: ...


class RedisBlacklistCache:
    """以 loaded 标记区分空集合与尚未装载，Redis 丢数据后自动回源。"""

    def __init__(self, redis: BlacklistRedis) -> None:
        self.redis = redis

    async def invalidate(self) -> None:
        await self.redis.delete(BLACKLIST_LOADED_KEY)

    async def matches(
        self,
        candidates: set[str],
        loader: Callable[[], Awaitable[set[str]]],
    ) -> set[str]:
        if not candidates:
            return set()
        # 标记校验与匹配在同一脚本内完成。固定输入顺序，命中时只需一次往返。
        ordered = tuple(candidates)
        args = (BLACKLIST_LOADED_KEY, BLACKLIST_KEY, *ordered)
        try:
            flags = await self.redis.eval(BLACKLIST_MATCH_LUA, 2, *args)
            if flags is None:
                await self._rebuild(loader)
                flags = await self.redis.eval(BLACKLIST_MATCH_LUA, 2, *args)
        except RedisError:
            raise BlacklistCacheUnavailable("blacklist authority unavailable") from None
        if not isinstance(flags, list) or len(flags) != len(ordered):
            raise BlacklistCacheUnavailable("blacklist changed during lookup")
        matches: set[str] = set()
        for value, flag in zip(ordered, flags, strict=True):
            if flag == 1:
                matches.add(value)
            elif flag != 0:
                raise BlacklistCacheUnavailable("invalid blacklist lookup result")
        return matches

    async def _rebuild(self, loader: Callable[[], Awaitable[set[str]]]) -> None:
        try:
            async with self._lock() as token:
                if await self.redis.get(BLACKLIST_LOADED_KEY):
                    return
                members = await loader()
                remaining = len(members)
                # 空集合也要删除旧 SET、写入完成标记。分批限制一次 Lua 解包的参数量。
                chunks = batched(members, _PUBLISH_BATCH_SIZE) if members else ((),)
                for index, chunk in enumerate(chunks):
                    remaining -= len(chunk)
                    published = await self.redis.eval(
                        BLACKLIST_PUBLISH_LUA, 3,
                        BLACKLIST_LOCK_KEY, BLACKLIST_LOADED_KEY, BLACKLIST_KEY,
                        token, int(index == 0), int(remaining == 0), *chunk,
                    )
                    if published != 1:
                        raise BlacklistCacheUnavailable("黑名单快照发布条件已变化")
        except LockError as error:
            raise BlacklistCacheUnavailable("黑名单缓存重建锁不可用") from error

    async def mutate(self, callback: Callable[[], Awaitable[T]]) -> T:
        """以同一分布式锁串行化事实变更，并失效缓存待下次读重建。"""

        try:
            async with self._lock():
                await self.redis.delete(BLACKLIST_LOADED_KEY)
                try:
                    return await callback()
                finally:
                    await self.redis.delete(BLACKLIST_LOADED_KEY)
        except LockError as error:
            raise BlacklistCacheUnavailable("黑名单缓存变更锁不可用") from error

    def _lock(self) -> _HeartbeatLock:
        """有界租约锁，心跳续租避免崩溃后永久堵死。"""

        return _HeartbeatLock(self.redis.lock(BLACKLIST_LOCK_KEY, timeout=120, blocking_timeout=10))


class _HeartbeatLock:
    def __init__(self, lock: _AsyncRedisLock) -> None:
        self._lock = lock
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> str:
        token = uuid4().hex
        if not await self._lock.acquire(token=token):
            raise BlacklistCacheUnavailable("黑名单缓存锁不可用")
        self._stop.clear()

        async def _heartbeat() -> None:
            while not self._stop.is_set():
                await asyncio.sleep(40)
                try:
                    # replace_ttl=True 把剩余 TTL 重置为固定租期；缺省的
                    # 累加语义会让长持有者的 TTL 无界增长。
                    await self._lock.extend(120, replace_ttl=True)
                except (RedisError, OSError, TimeoutError, RuntimeError):
                    return

        self._task = asyncio.create_task(_heartbeat())
        return token

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        await self._lock.release()


class BlacklistService:
    def __init__(
        self,
        repository: BlacklistRepository,
        cache: BlacklistCache,
        crypto: CryptoService,
    ) -> None:
        self.repository = repository
        self.cache = cache
        self.crypto = crypto

    async def list_page(
        self,
        *,
        source: str | None = None,
        keyword: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> BlacklistPage:
        """分页查询黑名单；keyword 模糊匹配掩码或备注，永不明文。"""
        if source is not None and source not in VALID_SOURCES:
            raise ValueError("invalid blacklist source")
        if page < 1 or not 1 <= size <= MAX_PAGE_SIZE:
            raise ValueError("invalid pagination")
        ensure_page_offset(page, size)
        keyword = (keyword or "").strip() or None
        return await self.repository.list_page(
            source=source,
            keyword=keyword,
            page=page,
            size=size,
        )

    async def matches(self, candidates: set[str]) -> set[str]:
        return await self.cache.matches(candidates, self.repository.all_hmacs)

    async def add(
        self,
        phones: list[str],
        *,
        source: str,
        remark: str | None,
        principal: SecurityPrincipal,
        ip: str,
    ) -> BlacklistAddResult:
        """批量加黑；先统一校验号码格式，报错只带行号、不带号码明文。"""
        reject_phone_in_text(remark, field_name="remark")
        if source not in VALID_SOURCES:
            raise ValueError("invalid blacklist source")
        if not phones:
            raise ValueError("phones must not be empty")
        invalid_lines = [
            str(index)
            for index, phone in enumerate(phones, start=1)
            if PHONE_PATTERN.fullmatch(phone) is None
        ]
        if invalid_lines:
            shown = "、".join(invalid_lines[:5])
            suffix = f" 等共 {len(invalid_lines)}" if len(invalid_lines) > 5 else ""
            raise ValueError(f"第 {shown}{suffix} 行号码格式错误，应为 11 位手机号")
        entries_by_hmac: dict[str, BlacklistEntry] = {}
        for index, phone in enumerate(phones):
            # 先在缓存锁和数据库事务外分段准备，避免大批量加密占满事件循环。
            if index and index % 500 == 0:
                await asyncio.sleep(0)
            result = self.crypto.protect_new_phone(phone, table="blacklist", seen=entries_by_hmac)
            if result is None:
                continue
            protected, candidates = result
            entries_by_hmac[protected.phone_hmac] = BlacklistEntry(
                protected.phone_hmac,
                protected.phone_enc,
                protected.phone_mask,
                protected.key_version,
                source,
                remark,
                hmac_candidates=tuple(candidates.items()),
            )
        entries = list(entries_by_hmac.values())

        async def mutate() -> BlacklistUpsertResult:
            return await self.repository.upsert_many(
                entries,
                principal=principal,
                ip=ip,
                source=source,
            )

        outcome = await self.cache.mutate(mutate)
        return BlacklistAddResult(entries, outcome.added, outcome.updated)

    async def delete(
        self,
        phone_hmac: str,
        *,
        principal: SecurityPrincipal,
        ip: str,
    ) -> bool:
        return await self.cache.mutate(
            lambda: self.repository.delete(
                phone_hmac,
                principal=principal,
                ip=ip,
            )
        )
