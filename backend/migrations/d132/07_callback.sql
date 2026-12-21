INSERT INTO public.notify_dispatch_cursor(queue_name, max_inflight) VALUES ('callback', 200);
CREATE UNIQUE INDEX uq_notify_one_callback_work ON public.notify_outbox(resource_id) WHERE kind = 'notify_callback';
CREATE INDEX idx_notify_lost_callback ON public.notify_callback_task(lease_until, task_id) WHERE status = 'delivering';
GRANT SELECT, UPDATE(status, lease_id, lease_until, lease_epoch, invoke_started_at, retry_count, next_retry_at, finished_at, closed_reason)
 ON public.notify_callback_task TO sms_notify_writer;
GRANT SELECT, UPDATE(status, lease_id, not_before, next_check_at) ON public.notify_outbox TO sms_notify_writer;
GRANT SELECT(task_id, status, lease_until, next_retry_at) ON public.notify_callback_task TO sms_scheduler;

CREATE FUNCTION public.notify_callback_config_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF TG_OP = 'DELETE' OR NEW.app_id <> OLD.app_id OR NEW.config_version <> OLD.config_version + 1
     OR NEW.callback_key_version < OLD.callback_key_version
     OR (NEW.secret_cipher_sha256 <> OLD.secret_cipher_sha256 AND NEW.callback_key_version <= OLD.callback_key_version) THEN
    RAISE check_violation;
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.notify_callback_config_guard() FROM PUBLIC;
CREATE TRIGGER callback_config_compare BEFORE UPDATE OR DELETE ON public.notify_app_callback_meta
 FOR EACH ROW EXECUTE FUNCTION public.notify_callback_config_guard();

CREATE FUNCTION public.notify_callback_step(
  op text, tid uuid, lid uuid DEFAULT NULL, epoch bigint DEFAULT NULL,
  config_ver bigint DEFAULT NULL, key_ver int DEFAULT NULL, url_hash text DEFAULT NULL, cipher_hash text DEFAULT NULL
) RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
  c public.notify_app_callback_meta%ROWTYPE; x public.notify_callback_task%ROWTYPE; w public.notify_outbox%ROWTYPE;
  t timestamptz; due timestamptz; changed boolean; why text; close_as text; token uuid;
BEGIN
  IF op IS NULL OR NOT ((session_user = 'sms_callback' AND op IN ('claim','begin','ack','retry','permanent'))
     OR (session_user = 'sms_scheduler' AND op = 'reap')) THEN
    RAISE insufficient_privilege;
  END IF;
  SELECT * INTO c FROM public.notify_app_callback_meta WHERE app_id = (SELECT app_id FROM public.notify_callback_task WHERE task_id = tid) FOR SHARE;
  SELECT * INTO STRICT x FROM public.notify_callback_task WHERE task_id = tid FOR UPDATE;
  SELECT * INTO STRICT w FROM public.notify_outbox WHERE kind = 'notify_callback' AND resource_id = tid
     AND generation = x.result_version AND task_seq = 1 FOR UPDATE;
  t := clock_timestamp();
  changed := (NOT COALESCE(c.v2_callback_enabled, false))
    OR (c.app_id, c.config_version, c.callback_key_version, c.url_sha256, c.secret_cipher_sha256)
       IS DISTINCT FROM (x.app_id, x.callback_config_ver, x.callback_key_version, x.url_sha256, x.secret_cipher_sha256);
  IF x.status IN ('dead', 'delivered') THEN RETURN jsonb_build_object('decision', 'closed'); END IF;
  IF op = 'claim' THEN
    IF x.status NOT IN ('pending', 'retrying') OR w.status NOT IN ('leased', 'published')
       OR x.next_retry_at > t OR w.not_before > t THEN
      RETURN jsonb_build_object('decision', 'skip');
    END IF;
  ELSIF op = 'reap' THEN
    IF x.status = 'delivering' AND x.lease_until > t THEN RETURN jsonb_build_object('decision', 'skip'); END IF;
    IF x.status <> 'delivering' AND w.expires_at > t AND NOT changed THEN
      IF w.status IN ('leased', 'published') AND w.next_check_at <= t THEN
        UPDATE public.notify_outbox SET status = 'ready', lease_id = NULL, next_check_at = GREATEST(t, x.next_retry_at)
         WHERE id = w.id AND status = w.status AND lease_epoch = w.lease_epoch;
        IF NOT FOUND THEN RAISE serialization_failure; END IF;
        RETURN jsonb_build_object('decision', 'republish');
      END IF;
      RETURN jsonb_build_object('decision', 'skip');
    END IF;
  ELSE
    IF x.status <> 'delivering' OR (x.lease_id, x.lease_epoch) IS DISTINCT FROM (lid, epoch)
       OR x.lease_until <= t THEN
      RETURN jsonb_build_object('decision', 'stale');
    END IF;
    IF op = 'begin' AND x.invoke_started_at IS NOT NULL THEN RETURN jsonb_build_object('decision', 'already_started'); END IF;
    IF op IN ('ack', 'retry', 'permanent') AND x.invoke_started_at IS NULL THEN RAISE check_violation; END IF;
  END IF;
  IF op = 'ack' THEN
    close_as := 'delivered';
  ELSIF changed THEN
    why := 'CONFIG_CHANGED';
  ELSIF t >= w.expires_at THEN
    why := 'DEADLINE';
  ELSIF op = 'permanent' THEN
    why := 'PERMANENT';
  ELSIF op = 'claim' THEN
    token := gen_random_uuid();
    UPDATE public.notify_callback_task SET status = 'delivering', lease_id = token, lease_epoch = lease_epoch + 1,
           lease_until = LEAST(t + interval '30 seconds', w.expires_at), next_retry_at = NULL WHERE task_id = tid;
    RETURN jsonb_build_object('decision','claimed','lease_id',token,'lease_epoch',x.lease_epoch+1,
      'lease_until',LEAST(t + interval '30 seconds', w.expires_at),'app_id',x.app_id,'config_version',x.callback_config_ver,
      'callback_key_version',x.callback_key_version);
  ELSIF op = 'begin' THEN
    IF (config_ver, key_ver, url_hash, cipher_hash) IS DISTINCT FROM
       (x.callback_config_ver, x.callback_key_version::int, x.url_sha256::text, x.secret_cipher_sha256::text) THEN
      RAISE insufficient_privilege;
    END IF;
    UPDATE public.notify_callback_task SET invoke_started_at = t WHERE task_id = tid;
    RETURN jsonb_build_object('decision','invoke','config_version',x.callback_config_ver,
      'callback_key_version',x.callback_key_version,'lease_until',x.lease_until,
      'body',jsonb_build_object('task_id',x.task_id,'order_id',x.order_id,'event_kind',x.event_kind,
       'result_version',x.result_version,'overall_status',x.overall_status,'reason_code',x.reason_code,
       'created_at',to_char(x.created_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"')));
  ELSIF x.retry_count >= 5 THEN
    why := 'RETRY_EXHAUSTED';
  ELSE
    due := t + make_interval(mins => (ARRAY[1,5,15,60,240])[x.retry_count + 1]);
    IF due >= w.expires_at THEN why := 'DEADLINE'; ELSE close_as := 'retrying'; END IF;
  END IF;
  IF why IS NOT NULL THEN close_as := 'dead'; END IF;
  UPDATE public.notify_callback_task
     SET status = close_as, lease_id = NULL, lease_until = NULL, invoke_started_at = NULL,
         retry_count = retry_count + (close_as = 'retrying')::int, closed_reason = why,
         next_retry_at = CASE WHEN close_as = 'retrying' THEN due END,
         finished_at = CASE WHEN close_as <> 'retrying' THEN t END
   WHERE task_id = tid AND status = x.status AND lease_epoch = x.lease_epoch AND lease_id IS NOT DISTINCT FROM x.lease_id;
  IF NOT FOUND THEN RAISE serialization_failure; END IF;
  UPDATE public.notify_outbox
     SET status = CASE WHEN close_as = 'retrying' THEN 'ready' WHEN why = 'DEADLINE' THEN 'expired' ELSE 'done' END,
         not_before = CASE WHEN close_as = 'retrying' THEN due ELSE not_before END,
         next_check_at = CASE WHEN close_as = 'retrying' THEN due ELSE t END, lease_id = NULL
   WHERE id = w.id AND status IN ('ready', 'leased', 'published') AND lease_epoch = w.lease_epoch;
  IF NOT FOUND THEN RAISE serialization_failure; END IF;
  RETURN jsonb_build_object('decision', close_as, 'reason', why, 'retry_at', CASE WHEN close_as = 'retrying' THEN due END);
END $$;
ALTER FUNCTION public.notify_callback_step(text, uuid, uuid, bigint, bigint, int, text, text) OWNER TO sms_notify_writer;
REVOKE ALL ON FUNCTION public.notify_callback_step(text, uuid, uuid, bigint, bigint, int, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.notify_callback_step(text, uuid, uuid, bigint, bigint, int, text, text) TO sms_callback, sms_scheduler;

-- 新增触发器独立撤销 v2，绝不改变既有 v1 触发器或回调任务。
-- 仅从两个固定的 UPDATE 触发点进入，不向任何登录角色授予 EXECUTE。
CREATE FUNCTION public.notify_callback_invalidate() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE t timestamptz := clock_timestamp();
BEGIN
  IF TG_OP <> 'UPDATE' OR TG_WHEN <> 'AFTER' OR TG_LEVEL <> 'ROW' THEN
    RAISE insufficient_privilege;
  END IF;
  IF TG_RELID = 'public.app'::regclass THEN
    UPDATE public.notify_app_callback_meta
       SET v2_callback_enabled=false,config_version=config_version+1
     WHERE app_id=OLD.id AND v2_callback_enabled;
  ELSIF TG_RELID = 'public.notify_app_callback_meta'::regclass THEN
    WITH pending AS MATERIALIZED (
       SELECT task_id FROM public.notify_callback_task
        WHERE app_id=OLD.app_id AND callback_config_ver<NEW.config_version
          AND status IN ('pending','retrying','delivering') AND invoke_started_at IS NULL
        ORDER BY task_id FOR UPDATE
    ), closed AS (
       UPDATE public.notify_callback_task c
          SET status='dead',closed_reason='CONFIG_CHANGED',next_retry_at=NULL,finished_at=t,
              lease_id=NULL,lease_until=NULL
         FROM pending p WHERE c.task_id=p.task_id
       RETURNING c.task_id,c.result_version
    )
    UPDATE public.notify_outbox w SET status='done',lease_id=NULL,next_check_at=t
      FROM closed c WHERE w.kind='notify_callback' AND w.resource_id=c.task_id
       AND w.generation=c.result_version AND w.task_seq=1
       AND w.status IN ('ready','leased','published');
  ELSE
    RAISE insufficient_privilege;
  END IF;
  RETURN NEW;
END $$;
ALTER FUNCTION public.notify_callback_invalidate() OWNER TO sms_notify_writer;
REVOKE ALL ON FUNCTION public.notify_callback_invalidate() FROM PUBLIC;
CREATE TRIGGER notify_invalidate_app AFTER UPDATE OF callback_url,callback_secret_enc,status ON public.app
 FOR EACH ROW WHEN (OLD.callback_url IS DISTINCT FROM NEW.callback_url
                 OR OLD.callback_secret_enc IS DISTINCT FROM NEW.callback_secret_enc
                 OR (OLD.status=1 AND NEW.status<>1))
 EXECUTE FUNCTION public.notify_callback_invalidate();
CREATE TRIGGER notify_invalidate_meta AFTER UPDATE ON public.notify_app_callback_meta
 FOR EACH ROW EXECUTE FUNCTION public.notify_callback_invalidate();
