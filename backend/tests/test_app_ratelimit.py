from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.services.app_ratelimit import (
    COST_BUCKET_TTL_SECONDS,
    COST_WINDOW_SECONDS,
    WEIGHTED_WINDOW_LUA,
    ApplicationRateLimiter,
    ApplicationRateLimitExceeded,
    ControlPlaneUnavailable,
)
from tests.support.lua_redis import AsyncLuaRedis, LuaRedis


def test_weighted_cost_lua_uses_pure_60s_ring_buckets() -> None:
    assert "ZRANGE" not in WEIGHTED_WINDOW_LUA
    assert "ZADD" not in WEIGHTED_WINDOW_LUA
    assert "HGETALL" not in WEIGHTED_WINDOW_LUA
    assert "HINCRBY" in WEIGHTED_WINDOW_LUA
    assert "redis.call('TIME')" in WEIGHTED_WINDOW_LUA
    assert "for slot = 0, 59" in WEIGHTED_WINDOW_LUA
    assert "last_epoch" in WEIGHTED_WINDOW_LUA
    assert "KEYS[1]" in WEIGHTED_WINDOW_LUA
    assert "KEYS[2]" in WEIGHTED_WINDOW_LUA
    assert "KEYS[3]" not in WEIGHTED_WINDOW_LUA
    assert "redis.call('TYPE'" in WEIGHTED_WINDOW_LUA
    assert "redis.call('DEL'" not in WEIGHTED_WINDOW_LUA
    assert "redis.call('KEYS'" not in WEIGHTED_WINDOW_LUA
    assert "redis.call('SCAN'" not in WEIGHTED_WINDOW_LUA


@pytest.mark.asyncio
async def test_weighted_cost_keys_stay_under_control_acl_prefix() -> None:
    redis = FakeRedis(1)
    limiter = ApplicationRateLimiter(
        redis,
        clock=lambda: datetime(2026, 7, 11, 8, 0, 12, tzinfo=UTC),
    )
    await limiter.consume_send_cost(
        app_id=7,
        recipient_count=3,
        segment_count=3,
        recipient_limit=100,
        segment_limit=100,
    )
    call = redis.calls[0]
    assert call[1] == 2
    assert call[2:4] == (
        "ratelimit:app:7:recipients:v2",
        "ratelimit:app:7:segments:v2",
    )
    assert call[4:] == ("100", "3", "100", "3", str(COST_BUCKET_TTL_SECONDS))


class FakeRedis:
    def __init__(self, allowed: int) -> None:
        self.allowed = allowed
        self.calls: list[tuple[object, ...]] = []

    async def eval(self, *args: object) -> int:
        self.calls.append(args)
        return self.allowed


@pytest.mark.asyncio
async def test_application_sliding_window_uses_app_key_and_atomic_lua() -> None:
    redis = FakeRedis(1)
    limiter = ApplicationRateLimiter(
        redis,
        clock=lambda: datetime(2026, 7, 11, 8, 0, tzinfo=UTC),
        nonce=lambda: "request-1",
    )
    await limiter.check(app_id=7, limit_per_minute=60)
    call = redis.calls[0]
    assert call[1:3] == (1, "ratelimit:app:7")
    assert call[-2:] == ("60", "request-1")
    assert "redis.call('TIME')" in str(call[0])


@pytest.mark.asyncio
async def test_application_sliding_window_rejects_at_limit() -> None:
    with pytest.raises(ApplicationRateLimitExceeded):
        await ApplicationRateLimiter(FakeRedis(0)).check(app_id=7, limit_per_minute=1)


class WeightedRedis:
    def __init__(self) -> None:
        self.totals: dict[str, int] = {}

    async def eval(self, _script: object, numkeys: object, *args: object) -> int:
        if int(str(numkeys)) < 2:
            return 1
        recipient_key = str(args[0])
        segment_key = str(args[1])
        argv_at = int(str(numkeys))
        recipient_limit = int(str(args[argv_at]))
        recipient_weight = int(str(args[argv_at + 1]))
        segment_limit = int(str(args[argv_at + 2]))
        segment_weight = int(str(args[argv_at + 3]))
        next_recipients = self.totals.get(recipient_key, 0) + recipient_weight
        next_segments = self.totals.get(segment_key, 0) + segment_weight
        if next_recipients > recipient_limit or next_segments > segment_limit:
            return 0
        self.totals[recipient_key] = next_recipients
        self.totals[segment_key] = next_segments
        return 1


@pytest.mark.asyncio
async def test_one_large_request_equals_many_small_recipient_cost() -> None:
    limiter = ApplicationRateLimiter(WeightedRedis(), nonce=lambda: "n")
    await limiter.consume_send_cost(
        app_id=7,
        recipient_count=10_000,
        segment_count=10_000,
        recipient_limit=10_000,
        segment_limit=10_000,
    )
    with pytest.raises(ApplicationRateLimitExceeded):
        await limiter.consume_send_cost(
            app_id=7,
            recipient_count=100,
            segment_count=100,
            recipient_limit=10_000,
            segment_limit=10_000,
        )


@pytest.mark.asyncio
async def test_one_hundred_small_requests_fill_same_recipient_budget() -> None:
    limiter = ApplicationRateLimiter(WeightedRedis(), nonce=lambda: "n")
    for _ in range(100):
        await limiter.consume_send_cost(
            app_id=7,
            recipient_count=100,
            segment_count=100,
            recipient_limit=10_000,
            segment_limit=10_000,
        )
    with pytest.raises(ApplicationRateLimitExceeded):
        await limiter.consume_send_cost(
            app_id=7,
            recipient_count=1,
            segment_count=1,
            recipient_limit=10_000,
            segment_limit=10_000,
        )


@pytest.mark.asyncio
async def test_long_sms_counts_estimated_segments() -> None:
    from app.services.billing import calculate_quota_cost

    long_content = "测" * 140
    cost = calculate_quota_cost(long_content, recipient_count=10)
    assert cost == 30
    redis = WeightedRedis()
    limiter = ApplicationRateLimiter(redis, nonce=lambda: "n")
    await limiter.consume_send_cost(
        app_id=7,
        recipient_count=10,
        segment_count=cost,
        recipient_limit=10_000,
        segment_limit=30,
    )
    with pytest.raises(ApplicationRateLimitExceeded):
        await limiter.consume_send_cost(
            app_id=7,
            recipient_count=10,
            segment_count=cost,
            recipient_limit=10_000,
            segment_limit=30,
        )


@pytest.mark.asyncio
async def test_send_cost_redis_errors_fail_closed() -> None:
    class BoomRedis:
        async def eval(self, *_args: object) -> int:
            raise RuntimeError("redis down")

    with pytest.raises(ControlPlaneUnavailable):
        await ApplicationRateLimiter(BoomRedis()).consume_send_cost(
            app_id=7,
            recipient_count=1,
            segment_count=1,
            recipient_limit=10_000,
            segment_limit=10_000,
        )


@pytest.mark.asyncio
async def test_replay_bucket_uses_independent_key() -> None:
    redis = FakeRedis(1)
    limiter = ApplicationRateLimiter(redis, nonce=lambda: "replay-1")
    await limiter.check_replay(app_id=7, limit_per_minute=60)
    assert redis.calls[0][1:3] == (1, "ratelimit:app:7:replay")


def _limiter(redis: LuaRedis) -> ApplicationRateLimiter:
    return ApplicationRateLimiter(AsyncLuaRedis(redis), nonce=lambda: "n")


@pytest.mark.asyncio
async def test_ring_window_accumulates_and_expires_after_60_seconds() -> None:
    now = 1_778_000_000
    redis = LuaRedis(now)
    limiter = _limiter(redis)
    await limiter.consume_send_cost(
        app_id=7,
        recipient_count=6_000,
        segment_count=6_000,
        recipient_limit=10_000,
        segment_limit=10_000,
    )
    redis.now_sec = now + 30
    await limiter.consume_send_cost(
        app_id=7,
        recipient_count=4_000,
        segment_count=4_000,
        recipient_limit=10_000,
        segment_limit=10_000,
    )
    with pytest.raises(ApplicationRateLimitExceeded):
        await limiter.consume_send_cost(
            app_id=7,
            recipient_count=1,
            segment_count=1,
            recipient_limit=10_000,
            segment_limit=10_000,
        )
    redis.now_sec = now + COST_WINDOW_SECONDS
    await limiter.consume_send_cost(
        app_id=7,
        recipient_count=6_000,
        segment_count=6_000,
        recipient_limit=10_000,
        segment_limit=10_000,
    )


@pytest.mark.asyncio
async def test_full_recipients_or_segments_rejects_without_mutating_slots() -> None:
    now = 1_778_000_100
    slot = now % 60
    redis = LuaRedis(now)
    redis.seed_hash(
        "ratelimit:app:7:recipients:v2",
        {f"e{slot}": str(now), f"w{slot}": "10000", "last_epoch": str(now)},
    )
    redis.seed_hash(
        "ratelimit:app:7:segments:v2",
        {f"e{slot}": str(now), f"w{slot}": "100", "last_epoch": str(now)},
    )
    before = dict(redis.hashes["ratelimit:app:7:segments:v2"])
    with pytest.raises(ApplicationRateLimitExceeded):
        await _limiter(redis).consume_send_cost(
            app_id=7,
            recipient_count=1,
            segment_count=1,
            recipient_limit=10_000,
            segment_limit=10_000,
        )
    assert redis.hashes["ratelimit:app:7:segments:v2"] == before


@pytest.mark.asyncio
async def test_malformed_or_wrong_type_ring_state_fails_closed() -> None:
    now = 1_778_000_400
    slot = now % 60
    broken = LuaRedis(now)
    broken.seed_hash(
        "ratelimit:app:7:recipients:v2",
        {f"e{slot}": str(now), f"w{slot}": "abc"},
    )
    with pytest.raises(ControlPlaneUnavailable):
        await _limiter(broken).consume_send_cost(
            app_id=7,
            recipient_count=1,
            segment_count=1,
            recipient_limit=10_000,
            segment_limit=10_000,
        )

    wrong_type = LuaRedis(now)
    wrong_type.seed_string("ratelimit:app:7:recipients:v2", "nope")
    with pytest.raises(ControlPlaneUnavailable):
        await _limiter(wrong_type).consume_send_cost(
            app_id=7,
            recipient_count=1,
            segment_count=1,
            recipient_limit=10_000,
            segment_limit=10_000,
        )


@pytest.mark.asyncio
async def test_two_writers_share_ring_budget() -> None:
    now = 1_778_000_600
    redis = LuaRedis(now)
    first = _limiter(redis)
    second = _limiter(redis)
    await first.consume_send_cost(
        app_id=7,
        recipient_count=5_000,
        segment_count=5_000,
        recipient_limit=10_000,
        segment_limit=10_000,
    )
    await second.consume_send_cost(
        app_id=7,
        recipient_count=5_000,
        segment_count=5_000,
        recipient_limit=10_000,
        segment_limit=10_000,
    )
    with pytest.raises(ApplicationRateLimitExceeded):
        await first.consume_send_cost(
            app_id=7,
            recipient_count=1,
            segment_count=1,
            recipient_limit=10_000,
            segment_limit=10_000,
        )
