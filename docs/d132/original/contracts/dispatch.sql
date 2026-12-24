BEGIN;
SET LOCAL lock_timeout='200ms';
DO $gate$
BEGIN
  PERFORM 1 FROM public.notify_dispatch_cursor WHERE queue_name='channel' FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'channel cursor absent'; END IF;
END $gate$;
WITH choice AS MATERIALIZED (
  SELECT w.id FROM public.notify_outbox w CROSS JOIN public.notify_dispatch_cursor c
  WHERE c.queue_name='channel' AND w.kind='channel_attempt' AND w.status='ready'
    AND w.next_check_at <= statement_timestamp() AND w.not_before <= statement_timestamp()
    AND w.expires_at > statement_timestamp()
    AND (SELECT count(*) FROM public.notify_outbox q WHERE q.kind='channel_attempt' AND q.status IN ('leased','published')) < c.max_inflight
  ORDER BY (w.priority_weight = CASE WHEN c.realtime_streak < 4 THEN 4 ELSE 1 END) DESC, w.not_before, w.created_at, w.id
  LIMIT 1 FOR UPDATE OF w
), taken AS (
  UPDATE public.notify_outbox x
     SET status='leased', lease_id=gen_random_uuid(), lease_epoch=x.lease_epoch+1,
         publish_attempts=x.publish_attempts+1, next_check_at=clock_timestamp()+interval '30 seconds'
    FROM choice WHERE x.id=choice.id AND x.status='ready' AND x.expires_at > clock_timestamp()
  RETURNING x.id, x.resource_id, x.generation, x.task_seq, x.priority_weight, x.lease_id, x.lease_epoch
), turn AS (
  UPDATE public.notify_dispatch_cursor c
     SET updated_at=clock_timestamp(),
         realtime_streak=CASE WHEN t.priority_weight=4 THEN LEAST(4, c.realtime_streak+1) ELSE 0 END
    FROM taken t WHERE c.queue_name='channel' RETURNING c.realtime_streak
)
SELECT t.*, turn.realtime_streak FROM taken t CROSS JOIN turn;
COMMIT;
