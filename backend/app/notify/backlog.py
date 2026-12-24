"""在统一的准入锁次序下从实际分腿重算三级积压，不信任缓存投影。"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.errors import ApiError
from app.notify.pressure import busy, require_capacity

CHANNEL_SLOT_MS = {"wecom_app": 1500, "webhook": 2500, "wecom_bot": 3334, "email": 13334}
MIB = 1024 * 1024
LIMITS = {"global": (5000, 64 * MIB), "app": (500, 8 * MIB), "bucket": (100, 2 * MIB)}


def position(
    now: int,
    cooldown: int,
    shared_busy_until: int,
    q_before: int,
    delta: int,
    lane: str,
    streak: int,
    channel: str,
) -> tuple[int, int, int]:
    """按队列位置估计最早可启动时间。恢复开销只计一次。"""
    if (
        type(shared_busy_until) is not int
        or type(streak) is not int
        or not 0 <= streak <= 4
        or q_before + delta < 0
        or lane not in ("bulk", "realtime")
        or channel not in CHANNEL_SLOT_MS
    ):
        raise ValueError("invalid backlog state")
    slot = CHANNEL_SLOT_MS[channel]
    q_after = q_before + delta
    base = max(now, cooldown, shared_busy_until)
    ahead = max(q_after - 1, 0)
    bias = 12000 if ahead > 0 or shared_busy_until > now else 0
    interleave = 4 - streak + 4 * ahead if lane == "bulk" else ahead // 4
    return q_after, base + q_after * slot, base + bias + (ahead + interleave) * slot


def within(scope: str, count: int, size: int) -> bool:
    n, b = LIMITS[scope]
    return 0 <= count <= n and 0 <= size <= b


_LOCK = text("""
    INSERT INTO notify_bucket_backlog(scope_kind,scope_id) VALUES (:kind,:id)
    ON CONFLICT (scope_kind,scope_id) DO UPDATE
    SET queued_count=notify_bucket_backlog.queued_count
""")
_SNAPSHOT = text("""
    WITH moment AS MATERIALIZED (SELECT clock_timestamp() AS t),
    live AS MATERIALIZED (
      SELECT o.app_id,l.provider_bucket_id AS bucket,l.queued_bytes AS bytes,
             l.order_id=CAST(:oid AS uuid) AS own
      FROM notify_leg l JOIN notify_order o USING(order_id)
      WHERE l.channel<>'sms' AND l.status IN ('ready','executing')
    ), totals AS (
      SELECT count(*) AS n,coalesce(sum(bytes),0) AS size,
             count(*) FILTER (WHERE app_id=:aid) AS an,
             coalesce(sum(bytes) FILTER (WHERE app_id=:aid),0) AS ab
      FROM live
    ), buckets AS (
      SELECT bucket,count(*) AS bn,sum(bytes) AS bb,
             count(*) FILTER (WHERE own AND app_id=:aid) AS own_n,
             sum(bytes) FILTER (WHERE own AND app_id=:aid) AS own_bytes
      FROM live WHERE bucket=ANY(CAST(:buckets AS text[])) GROUP BY bucket
    )
    SELECT totals.*,i.bucket,coalesce(b.bn,0) AS bn,coalesce(b.bb,0) AS bb,b.own_n,b.own_bytes,
       ceil(extract(epoch FROM t)*1000)::bigint AS ms,
       ceil(extract(epoch FROM greatest(t,p.cooldown_until))*1000)::bigint AS cool,
       ceil(extract(epoch FROM greatest(t,(SELECT max(active_lease_until)
              FROM notify_target_pacer WHERE active_attempt_id IS NOT NULL)))*1000)::bigint AS busy,
       c.realtime_streak AS streak, p.recent_starts_ms AS recent
    FROM unnest(CAST(:buckets AS text[])) AS i(bucket)
    CROSS JOIN totals CROSS JOIN moment JOIN notify_dispatch_cursor c
      ON c.queue_name='channel' AND c.max_inflight=1
    LEFT JOIN buckets b ON b.bucket=i.bucket
    LEFT JOIN notify_target_pacer p ON p.provider_bucket_id=i.bucket
    ORDER BY i.bucket
""")
_STORE = text("""
    UPDATE notify_bucket_backlog SET queued_count=:n, queued_bytes=:size,
           next_slot_at=:slot, cooldown_until=:cool
    WHERE scope_kind=:kind AND scope_id=:id
""")


def _time(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, UTC)


@dataclass(frozen=True, slots=True)
class Demand:
    bucket: str
    channel: str
    size: int
    expires: datetime


class _Projection(NamedTuple):
    queued: int
    size: int
    slot: int
    cool: int


def _cooldown(now: int, existing: int, starts: list[int] | None) -> int:
    recent = [t for t in starts or [] if t > now - 60000]
    if any(t > now for t in recent):
        raise busy()
    return max(existing, min(recent) + 60000) if len(recent) >= 18 else existing


async def admit(
    db: AsyncConnection,
    app_id: int,
    lane: str,
    entries: list[Demand],
    *,
    order_id: UUID | None = None,
) -> datetime:
    """整单共用一份快照。预览模拟增加，写入核对本事务已激活的腿，避免重复计数。"""
    grouped: defaultdict[str, list[Demand]] = defaultdict(list)
    for entry in entries:
        if entry.size <= 0:
            raise busy()
        grouped[entry.bucket].append(entry)
    if not grouped:
        raise busy()
    buckets = sorted(grouped)
    shared = (("global", "all"), ("app", str(app_id).zfill(20)))
    keys = [*shared, *(("bucket", bucket) for bucket in buckets)]
    writing = order_id is not None
    if writing:
        await db.execute(_LOCK, [{"kind": k, "id": i} for k, i in keys])
    await require_capacity(db)
    rows = (await db.execute(_SNAPSHOT, {"aid": app_id, "buckets": buckets, "oid": order_id})).all()
    if len(rows) != len(buckets):
        raise busy()
    total = sum(e.size for e in entries)
    projections: dict[tuple[str, str], _Projection] = {}
    latest = 0
    for row in rows:
        group = grouped[row.bucket]
        channel = group[0].channel
        volume = sum(e.size for e in group)
        if any(e.channel != channel for e in group):
            raise busy()
        if writing and (row.own_n, row.own_bytes) != (len(group), volume):
            raise busy()
        cool = _cooldown(row.ms, row.cool, row.recent)
        start = 0
        for key, n, size, demand, extra in (
            (shared[0], row.n, row.size, len(entries), total),
            (shared[1], row.an, row.ab, len(entries), total),
            (("bucket", row.bucket), row.bn, row.bb, len(group), volume),
        ):
            count, slot, predicted = position(
                row.ms, cool, row.busy, n, 0 if writing else demand, lane, row.streak, channel
            )
            amount = size if writing else size + extra
            if not within(key[0], count, amount):
                raise busy()
            start = max(start, predicted)
            # 共享投影覆盖所有桶的最晚时隙，不能被最后一个较快的桶改早。
            if writing:
                previous = projections.get(key, _Projection(0, 0, 0, 0))
                projections[key] = _Projection(
                    count, amount, max(slot, previous.slot), max(cool, previous.cool)
                )
        if _time(start) >= min(e.expires for e in group):
            raise ApiError(429, "BACKLOG_EXCEEDS_TTL", "队列等待将超过有效期", None)
        latest = max(latest, start)
    if writing:
        await db.execute(
            _STORE,
            [
                {"kind": k, "id": i, "n": n, "size": size, "slot": _time(slot), "cool": _time(cool)}
                for (k, i), (n, size, slot, cool) in projections.items()
            ],
        )
    return _time(latest)


async def refresh(db: AsyncConnection) -> int:
    """更新已释放的投影。新增始终在锁内重算，巡检与并行受理冲突时让行。"""
    table = await db.scalar(
        text("""
        SELECT true FROM notify_bucket_backlog
        WHERE scope_kind='global' AND scope_id='all' FOR UPDATE SKIP LOCKED
    """)
    )
    if not table:
        return 0
    return int(
        await db.scalar(
            text("""
    WITH live AS MATERIALIZED (
        SELECT v.kind,v.ident,count(*) AS n,sum(l.queued_bytes) AS size
          FROM notify_leg l JOIN notify_order o USING(order_id)
          CROSS JOIN LATERAL (VALUES('global','all'),('app',lpad(o.app_id::text,20,'0')),
                      ('bucket',l.provider_bucket_id)) v(kind,ident)
         WHERE l.channel<>'sms' AND l.status IN ('ready','executing')
         GROUP BY v.kind,v.ident
    ), changed AS (
        SELECT b.scope_kind,b.scope_id,coalesce(a.n,0) AS n,coalesce(a.size,0) AS size
          FROM notify_bucket_backlog b LEFT JOIN live a
            ON b.scope_kind=a.kind AND b.scope_id=a.ident
         WHERE (b.queued_count,b.queued_bytes) IS DISTINCT FROM
               (coalesce(a.n,0),coalesce(a.size,0))
         ORDER BY CASE b.scope_kind WHEN 'global' THEN 1 WHEN 'app' THEN 2 ELSE 3 END,
                  b.scope_id LIMIT 64 FOR UPDATE OF b SKIP LOCKED
    ), fixed AS (
        UPDATE notify_bucket_backlog b
           SET queued_count=c.n,queued_bytes=c.size,
               next_slot_at=CASE WHEN c.n=0 THEN now() ELSE b.next_slot_at END
          FROM changed c WHERE b.scope_kind=c.scope_kind AND b.scope_id=c.scope_id RETURNING 1
    ) SELECT count(*) FROM fixed
    """)
        )
        or 0
    )
