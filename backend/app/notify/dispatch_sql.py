"""锁游标后独立语句领取，使用 READ COMMITTED 的最新快照。"""

from sqlalchemy import text

CHANNEL_PICK = text("""
WITH choice AS MATERIALIZED (
  SELECT w.id FROM public.notify_outbox w CROSS JOIN public.notify_dispatch_cursor c
  WHERE c.queue_name='channel' AND w.kind='channel_attempt' AND w.status='ready'
    AND w.next_check_at <= statement_timestamp() AND w.not_before <= statement_timestamp()
    AND w.expires_at > statement_timestamp()
    AND (SELECT count(*) FROM public.notify_outbox q
         WHERE q.kind='channel_attempt'
           AND q.status IN ('leased','published')) < c.max_inflight
  ORDER BY (w.priority_weight = CASE WHEN c.realtime_streak < 4 THEN 4 ELSE 1 END) DESC,
           w.not_before, w.created_at, w.id
  LIMIT 1 FOR UPDATE OF w SKIP LOCKED
), taken AS (
  UPDATE public.notify_outbox x
     SET status='leased', lease_id=gen_random_uuid(), lease_epoch=x.lease_epoch+1,
         publish_attempts=x.publish_attempts+1,
         next_check_at=clock_timestamp()+interval '30 seconds'
    FROM choice WHERE x.id=choice.id AND x.status='ready' AND x.expires_at > clock_timestamp()
  RETURNING x.id, x.resource_id, x.generation, x.task_seq, x.priority_weight,
            x.lease_id, x.lease_epoch
), turn AS (
  UPDATE public.notify_dispatch_cursor c
     SET updated_at=clock_timestamp(),
         realtime_streak=CASE WHEN t.priority_weight=4
                                THEN LEAST(4, c.realtime_streak+1) ELSE 0 END
    FROM taken t WHERE c.queue_name='channel' RETURNING c.realtime_streak
)
SELECT t.*, turn.realtime_streak FROM taken t CROSS JOIN turn
""")
CALLBACK_PICK = text("""
WITH todo AS MATERIALIZED (
  SELECT o.id FROM public.notify_outbox o
  WHERE o.kind='notify_callback' AND o.status='ready'
    AND o.task_seq=1 AND o.not_before <= statement_timestamp()
    AND o.next_check_at <= statement_timestamp()
    AND o.expires_at > statement_timestamp()
  ORDER BY o.not_before, o.id
  LIMIT (
    SELECT LEAST(1, GREATEST(0, c.max_inflight - count(q.id)))
      FROM public.notify_dispatch_cursor c
      LEFT JOIN public.notify_outbox q ON q.kind='notify_callback'
           AND q.status IN ('leased','published')
     WHERE c.queue_name='callback'
     GROUP BY c.max_inflight
  )
  FOR UPDATE OF o SKIP LOCKED
)
UPDATE public.notify_outbox o
   SET status='leased', lease_id=gen_random_uuid(),
       lease_epoch=o.lease_epoch+1, publish_attempts=o.publish_attempts+1,
       next_check_at=clock_timestamp()+interval '30 seconds'
  FROM todo WHERE o.id=todo.id AND o.status='ready' AND o.expires_at > clock_timestamp()
RETURNING o.id, o.resource_id, o.generation, o.task_seq, o.lease_id, o.lease_epoch
""")
