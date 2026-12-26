"""黑名单快照的 Redis 测试替身，按实例隔离锁和快照。"""

from __future__ import annotations

import asyncio

import app.services.blacklist as blacklist_module
from app.core.redis_eval import RedisArg
from app.services.blacklist import BLACKLIST_KEY, BLACKLIST_LOADED_KEY


class SnapshotRedis:
    """只模拟黑名单用到的锁和两个脚本，真实 Lua 另由 Redis 7 集成测试覆盖。"""

    def __init__(self, *, loaded: bool = False, busy: bool = False) -> None:
        self.loaded = loaded
        self.busy = busy
        self.mutex = asyncio.Lock()
        self.members: set[str] = set()
        self.token: str | None = None
        self.calls: list[str] = []

    def lock(self, name: str, **_: object) -> SnapshotRedis:
        assert name == blacklist_module.BLACKLIST_LOCK_KEY
        self.calls.append("lock")
        return self

    async def acquire(self, *, token: str) -> bool:
        if self.busy:
            return False
        await self.mutex.acquire()
        self.token = token
        return True

    async def release(self) -> None:
        self.token = None
        self.mutex.release()

    async def extend(self, additional_time: float, *, replace_ttl: bool = False) -> bool:
        return True

    async def get(self, name: str) -> str | None:
        self.calls.append("get")
        assert name == BLACKLIST_LOADED_KEY
        return "1" if self.loaded else None

    async def delete(self, *names: str) -> None:
        assert names == (BLACKLIST_LOADED_KEY,)
        self.loaded = False

    async def eval(
        self,
        script: str,
        numkeys: int,
        *keys_and_args: RedisArg,
    ) -> object:
        if script == blacklist_module.BLACKLIST_MATCH_LUA:
            self.calls.append("match")
            assert numkeys == 2 and keys_and_args[:2] == (BLACKLIST_LOADED_KEY, BLACKLIST_KEY)
            if not self.loaded:
                return None
            return [int(candidate in self.members) for candidate in keys_and_args[2:]]
        self.calls.append("publish")
        assert script == blacklist_module.BLACKLIST_PUBLISH_LUA and numkeys == 3
        token, first, last, *members = keys_and_args[3:]
        if token != self.token or self.loaded:
            return 0
        if first:
            self.members.clear()
        self.members.update(str(value) for value in members)
        self.loaded = bool(last)
        return 1
