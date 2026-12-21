BEGIN;
SET LOCAL lock_timeout='200ms';
DO $hold$
BEGIN
  PERFORM 1 FROM public.notify_dispatch_cursor WHERE queue_name='callback' FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'callback cursor absent'; END IF;
END $hold$;
WITH todo AS MATERIALIZED (
  SELECT o.id FROM public.notify_outbox o
  WHERE o.kind='notify_callback' AND o.status='ready'
    AND o.task_seq=1 AND o.not_before <= statement_timestamp() AND o.next_check_at <= statement_timestamp()
    AND o.expires_at > statement_timestamp()
  ORDER BY o.not_before, o.id
  LIMIT (
    SELECT GREATEST(0, c.max_inflight - count(q.id))
      FROM public.notify_dispatch_cursor c
      LEFT JOIN public.notify_outbox q ON q.kind='notify_callback' AND q.status IN ('leased','published')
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
RETURNING o.id, o.resource_id, o.generation, o.task_seq, o.lease_id, o.lease_epoch;
COMMIT;
