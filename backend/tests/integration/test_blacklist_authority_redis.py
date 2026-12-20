from __future__ import annotations

import asyncio
import os
from typing import cast
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from app.services import blacklist
from app.services.blacklist import (
    BLACKLIST_MATCH_LUA,
    BlacklistCacheUnavailable,
    BlacklistRedis,
    RedisBlacklistCache,
)

pytestmark = pytest.mark.skipif(
    "AUTH_GUARD_REDIS_URL" not in os.environ, reason="requires isolated Redis 7"
)


@pytest.mark.asyncio
async def test_atomic_blacklist_read_requires_loaded_snapshot_and_supports_large_batches() -> None:
    redis = Redis.from_url(os.environ["AUTH_GUARD_REDIS_URL"], decode_responses=True)
    key = "blacklist:test:" + uuid4().hex
    loaded = key + ":loaded"
    candidates = [format(index, "064x") for index in range(10000)]
    try:
        await redis.sadd(key, candidates[0])
        assert await redis.eval(BLACKLIST_MATCH_LUA, 2, loaded, key, *candidates) is None
        await redis.set(loaded, "1")
        flags = await redis.eval(BLACKLIST_MATCH_LUA, 2, loaded, key, *candidates)
        assert flags == [1] + [0] * 9999
        # 失效后原 SET 即使存在也不可读；重建完成后只能返回新快照。
        await redis.delete(loaded)
        assert await redis.eval(BLACKLIST_MATCH_LUA, 2, loaded, key, *candidates) is None
        async with redis.pipeline(transaction=True) as pipe:
            pipe.delete(key)
            pipe.sadd(key, candidates[-1])
            pipe.set(loaded, "1")
            await pipe.execute()
        flags = await redis.eval(BLACKLIST_MATCH_LUA, 2, loaded, key, *candidates)
        assert flags == [0] * 9999 + [1]
    finally:
        await redis.delete(key, loaded)
        await redis.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("rebuild_new", [False, True])
async def test_expired_blacklist_loader_cannot_publish_over_a_new_mutation(
    monkeypatch: pytest.MonkeyPatch, rebuild_new: bool,
) -> None:
    """旧加载者丢锁后，无论新缓存是否已重建，都不能重新发布旧快照。"""
    redis = Redis.from_url(os.environ["AUTH_GUARD_REDIS_URL"], decode_responses=True)
    key = "blacklist:test:" + uuid4().hex
    loaded, lock = key + ":loaded", key + ":lock"
    monkeypatch.setattr(blacklist, "BLACKLIST_KEY", key)
    monkeypatch.setattr(blacklist, "BLACKLIST_LOADED_KEY", loaded)
    monkeypatch.setattr(blacklist, "BLACKLIST_LOCK_KEY", lock)
    cache = RedisBlacklistCache(cast(BlacklistRedis, redis))
    old, new = "a" * 64, "b" * 64
    source = {old}
    started, resume = asyncio.Event(), asyncio.Event()

    async def slow_load() -> set[str]:
        snapshot = source.copy()
        started.set()
        await resume.wait()
        return snapshot

    async def mutate() -> None:
        source.remove(old)
        source.add(new)

    async def current() -> set[str]:
        return source.copy()

    first = asyncio.create_task(cache.matches({old, new}, slow_load))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        assert await redis.delete(lock) == 1
        await cache.mutate(mutate)
        if rebuild_new:
            assert await cache.matches({old, new}, current) == {new}
        resume.set()
        with pytest.raises(BlacklistCacheUnavailable):
            await asyncio.wait_for(first, timeout=3)
        assert bool(await redis.get(loaded)) == rebuild_new
        assert await cache.matches({old, new}, current) == {new}
    finally:
        resume.set()
        await asyncio.gather(first, return_exceptions=True)
        await redis.delete(key, loaded, lock)
        await redis.aclose()


@pytest.mark.asyncio
async def test_partial_blacklist_cannot_be_read_or_published_after_losing_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = Redis.from_url(os.environ["AUTH_GUARD_REDIS_URL"], decode_responses=True)
    key = "blacklist:test:" + uuid4().hex
    loaded, lock = key + ":loaded", key + ":lock"
    monkeypatch.setattr(blacklist, "BLACKLIST_KEY", key)
    monkeypatch.setattr(blacklist, "BLACKLIST_LOADED_KEY", loaded)
    monkeypatch.setattr(blacklist, "BLACKLIST_LOCK_KEY", lock)
    cache = RedisBlacklistCache(cast(BlacklistRedis, redis))
    members = {format(i, "064x") for i in range(10000)}

    async def current() -> set[str]:
        return members.copy()

    try:
        await redis.set(lock, "old")
        keys = (lock, loaded, key)
        publish = blacklist.BLACKLIST_PUBLISH_LUA
        assert await redis.eval(publish, 3, *keys, "old", 1, 0, "partial") == 1
        assert await redis.eval(BLACKLIST_MATCH_LUA, 2, loaded, key, "partial") is None
        await redis.set(lock, "new")
        assert await redis.eval(publish, 3, *keys, "old", 0, 1, "stale") == 0
        assert await redis.get(loaded) is None
        assert await redis.smembers(key) == {"partial"}
        await redis.delete(lock)
        assert await cache.matches(members | {"partial"}, current) == members
        assert await redis.scard(key) == len(members)
        await cache.invalidate()
        members.clear()
        assert await cache.matches({"a" * 64, "0" * 64}, current) == set()
        assert await redis.get(loaded) == "1"
        assert not await redis.exists(key)
    finally:
        await redis.delete(key, loaded, lock)
        await redis.aclose()
