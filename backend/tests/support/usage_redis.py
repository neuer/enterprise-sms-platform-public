"""用量账本单元测试和 PostgreSQL 集成测试共用的 Redis 协议替身。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from app.services.usage_ledger.projection import (
    APPLY_PROJECTION_LUA,
    APPLY_PROJECTIONS_LUA,
    BEGIN_PROJECTION_REBUILD_LUA,
    PUBLISH_PROJECTION_READY_LUA,
    RENEW_PROJECTION_REBUILD_LUA,
)


class ProjectionRedis:
    """模拟控制面 Redis 投影 Lua 协议与故障注入的内存替身。"""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.fail = False
        self.fail_eval = False

    async def get(self, name: str) -> str | None:
        if self.fail:
            raise ConnectionError("synthetic redis outage")
        return self.values.get(name)

    async def set(self, name: str, value: Any, **kwargs: Any) -> bool:
        if self.fail:
            raise ConnectionError("synthetic redis outage")
        if kwargs.get("nx") and name in self.values:
            return False
        self.values[name] = str(value)
        return True

    async def mget(self, keys: Sequence[str]) -> list[str | None]:
        if self.fail:
            raise ConnectionError("synthetic redis outage")
        return [self.values.get(key) for key in keys]

    async def eval(self, script: str, numkeys: int, *args: Any) -> int:
        if self.fail or self.fail_eval:
            raise ConnectionError("synthetic redis outage")
        if script == BEGIN_PROJECTION_REBUILD_LUA:
            barrier, ready, token, _ttl = args
            self.values[str(barrier)] = str(token)
            self.values.pop(str(ready), None)
            return 1
        if script == RENEW_PROJECTION_REBUILD_LUA:
            barrier, token, _ttl = args
            return int(self.values.get(str(barrier)) == str(token))
        if script == PUBLISH_PROJECTION_READY_LUA:
            keys, arguments = args[:numkeys], args[numkeys:]
            owner = self.values.get(str(keys[0]))
            token = str(arguments[0])
            if (not token and owner is not None) or (token and owner != token):
                return 0
            for key in keys[1:]:
                self.values[str(key)] = "1"
            if token:
                self.values.pop(str(keys[0]), None)
            return 1
        repair = False
        if script == APPLY_PROJECTION_LUA:
            assert numkeys == 2
            key, version_key, value, version, _expires_at = args
            rows = [(key, version_key, value, version)]
        else:
            assert script == APPLY_PROJECTIONS_LUA
            keys = args[:numkeys]
            values = args[numkeys:]
            repair = numkeys % 2 == 1
            if repair and self.values.get(str(keys[-1])) != str(values[-1]):
                return -1
            rows = [
                (
                    keys[index * 2],
                    keys[index * 2 + 1],
                    values[index * 3],
                    values[index * 3 + 1],
                )
                for index in range(numkeys // 2)
            ]
        pending = {}
        for key, version_key, value, version in rows:
            current = self.values.get(str(version_key))
            if current and re.fullmatch(r"[1-9][0-9]{0,18}", current) and int(current) < 2**63:
                if int(current) > int(version):
                    continue
            elif not repair and (current is not None or str(key) in self.values):
                raise ValueError("invalid projection version")
            pending[str(key)] = str(value)
            pending[str(version_key)] = str(version)
        self.values.update(pending)
        return len(pending) // 2
