GRANT SELECT ON public.notify_order, public.notify_leg, public.notify_leg_target_secret, public.notify_leg_attempt,
 public.notify_target_pacer, public.notify_outbox TO sms_channel_definer;
GRANT UPDATE(updated_at) ON public.notify_order TO sms_channel_definer;
GRANT UPDATE(status, lease_id, lease_epoch, lease_until, updated_at) ON public.notify_leg TO sms_channel_definer;
GRANT INSERT, UPDATE(invoke_started_at, finished_at, renew_count, current_phase, outcome, reason_code, provider_ref, cooldown_until, version)
 ON public.notify_leg_attempt TO sms_channel_definer;
GRANT INSERT ON public.notify_channel_attempt_evidence TO sms_channel_definer;
GRANT UPDATE(active_attempt_id, active_lease_until, last_started_at, last_finished_at, cooldown_until, recent_starts_ms, updated_at)
 ON public.notify_target_pacer TO sms_channel_definer;
GRANT UPDATE(status, lease_id, not_before, next_check_at) ON public.notify_outbox TO sms_channel_definer;

CREATE FUNCTION public.claim_channel_task(p_outbox_id uuid, p_resource_id uuid, p_generation int, p_worker_id varchar(64))
RETURNS TABLE(
  attempt_id uuid, leg_id uuid, lease_id uuid, lease_epoch bigint, lease_until timestamptz,
  channel varchar(16), provider_bucket_id varchar(64), app_id bigint, order_id uuid, recipient_ref varchar(64),
  target_ciphertext bytea, wrapped_target_dek bytea, target_nonce bytea, aad_version smallint, enc_key_version smallint,
  key_id varchar(32), policy_version bigint, owner_auth_generation bigint, hard_deadline timestamptz
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE l public.notify_leg%ROWTYPE; o public.notify_order%ROWTYPE; w public.notify_outbox%ROWTYPE;
 a record; t timestamptz; lid uuid := gen_random_uuid(); aid uuid := gen_random_uuid();
BEGIN
  IF session_user <> 'sms_channel' OR p_worker_id IS NULL OR p_worker_id !~ '^[a-zA-Z0-9_.-]{1,64}$' THEN
    RAISE insufficient_privilege;
  END IF;
  SELECT * INTO w FROM public.notify_outbox x
   WHERE x.id = p_outbox_id AND x.kind = 'channel_attempt'
     AND x.resource_id = p_resource_id AND x.generation = p_generation AND x.status IN ('leased', 'published');
  IF NOT FOUND THEN RETURN; END IF;
  PERFORM public.lock_notify_authority(p_resource_id);
  SELECT h.* INTO o FROM public.notify_order h JOIN public.notify_leg g ON g.order_id = h.order_id
   WHERE g.leg_id = p_resource_id FOR SHARE OF h;
  SELECT * INTO l FROM public.notify_leg g
   WHERE g.leg_id = p_resource_id AND g.activation_generation = p_generation
     AND g.status = 'ready' AND g.channel <> 'sms' FOR UPDATE;
  IF NOT FOUND OR EXISTS (
    SELECT FROM public.notify_leg_attempt z
     WHERE z.leg_id = p_resource_id AND (z.finished_at IS NULL OR z.outcome = 'unknown_after_invoke')
  ) THEN RETURN; END IF;
  IF NOT EXISTS (SELECT FROM public.notify_leg_target_secret s WHERE s.leg_id = l.leg_id) THEN
    RAISE EXCEPTION 'MISSING_ENVELOPE';
  END IF;
  INSERT INTO public.notify_leg_attempt(
    attempt_id, leg_id, lease_epoch, provider_bucket_id, current_phase, outbox_id, generation, task_seq, worker_id, lease_id
  ) VALUES (aid, l.leg_id, l.lease_epoch + 1, l.provider_bucket_id, 'claimed', w.id, w.generation, w.task_seq, p_worker_id, lid);
  SELECT * INTO STRICT w FROM public.notify_outbox x
   WHERE x.id = p_outbox_id AND x.kind = 'channel_attempt'
     AND x.resource_id = p_resource_id AND x.generation = p_generation AND x.status IN ('leased', 'published') FOR UPDATE;
  SELECT * INTO a FROM public.verify_channel_leg_live_auth(l.leg_id);
  t := clock_timestamp();
  IF NOT a.is_allowed OR t >= LEAST(a.hard_deadline, w.expires_at) OR t < w.not_before THEN
    RAISE insufficient_privilege;
  END IF;
  UPDATE public.notify_leg g
     SET status = 'executing', lease_id = lid, lease_epoch = g.lease_epoch + 1,
         lease_until = LEAST(t + interval '30 seconds', a.hard_deadline, w.expires_at), updated_at = t
   WHERE g.leg_id = l.leg_id RETURNING g.* INTO l;
  RETURN QUERY
    SELECT aid, l.leg_id, lid, l.lease_epoch, l.lease_until, l.channel, l.provider_bucket_id,
           o.app_id, o.order_id, s.recipient_ref, s.target_ciphertext, s.wrapped_target_dek, s.target_nonce,
           s.aad_version, s.enc_key_version, s.key_id, o.policy_version, o.owner_auth_generation, LEAST(a.hard_deadline, w.expires_at)
      FROM public.notify_leg_target_secret s WHERE s.leg_id = l.leg_id;
END $$;

CREATE FUNCTION public.renew_channel_lease(p_leg_id uuid, p_lease_id uuid, p_lease_epoch bigint)
RETURNS timestamptz LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE l public.notify_leg%ROWTYPE; z public.notify_leg_attempt%ROWTYPE; a record; end_at timestamptz;
BEGIN
  IF session_user <> 'sms_channel' THEN RAISE insufficient_privilege; END IF;
  PERFORM public.lock_notify_authority(p_leg_id);
  PERFORM 1 FROM public.notify_order h JOIN public.notify_leg g USING (order_id) WHERE g.leg_id = p_leg_id FOR SHARE OF h;
  SELECT * INTO STRICT l FROM public.notify_leg
   WHERE leg_id = p_leg_id AND status = 'executing' AND lease_id = p_lease_id AND lease_epoch = p_lease_epoch FOR UPDATE;
  SELECT * INTO STRICT z FROM public.notify_leg_attempt
   WHERE leg_id = p_leg_id AND lease_epoch = p_lease_epoch
     AND lease_id = p_lease_id AND renew_count < 2 AND current_phase = 'claimed' FOR UPDATE;
  SELECT * INTO a FROM public.verify_channel_leg_live_auth(p_leg_id);
  SELECT LEAST(l.lease_until + interval '15 seconds', a.hard_deadline, x.expires_at)
    INTO end_at FROM public.notify_outbox x WHERE x.id = z.outbox_id AND x.status IN ('leased', 'published');
  IF NOT a.is_allowed OR end_at IS NULL OR clock_timestamp() >= l.lease_until OR end_at <= l.lease_until THEN
    RAISE no_data_found;
  END IF;
  UPDATE public.notify_leg_attempt SET renew_count = renew_count + 1 WHERE attempt_id = z.attempt_id;
  UPDATE public.notify_leg SET lease_until = end_at WHERE leg_id = p_leg_id;
  RETURN end_at;
END $$;

CREATE FUNCTION public.begin_channel_invoke(p_leg_id uuid, p_lease_id uuid, p_lease_epoch bigint, p_attempt_id uuid)
RETURNS TABLE(decision text, invoke_started_at timestamptz, hard_deadline timestamptz, retry_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE l public.notify_leg%ROWTYPE; z public.notify_leg_attempt%ROWTYPE; p public.notify_target_pacer%ROWTYPE;
 w public.notify_outbox%ROWTYPE; a record; t timestamptz; ms bigint; recent bigint[]; due timestamptz; cutoff timestamptz;
BEGIN
  IF session_user <> 'sms_channel' THEN RAISE insufficient_privilege; END IF;
  PERFORM public.lock_notify_authority(p_leg_id);
  PERFORM 1 FROM public.notify_order h JOIN public.notify_leg g USING (order_id) WHERE g.leg_id = p_leg_id FOR SHARE OF h;
  SELECT * INTO STRICT l FROM public.notify_leg
   WHERE leg_id = p_leg_id AND lease_id = p_lease_id AND lease_epoch = p_lease_epoch AND status = 'executing' FOR UPDATE;
  SELECT * INTO STRICT z FROM public.notify_leg_attempt x
   WHERE x.attempt_id = p_attempt_id AND x.leg_id = p_leg_id AND x.lease_id = p_lease_id
     AND x.lease_epoch = p_lease_epoch AND x.generation = l.activation_generation FOR UPDATE;
  IF z.current_phase <> 'claimed' OR EXISTS (
    SELECT FROM public.notify_leg_attempt h
     WHERE h.leg_id = p_leg_id AND h.invoke_started_at IS NOT NULL AND (h.finished_at IS NULL OR h.outcome = 'unknown_after_invoke')
  ) THEN RAISE unique_violation; END IF;
  SELECT * INTO STRICT p FROM public.notify_target_pacer WHERE provider_bucket_id = l.provider_bucket_id FOR UPDATE;
  SELECT * INTO STRICT w FROM public.notify_outbox
   WHERE id = z.outbox_id AND resource_id = l.leg_id
     AND kind = 'channel_attempt' AND task_seq = z.task_seq AND generation = z.generation AND status IN ('leased', 'published') FOR UPDATE;
  SELECT * INTO a FROM public.verify_channel_leg_live_auth(p_leg_id);
  t := clock_timestamp(); cutoff := LEAST(l.lease_until, w.expires_at, a.hard_deadline);
  IF NOT a.is_allowed THEN RAISE insufficient_privilege; END IF;
  IF t >= cutoff OR t < w.not_before THEN RAISE no_data_found; END IF;
  ms := floor(extract(epoch FROM t) * 1000)::bigint;
  SELECT COALESCE(array_agg(n ORDER BY n), '{}'::bigint[]) INTO recent FROM unnest(p.recent_starts_ms) n WHERE n > ms - 60000;
  due := GREATEST(
    p.cooldown_until,
    CASE WHEN recent[cardinality(recent)] > ms THEN to_timestamp(recent[cardinality(recent)] / 1000.0) END,
    CASE WHEN cardinality(recent) >= 18 THEN to_timestamp((recent[1] + 60000) / 1000.0) END,
    CASE WHEN p.active_attempt_id IS NOT NULL THEN t + interval '1 second' END
  );
  IF due > t THEN
    UPDATE public.notify_leg_attempt
       SET current_phase = 'finished', outcome = 'deferred_before_invoke', finished_at = t, reason_code = 'PACER_DEFERRED'
     WHERE attempt_id = p_attempt_id;
    UPDATE public.notify_leg
       SET status = CASE WHEN due >= LEAST(w.expires_at, a.hard_deadline) THEN 'expired' ELSE 'ready' END,
           lease_id = NULL, lease_until = NULL, updated_at = t
     WHERE leg_id = p_leg_id;
    UPDATE public.notify_outbox
       SET status = CASE WHEN due >= LEAST(w.expires_at, a.hard_deadline) THEN 'expired' ELSE 'ready' END,
           not_before = due, next_check_at = due, lease_id = NULL
     WHERE id = w.id;
    RETURN QUERY SELECT CASE WHEN due >= LEAST(w.expires_at, a.hard_deadline) THEN 'expired' ELSE 'deferred' END, NULL::timestamptz, cutoff, due;
    RETURN;
  END IF;
  UPDATE public.notify_leg_attempt SET current_phase = 'invoke_started', invoke_started_at = t WHERE attempt_id = p_attempt_id;
  INSERT INTO public.notify_channel_attempt_evidence(attempt_id, seq, phase, executor_role, correlation_id)
  VALUES (p_attempt_id, 1, 'invoke_started', session_user, p_attempt_id::text);
  UPDATE public.notify_target_pacer
     SET active_attempt_id = p_attempt_id, active_lease_until = cutoff, last_started_at = t,
         recent_starts_ms = array_append(recent, ms), updated_at = t
   WHERE provider_bucket_id = l.provider_bucket_id;
  RETURN QUERY SELECT 'invoke'::text, t, cutoff, NULL::timestamptz;
END $$;

CREATE FUNCTION public.finish_channel_attempt(
  p_leg_id uuid, p_lease_id uuid, p_lease_epoch bigint, p_attempt_id uuid,
  p_outcome varchar(32), p_reason_code varchar(48), p_provider_ref varchar(128), p_detail_digest char(64)
)
RETURNS TABLE(final_leg_status varchar(24), cooldown_until timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE l public.notify_leg%ROWTYPE; z public.notify_leg_attempt%ROWTYPE; p public.notify_target_pacer%ROWTYPE;
 t timestamptz; until_ts timestamptz; result varchar(24); outcome_v text;
BEGIN
  IF session_user <> 'sms_channel' THEN RAISE insufficient_privilege; END IF;
  IF p_outcome IS NULL OR p_reason_code IS NULL OR (p_outcome, p_reason_code) NOT IN (
       ('delivered','VERIFIED_RECEIPT'), ('accepted_by_provider','PROVIDER_OK'), ('rejected_safe','PROVIDER_NOT_ACCEPTED'),
       ('rejected_policy','POLICY_DENIED'), ('rejected_policy','POST_CHECK_FAILED'), ('aborted_pre_socket_stall','LOCAL_STALL'), ('unknown_after_invoke','RESULT_UNKNOWN')
     )
     OR (p_reason_code='POST_CHECK_FAILED' AND p_provider_ref IS NOT NULL)
     OR (p_provider_ref IS NOT NULL AND p_provider_ref !~ '^[a-f0-9]{64}$')
     OR p_detail_digest IS NULL OR p_detail_digest::text !~ '^[a-f0-9]{64}$' THEN
    RAISE invalid_parameter_value;
  END IF;
  SELECT * INTO STRICT l FROM public.notify_leg WHERE leg_id = p_leg_id FOR UPDATE;
  SELECT * INTO STRICT z FROM public.notify_leg_attempt
   WHERE attempt_id = p_attempt_id AND leg_id = p_leg_id
     AND lease_id = p_lease_id AND lease_epoch = p_lease_epoch AND invoke_started_at IS NOT NULL FOR UPDATE;
  SELECT * INTO STRICT p FROM public.notify_target_pacer WHERE provider_bucket_id = z.provider_bucket_id FOR UPDATE;
  IF z.finished_at IS NOT NULL THEN
    IF z.outcome='unknown_after_invoke' AND z.reason_code IS DISTINCT FROM p_reason_code THEN
      INSERT INTO public.notify_channel_attempt_evidence(attempt_id, seq, phase, reason_code, detail_digest, executor_role, correlation_id)
      VALUES (p_attempt_id, 3, 'late_reported', p_reason_code, p_detail_digest, session_user, p_attempt_id::text)
      ON CONFLICT DO NOTHING;
    ELSIF z.reason_code IS DISTINCT FROM p_reason_code OR z.provider_ref IS DISTINCT FROM p_provider_ref THEN
      RAISE unique_violation;
    END IF;
    RETURN QUERY SELECT l.status, z.cooldown_until; RETURN;
  END IF;
  t := clock_timestamp();
  IF l.status <> 'executing' OR (l.lease_id, l.lease_epoch) IS DISTINCT FROM (p_lease_id, p_lease_epoch)
     OR t >= l.lease_until OR p.active_attempt_id IS DISTINCT FROM p_attempt_id THEN
    INSERT INTO public.notify_channel_attempt_evidence(attempt_id, seq, phase, reason_code, detail_digest, executor_role, correlation_id)
    VALUES (p_attempt_id, 3, 'late_reported', p_reason_code, p_detail_digest, session_user, p_attempt_id::text) ON CONFLICT DO NOTHING;
    RETURN QUERY SELECT l.status, p.cooldown_until; RETURN;
  END IF;
  outcome_v := CASE WHEN p_outcome = 'aborted_pre_socket_stall' THEN 'unknown_after_invoke' ELSE p_outcome END;
  result := CASE WHEN outcome_v = 'unknown_after_invoke' THEN 'unknown_pending' ELSE outcome_v END;
  until_ts := GREATEST(p.last_started_at, t) + interval '3334 ms';
  UPDATE public.notify_leg_attempt
     SET current_phase = 'finished', finished_at = t, outcome = outcome_v, reason_code = p_reason_code,
         provider_ref = p_provider_ref, cooldown_until = until_ts
   WHERE attempt_id = p_attempt_id;
  UPDATE public.notify_leg SET status = result, lease_id = NULL, lease_until = NULL, updated_at = t WHERE leg_id = p_leg_id;
  UPDATE public.notify_target_pacer
     SET active_attempt_id = NULL, active_lease_until = NULL, last_finished_at = t, cooldown_until = until_ts, updated_at = t
   WHERE provider_bucket_id = z.provider_bucket_id AND active_attempt_id = p_attempt_id;
  -- 同一桶只允许一次外呼。把本轮冷却同步到仍在排队的同桶工作，
  -- 防止派发后占用 Redis 窗口才发现冷却未结束。新到任务仍由 begin 复核。
  -- 所有 outbox 行在同一层按 UUID 升序加锁，再追加证据。禁止推早已有重试时间。
  WITH locked AS MATERIALIZED (
    SELECT x.id
      FROM public.notify_outbox x JOIN public.notify_leg peer ON peer.leg_id = x.resource_id
     WHERE x.kind = 'channel_attempt' AND (
       (x.id = z.outbox_id AND x.resource_id = p_leg_id AND x.generation = z.generation
        AND x.task_seq = z.task_seq AND x.status IN ('leased','published'))
       OR (x.status = 'ready' AND x.expires_at > t AND x.next_check_at < until_ts
           AND x.not_before < until_ts AND peer.status = 'ready'
           AND peer.provider_bucket_id = z.provider_bucket_id
           AND peer.activation_generation = x.generation)
     )
     ORDER BY x.id FOR UPDATE OF x
  ), shifted AS (
    UPDATE public.notify_outbox x
       SET next_check_at = LEAST(until_ts, x.expires_at)
      FROM locked b WHERE b.id = x.id AND b.id <> z.outbox_id
       AND x.status = 'ready' AND x.next_check_at < LEAST(until_ts, x.expires_at)
  )
  UPDATE public.notify_outbox x SET status = 'done', lease_id = NULL
    FROM locked b WHERE b.id = x.id AND x.id = z.outbox_id AND x.status IN ('leased','published');
  IF NOT FOUND THEN RAISE EXCEPTION 'work unit mismatch'; END IF;
  INSERT INTO public.notify_channel_attempt_evidence(attempt_id, seq, phase, reason_code, detail_digest, executor_role, correlation_id)
  VALUES (p_attempt_id, 2, 'finished', p_reason_code, p_detail_digest, session_user, p_attempt_id::text);
  RETURN QUERY SELECT result, until_ts;
END $$;

-- P0-1 Closure: Fenced reaper for lost publishes, crashed pre-invoke claims, and post-invoke lease timeouts.
-- Strictly follows Stage 1 -> 3.1 -> 3.3 -> 3.5 -> 4.5 -> 5.5 -> 5.6 lock order after unlocked outbox lookup.
CREATE FUNCTION public.reap_channel_attempt(p_outbox_id uuid, p_process_fenced boolean DEFAULT false)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE v_leg_id uuid; l public.notify_leg%ROWTYPE; z public.notify_leg_attempt%ROWTYPE;
 p public.notify_target_pacer%ROWTYPE; w public.notify_outbox%ROWTYPE; a record;
 has_attempt boolean; t timestamptz; until_ts timestamptz; next_leg varchar(24);
BEGIN
  IF session_user <> 'sms_scheduler' OR p_process_fenced IS DISTINCT FROM false THEN
    -- 本版没有跨进程可信死亡证明。即使调度者传 true 也不得提前释放。
    RAISE insufficient_privilege;
  END IF;
  SELECT resource_id INTO v_leg_id
    FROM public.notify_outbox
   WHERE id = p_outbox_id AND kind = 'channel_attempt' AND (status IN ('leased', 'published') OR
     (status='ready' AND expires_at <= clock_timestamp()));
  IF NOT FOUND THEN RETURN 'closed'; END IF;
  PERFORM public.lock_notify_authority(v_leg_id);
  PERFORM 1 FROM public.notify_order h JOIN public.notify_leg g USING (order_id) WHERE g.leg_id = v_leg_id FOR SHARE OF h;
  SELECT * INTO STRICT l FROM public.notify_leg WHERE leg_id = v_leg_id FOR UPDATE;
  SELECT * INTO z FROM public.notify_leg_attempt
   WHERE leg_id = v_leg_id AND outbox_id = p_outbox_id AND finished_at IS NULL
   ORDER BY lease_epoch DESC LIMIT 1 FOR UPDATE;
  has_attempt := FOUND;
  SELECT * INTO STRICT p FROM public.notify_target_pacer WHERE provider_bucket_id = l.provider_bucket_id FOR UPDATE;
  SELECT * INTO STRICT w FROM public.notify_outbox WHERE id = p_outbox_id AND kind = 'channel_attempt' FOR UPDATE;
  t := clock_timestamp();
  IF w.status NOT IN ('leased','published') AND NOT (w.status='ready' AND w.expires_at <= t) THEN
    RETURN 'closed';
  END IF;
  IF w.resource_id <> l.leg_id OR w.generation <> l.activation_generation THEN RETURN 'skip'; END IF;
  SELECT * INTO a FROM public.verify_channel_leg_live_auth(l.leg_id);

  -- Case A: Broker lost publish before consumer claim
  IF NOT has_attempt THEN
    IF l.status <> 'ready' THEN RETURN 'skip'; END IF;
    IF w.next_check_at > t AND w.expires_at > t THEN RETURN 'skip'; END IF;
    IF NOT a.is_allowed OR t >= LEAST(w.expires_at, a.hard_deadline) THEN
      next_leg := CASE WHEN NOT a.is_allowed AND t < LEAST(w.expires_at, a.hard_deadline) THEN 'rejected_policy' ELSE 'expired' END;
      UPDATE public.notify_leg SET status = next_leg, lease_id = NULL, lease_until = NULL, updated_at = t WHERE leg_id = l.leg_id;
      UPDATE public.notify_outbox
         SET status = CASE WHEN next_leg = 'expired' THEN 'expired' ELSE 'done' END, lease_id = NULL, next_check_at = t
       WHERE id = w.id;
      RETURN 'closed_unclaimed';
    END IF;
    UPDATE public.notify_outbox SET status = 'ready', lease_id = NULL, next_check_at = t WHERE id = w.id;
    RETURN 'republish';
  END IF;

  IF l.status = 'executing' AND l.lease_until > t THEN RETURN 'skip'; END IF;

  -- Case B: Claimed, crashed before begin_channel_invoke committed (zero wire activity possible)
  IF z.invoke_started_at IS NULL THEN
    UPDATE public.notify_leg_attempt
       SET current_phase = 'finished', finished_at = t, outcome = 'aborted_lease_expired', reason_code = 'EXPIRED'
     WHERE attempt_id = z.attempt_id;
    INSERT INTO public.notify_channel_attempt_evidence(attempt_id, seq, phase, reason_code, executor_role, correlation_id)
    VALUES (z.attempt_id, 2, 'reaped_uninvoked', 'EXPIRED', session_user, z.attempt_id::text) ON CONFLICT DO NOTHING;
    IF NOT a.is_allowed OR t >= LEAST(w.expires_at, a.hard_deadline) THEN
      next_leg := CASE WHEN NOT a.is_allowed AND t < LEAST(w.expires_at, a.hard_deadline) THEN 'rejected_policy' ELSE 'expired' END;
      UPDATE public.notify_leg SET status = next_leg, lease_id = NULL, lease_until = NULL, updated_at = t WHERE leg_id = l.leg_id;
      UPDATE public.notify_outbox
         SET status = CASE WHEN next_leg = 'expired' THEN 'expired' ELSE 'done' END, lease_id = NULL, next_check_at = t
       WHERE id = w.id;
      RETURN 'closed_uninvoked';
    END IF;
    UPDATE public.notify_leg SET status = 'ready', lease_id = NULL, lease_until = NULL, updated_at = t WHERE leg_id = l.leg_id;
    UPDATE public.notify_outbox SET status = 'ready', lease_id = NULL, next_check_at = t WHERE id = w.id;
    RETURN 'requeued_uninvoked';
  END IF;

  -- Case C: Invoked, then crashed or exceeded lease. The 12s supervisor grace period is mandatory.
  IF t < COALESCE(l.lease_until, t) + interval '12 seconds' THEN
    RETURN 'awaiting_fence';
  END IF;
  until_ts := GREATEST(p.cooldown_until, COALESCE(p.active_lease_until, l.lease_until, t), t) + interval '3334 ms';
  UPDATE public.notify_leg_attempt
     SET current_phase = 'finished', finished_at = t, outcome = 'unknown_after_invoke',
         reason_code = 'RESULT_UNKNOWN', cooldown_until = until_ts
   WHERE attempt_id = z.attempt_id;
  INSERT INTO public.notify_channel_attempt_evidence(attempt_id, seq, phase, reason_code, executor_role, correlation_id)
  VALUES (z.attempt_id, 2, 'reaped_unknown', 'RESULT_UNKNOWN', session_user, z.attempt_id::text) ON CONFLICT DO NOTHING;
  UPDATE public.notify_leg SET status = 'unknown_pending', lease_id = NULL, lease_until = NULL, updated_at = t WHERE leg_id = l.leg_id;
  IF p.active_attempt_id IS DISTINCT FROM z.attempt_id THEN
    RAISE EXCEPTION 'pacer ownership mismatch';
  END IF;
  UPDATE public.notify_target_pacer
     SET active_attempt_id = NULL, active_lease_until = NULL, last_finished_at = t, cooldown_until = until_ts, updated_at = t
   WHERE provider_bucket_id = l.provider_bucket_id;
  UPDATE public.notify_outbox SET status = 'done', lease_id = NULL, next_check_at = t WHERE id = w.id;
  RETURN 'fenced_unknown_pending';
END $$;

DO $secure$
DECLARE fn regprocedure;
BEGIN
  FOREACH fn IN ARRAY ARRAY[
    'public.claim_channel_task(uuid,uuid,integer,character varying)'::regprocedure,
    'public.renew_channel_lease(uuid,uuid,bigint)'::regprocedure,
    'public.begin_channel_invoke(uuid,uuid,bigint,uuid)'::regprocedure,
    'public.finish_channel_attempt(uuid,uuid,bigint,uuid,character varying,character varying,character varying,character)'::regprocedure
  ] LOOP
    EXECUTE format('ALTER FUNCTION %s OWNER TO sms_channel_definer', fn);
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC', fn);
    EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO sms_channel', fn);
  END LOOP;
  ALTER FUNCTION public.reap_channel_attempt(uuid, boolean) OWNER TO sms_channel_definer;
  REVOKE ALL ON FUNCTION public.reap_channel_attempt(uuid, boolean) FROM PUBLIC;
  GRANT EXECUTE ON FUNCTION public.reap_channel_attempt(uuid, boolean) TO sms_scheduler;
END $secure$;
