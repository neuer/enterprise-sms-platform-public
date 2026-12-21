"""在统一的准入锁次序下从实际分腿重算三级积压，不信任缓存投影。"""

from __future__ import annotations

from datetime import UTC, datetime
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
    totals AS (
      SELECT count(*) AS n,coalesce(sum(l.queued_bytes),0) AS size,
             count(*) FILTER (WHERE o.app_id=:aid) AS an,
             coalesce(sum(l.queued_bytes) FILTER (WHERE o.app_id=:aid),0) AS ab,
             count(*) FILTER (WHERE l.provider_bucket_id=:bucket) AS bn,
             coalesce(sum(l.queued_bytes) FILTER (WHERE l.provider_bucket_id=:bucket),0) AS bb
      FROM notify_leg l JOIN notify_order o USING(order_id)
      WHERE l.channel<>'sms' AND l.status IN ('ready','executing')
        AND l.leg_id IS DISTINCT FROM CAST(:lid AS uuid)
    )
    SELECT totals.*,ceil(extract(epoch FROM t)*1000)::bigint AS ms,
       ceil(extract(epoch FROM greatest(t,p.cooldown_until))*1000)::bigint AS cool,
       ceil(extract(epoch FROM greatest(t,(SELECT max(active_lease_until)
              FROM notify_target_pacer WHERE active_attempt_id IS NOT NULL)))*1000)::bigint AS busy,
       c.realtime_streak AS streak, p.recent_starts_ms AS recent
    FROM totals CROSS JOIN moment JOIN notify_dispatch_cursor c
      ON c.queue_name='channel' AND c.max_inflight=1
    LEFT JOIN notify_target_pacer p ON p.provider_bucket_id=:bucket
""")
_STORE = text("""
    UPDATE notify_bucket_backlog SET queued_count=:n, queued_bytes=:size,
           next_slot_at=:slot, cooldown_until=:cool
    WHERE scope_kind=:kind AND scope_id=:id
""")


def _time(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, UTC)


async def admit(
    db: AsyncConnection,
    app_id: int,
    lane: str,
    bucket: str,
    size: int,
    expires: datetime,
    *,
    leg_id: UUID | None = None,
    channel: str = "wecom_app",
    other: tuple[tuple[str, int], ...] = (),
) -> datetime:
    """受理在幂等认领之后加锁。预览只读。容量、时间或游标不满足一律拒绝。"""
    keys = (("global", "all"), ("app", str(app_id).zfill(20)), ("bucket", bucket))
    if leg_id is not None:
        for kind, ident in keys:
            await db.execute(_LOCK, {"kind": kind, "id": ident})
    await require_capacity(db)
    row = (
        await db.execute(_SNAPSHOT, {"aid": app_id, "bucket": bucket, "lid": leg_id})
    ).one_or_none()
    if row is None or size <= 0:
        raise busy()
    cool = row.cool
    recent = [t for t in row.recent or [] if t > row.ms - 60000]
    if any(t > row.ms for t in recent):
        raise busy()
    if len(recent) >= 18:
        cool = max(cool, min(recent) + 60000)
    starts = []
    dimensions = ((row.n, row.size), (row.an, row.ab), (row.bn, row.bb))
    for (kind, ident), (n, volume) in zip(keys, dimensions, strict=True):
        if other:
            if leg_id is not None:
                raise ValueError("preview only")
            extras = [v for k, v in other if kind != "bucket" or k == bucket]
            n += len(extras)
            volume += sum(extras)
        count, slot, start = position(row.ms, cool, row.busy, n, 1, lane, row.streak, channel)
        if not within(kind, count, volume + size):
            raise busy()
        starts.append(start)
        if leg_id is not None:
            await db.execute(
                _STORE,
                {
                    "n": count,
                    "size": volume + size,
                    "kind": kind,
                    "id": ident,
                    "slot": _time(slot),
                    "cool": _time(cool),
                },
            )
    earliest = _time(max(starts))
    if earliest >= expires:
        raise ApiError(429, "BACKLOG_EXCEEDS_TTL", "队列等待将超过有效期", None)
    return earliest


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
