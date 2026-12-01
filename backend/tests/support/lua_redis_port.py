"""无 lua 二进制时按同一 Redis 合同解释 60 秒环形槽成本限流脚本。"""

from __future__ import annotations

from typing import Any


def eval_lua_subset(
    script: str,
    keys: list[str],
    args: list[str],
    *,
    now_sec: int,
    hashes: dict[str, dict[str, str]],
    kinds: dict[str, str],
) -> tuple[dict[str, dict[str, str]], dict[str, str], dict[str, int], Any]:
    store = _Store(hashes, kinds, now_sec)
    if "for slot = 0, 59" not in script:
        raise RuntimeError("unsupported lua script for python port")
    result = _eval_weighted(store, keys, args)
    return store.hashes, store.kinds, store.expires, result


class _Store:
    def __init__(
        self,
        hashes: dict[str, dict[str, str]],
        kinds: dict[str, str],
        now_sec: int,
    ) -> None:
        self.hashes = {key: dict(fields) for key, fields in hashes.items()}
        self.kinds = dict(kinds)
        self.expires: dict[str, int] = {}
        self.now_sec = now_sec

    def typ(self, key: str) -> str:
        return self.kinds.get(key, "none")

    def hget(self, key: str, field: str) -> str | None:
        if self.typ(key) == "none":
            return None
        if self.typ(key) != "hash":
            raise RuntimeError("WRONGTYPE")
        return self.hashes.get(key, {}).get(field)

    def hset(self, key: str, field: str, value: str) -> None:
        self.kinds[key] = "hash"
        self.hashes.setdefault(key, {})[field] = value

    def hincrby(self, key: str, field: str, amount: int) -> int:
        current = int(self.hget(key, field) or "0")
        next_value = current + amount
        self.hset(key, field, str(next_value))
        return next_value

    def expire(self, key: str, ttl: int) -> None:
        self.expires[key] = ttl


def _ring_total(store: _Store, key: str, now_sec: int) -> int | None:
    total = 0
    window_start = now_sec - 59
    for slot in range(60):
        epoch_raw = store.hget(key, f"e{slot}")
        weight_raw = store.hget(key, f"w{slot}")
        if epoch_raw is not None:
            try:
                epoch = int(epoch_raw)
                weight = int(weight_raw or "0")
            except ValueError:
                return None
            if weight < 0:
                return None
            if window_start <= epoch <= now_sec:
                total += weight
    return total


def _eval_weighted(
    store: _Store,
    keys: list[str],
    args: list[str],
) -> int:
    rec_key, seg_key = keys
    rec_limit = int(args[0])
    rec_weight = int(args[1])
    seg_limit = int(args[2])
    seg_weight = int(args[3])
    ttl = int(args[4])
    if store.typ(rec_key) not in {"none", "hash"} or store.typ(seg_key) not in {"none", "hash"}:
        return -2
    now_sec = store.now_sec
    last_raw = store.hget(rec_key, "last_epoch")
    if last_raw is not None:
        try:
            last = int(last_raw)
        except ValueError:
            return -2
        if now_sec < last:
            now_sec = last
    recipients = _ring_total(store, rec_key, now_sec)
    segments = _ring_total(store, seg_key, now_sec)
    if recipients is None or segments is None:
        return -2
    if recipients + rec_weight > rec_limit:
        return 0
    if segments + seg_weight > seg_limit:
        return 0
    slot = now_sec % 60
    for key, weight in ((rec_key, rec_add := rec_weight), (seg_key, seg_weight)):
        owned = store.hget(key, f"e{slot}")
        if owned != str(now_sec):
            store.hset(key, f"e{slot}", str(now_sec))
            store.hset(key, f"w{slot}", str(weight))
        else:
            store.hincrby(key, f"w{slot}", weight)
        store.hset(key, "last_epoch", str(now_sec))
        store.expire(key, ttl)
    _ = rec_add
    return 1
