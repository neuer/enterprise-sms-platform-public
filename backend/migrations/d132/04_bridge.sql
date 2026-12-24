GRANT EXECUTE ON FUNCTION public.lock_notify_authority(uuid), public.verify_channel_leg_live_auth(uuid) TO sms_notify_writer;
GRANT SELECT ON public.notify_order, public.notify_leg, public.notify_leg_attempt, public.notify_app_budget_active,
 public.notify_app_budget_policy, public.notify_principal, public.notify_policy_active, public.notify_credential_policy,
 public.notify_app_template_grant, public.notify_auto_hold, public.notify_auto_app_day, public.notify_auto_principal_day,
 public.notify_bridged_sms_batches, public.notify_sms_bridge_map, public.notify_order_jti, public.notify_intent_guard,
 public.notify_callback_task, public.notify_app_callback_meta, public.notify_approval, public.notify_draft_quota,
 public.notify_sms_slot, public.notify_leg_target_secret TO sms_notify_writer;
GRANT SELECT(credential_id, credential_daily_sms_cap) ON public.notify_credential TO sms_notify_writer;
GRANT SELECT(id, app_id, batch_no, category, channel, template_id, sign_name, biz_id, quota_cost, usage_reservation_id, is_test, resend_of) ON public.sms_batch TO sms_notify_writer;
GRANT SELECT(id, created_at, batch_id) ON public.sms_message TO sms_notify_writer;
GRANT SELECT(id, app_id, category, usage_date, request_key, quota_cost, state) ON public.usage_reservation TO sms_notify_writer;
GRANT SELECT(batch_id, app_id, scope_kind, scope_id, biz_id, request_hash, request_hash_key_version, fingerprint_format_version) ON public.idempotency_record TO sms_notify_writer;
GRANT SELECT(id, vendor_state) ON public.sms_template TO sms_notify_writer;
GRANT SELECT(id, name, vendor_state) ON public.sms_sign TO sms_notify_writer;
GRANT INSERT ON public.notify_auto_hold, public.notify_auto_app_day, public.notify_auto_principal_day,
 public.notify_auto_hold_day_shift, public.notify_bridged_sms_batches, public.notify_sms_bridge_map,
 public.notify_approval, public.notify_draft_quota, public.notify_order_jti, public.notify_callback_task, public.notify_outbox TO sms_notify_writer;
GRANT DELETE ON public.notify_sms_slot, public.notify_leg_target_secret TO sms_notify_writer;
GRANT UPDATE(state, shanghai_date, migration_seq, app_budget_version, release_reason, guard_xid, bridge_usage_key, updated_at)
 ON public.notify_auto_hold TO sms_notify_writer;
GRANT UPDATE(held, committed) ON public.notify_auto_app_day, public.notify_auto_principal_day TO sms_notify_writer;
GRANT UPDATE(status, lease_until, lease_id, bridged_at, payload_erased_at, payload_erase_reason, erase_policy_version, updated_at)
 ON public.notify_leg TO sms_notify_writer;
GRANT UPDATE(auth_expires_at, overall_status, result_version, result_digest, failure_code, state_version,
             terminal_at, payload_expires_at, payload_erased_at, payload_erase_reason, erase_policy_version, updated_at)
 ON public.notify_order TO sms_notify_writer;
GRANT UPDATE(active_pending, active_bytes, active_recipient_cost, window_epoch, window_created) ON public.notify_draft_quota TO sms_notify_writer;
GRANT UPDATE(status, approver_account_id, decided_at, quota_released) ON public.notify_approval TO sms_notify_writer;
GRANT UPDATE(lookup_attempts_used, next_lookup_at, state_version) ON public.notify_intent_guard TO sms_notify_writer;
GRANT UPDATE(updated_at) ON public.notify_app_callback_meta TO sms_notify_writer;

CREATE FUNCTION public.notify_usage_key(a bigint, b varchar, d date) RETURNS text
LANGUAGE sql STABLE STRICT SET search_path = pg_catalog AS $$
  SELECT 'acceptance:v2:' || encode(sha256(convert_to('sms-platform:usage-request:v2', 'UTF8') || decode('00', 'hex') ||
         convert_to('notify_bridge:' || a::text, 'UTF8') || decode('00', 'hex') || convert_to(b, 'UTF8')), 'hex')
         || ':' || to_char(d, 'YYYYMMDD')
$$;
REVOKE ALL ON FUNCTION public.notify_usage_key(bigint, varchar, date) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.notify_usage_key(bigint, varchar, date) TO sms_notify_writer, sms_accept;

CREATE FUNCTION public.notify_prepare_sms(
  lid uuid, gen int, lease uuid, epoch bigint, hid uuid, fp text, kv int, mode text DEFAULT 'save'
) RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE o public.notify_order%ROWTYPE; l public.notify_leg%ROWTYPE; h public.notify_auto_hold%ROWTYPE;
 al int; pl int; av bigint; d date; old_d date; n int; valid boolean; existing boolean; t timestamptz;
BEGIN
  IF session_user <> 'sms_accept' OR mode IS NULL OR mode NOT IN ('inspect','save','filtered','release','blacklist','frequency','quota','post_check') THEN
    RAISE insufficient_privilege;
  END IF;
  PERFORM public.lock_notify_authority(lid);
  SELECT x.* INTO STRICT o FROM public.notify_order x JOIN public.notify_leg y USING (order_id) WHERE y.leg_id = lid FOR UPDATE OF x;
  SELECT * INTO STRICT l FROM public.notify_leg
   WHERE leg_id = lid AND channel = 'sms' AND status = 'bridging'
     AND lease_id = lease AND lease_epoch = epoch AND activation_generation = gen FOR UPDATE;
  SELECT * INTO h FROM public.notify_auto_hold WHERE leg_id = lid AND activation_generation = gen FOR UPDATE;
  existing := FOUND; t := clock_timestamp(); d := (t AT TIME ZONE 'Asia/Shanghai')::date; n := o.quota_cost_expected;
  IF mode='inspect' THEN
    IF l.lease_until<=t OR hid IS NULL OR (existing AND (h.hold_id<>hid OR h.state<>'held')) THEN
      RAISE EXCEPTION 'invalid lease' USING ERRCODE='P6001';
    END IF;
    SELECT is_allowed INTO valid FROM public.verify_channel_leg_live_auth(lid);
    RETURN CASE WHEN valid THEN 'inspect' ELSE 'denied' END;
  END IF;
  IF l.lease_until <= t OR hid IS NULL OR kv IS NULL OR kv NOT BETWEEN 1 AND 32767 OR fp IS NULL OR fp !~ '^[0-9a-f]{64}$'
     OR n < 1 OR (SELECT count(*) FROM public.notify_leg WHERE order_id = o.order_id AND channel = 'sms') <> 1 THEN
    RAISE EXCEPTION 'stale or invalid' USING ERRCODE = 'P6001';
  END IF;
  IF existing AND (h.state <> 'held' OR (h.hold_id, h.order_id, h.app_id, h.principal_id, h.policy_version, h.cost_segments, h.bridge_request_hash, h.bridge_hash_key_version)
     IS DISTINCT FROM (hid, o.order_id, o.app_id, o.principal_id, o.policy_version, n, fp, kv)) THEN
    RAISE EXCEPTION 'hold conflict' USING ERRCODE = 'P6002';
  END IF;
  SELECT is_allowed INTO valid FROM public.verify_channel_leg_live_auth(lid);
  SELECT b.daily_auto_sms_limit, a.active_version,
         LEAST(cp.principal_auto_sms_daily_segments, c.credential_daily_sms_cap)
    INTO STRICT al, av, pl
    FROM public.notify_app_budget_active a
    JOIN public.notify_app_budget_policy b ON (b.app_id, b.version) = (a.app_id, a.active_version)
    JOIN public.notify_credential_policy cp ON (cp.app_id, cp.policy_id, cp.version) = (o.app_id, o.policy_id, o.policy_version)
    JOIN public.notify_credential c ON c.credential_id = o.credential_id
   WHERE a.app_id = o.app_id;
  old_d := COALESCE(h.shanghai_date, d);
  IF old_d > d THEN RAISE EXCEPTION 'clock rollback' USING ERRCODE = 'P6003'; END IF;
  IF existing AND (old_d < d OR mode <> 'save' OR NOT valid) AND EXISTS (
       SELECT FROM public.usage_reservation r WHERE r.request_key = public.notify_usage_key(o.app_id, h.bridge_biz_id, old_d) AND r.state <> 'released'
       UNION ALL SELECT FROM public.idempotency_record i WHERE i.scope_kind = 'notify_bridge' AND i.scope_id = o.app_id::text AND i.biz_id = h.bridge_biz_id
       UNION ALL SELECT FROM public.notify_sms_bridge_map m WHERE m.leg_id = lid AND m.activation_generation = gen
     ) THEN
    RAISE EXCEPTION 'reconcile first' USING ERRCODE = 'P6004';
  END IF;
  IF NOT existing AND valid AND mode = 'save' THEN
    INSERT INTO public.notify_auto_hold(
      hold_id, order_id, leg_id, activation_generation, app_id, principal_id, shanghai_date,
      cost_segments, state, app_budget_version, policy_version, bridge_request_hash, bridge_hash_key_version
    ) VALUES (hid, o.order_id, lid, gen, o.app_id, o.principal_id, d, n, 'held', av, o.policy_version, fp, kv)
    RETURNING * INTO h;
  END IF;
  IF NOT valid OR mode <> 'save' THEN
    INSERT INTO public.notify_recipient_outcome(order_id, leg_id, recipient_ref, outcome_status, exclusion_reason)
    VALUES (o.order_id, l.leg_id, l.recipient_ref, 'excluded', CASE
      WHEN NOT valid THEN 'POLICY_DENIED'
      WHEN mode = 'blacklist' THEN 'BLACKLISTED'
      WHEN mode = 'frequency' THEN 'FREQUENCY_LIMIT'
      WHEN mode = 'quota' THEN 'QUOTA_EXCEEDED'
      WHEN mode = 'filtered' THEN 'FILTERED'
      WHEN mode = 'post_check' THEN 'POST_CHECK_FAILED'
      ELSE 'POLICY_DENIED' END);
  END IF;
  IF existing OR (valid AND mode = 'save') THEN
    INSERT INTO public.notify_auto_app_day(app_id, shanghai_date) VALUES (o.app_id, old_d) ON CONFLICT DO NOTHING;
    PERFORM 1 FROM public.notify_auto_app_day WHERE app_id = o.app_id AND shanghai_date = old_d FOR UPDATE;
    IF old_d < d THEN
      INSERT INTO public.notify_auto_app_day(app_id, shanghai_date) VALUES (o.app_id, d) ON CONFLICT DO NOTHING;
      PERFORM 1 FROM public.notify_auto_app_day WHERE app_id = o.app_id AND shanghai_date = d FOR UPDATE;
    END IF;
    INSERT INTO public.notify_auto_principal_day(app_id, principal_id, shanghai_date) VALUES (o.app_id, o.principal_id, old_d) ON CONFLICT DO NOTHING;
    PERFORM 1 FROM public.notify_auto_principal_day WHERE app_id = o.app_id AND principal_id = o.principal_id AND shanghai_date = old_d FOR UPDATE;
    IF old_d < d THEN
      INSERT INTO public.notify_auto_principal_day(app_id, principal_id, shanghai_date) VALUES (o.app_id, o.principal_id, d) ON CONFLICT DO NOTHING;
      PERFORM 1 FROM public.notify_auto_principal_day WHERE app_id = o.app_id AND principal_id = o.principal_id AND shanghai_date = d FOR UPDATE;
    END IF;
  END IF;
  IF existing AND (old_d <> d OR NOT valid OR mode <> 'save') THEN
    UPDATE public.notify_auto_app_day SET held = held - n WHERE app_id = o.app_id AND shanghai_date = old_d AND held >= n;
    IF NOT FOUND THEN RAISE check_violation; END IF;
    UPDATE public.notify_auto_principal_day SET held = held - n WHERE app_id = o.app_id AND principal_id = o.principal_id AND shanghai_date = old_d AND held >= n;
    IF NOT FOUND THEN RAISE check_violation; END IF;
  END IF;
  IF NOT valid OR mode <> 'save' THEN
    IF existing THEN
      UPDATE public.notify_auto_hold SET state = 'released', release_reason = CASE WHEN NOT valid THEN 'AUTH_OR_BUDGET' ELSE mode END, guard_xid = NULL
       WHERE hold_id = hid AND state = 'held';
      IF NOT FOUND THEN RAISE check_violation; END IF;
    END IF;
    UPDATE public.notify_leg SET status = 'rejected_policy', lease_id = NULL, lease_until = NULL, updated_at = clock_timestamp()
     WHERE leg_id = lid AND lease_until > clock_timestamp() AND status = 'bridging';
    IF NOT FOUND THEN RAISE EXCEPTION 'lease' USING ERRCODE = 'P6001'; END IF;
    RETURN CASE WHEN NOT valid THEN 'denied' ELSE mode END;
  END IF;
  IF NOT existing OR old_d <> d THEN
    UPDATE public.notify_auto_app_day SET held = held + n WHERE app_id = o.app_id AND shanghai_date = d AND al > 0 AND held::bigint + committed + n <= al;
    IF NOT FOUND THEN RAISE EXCEPTION 'app quota' USING ERRCODE = 'P6005'; END IF;
    UPDATE public.notify_auto_principal_day SET held = held + n WHERE app_id = o.app_id AND principal_id = o.principal_id AND shanghai_date = d
       AND pl > 0 AND held::bigint + committed + n <= pl;
    IF NOT FOUND THEN RAISE EXCEPTION 'principal quota' USING ERRCODE = 'P6005'; END IF;
    IF old_d <> d THEN
      INSERT INTO public.notify_auto_hold_day_shift(hold_id, from_date, to_date, migration_seq)
      VALUES (hid, old_d, d, h.migration_seq + 1);
    END IF;
  END IF;
  t := clock_timestamp();
  IF (t AT TIME ZONE 'Asia/Shanghai')::date <> d OR t >= LEAST(l.lease_until, l.hard_expires_at, o.expires_at, o.auth_expires_at, o.otp_expires_at) THEN
    RAISE EXCEPTION 'boundary' USING ERRCODE = 'P6001';
  END IF;
  UPDATE public.notify_auto_hold
     SET shanghai_date = d, migration_seq = migration_seq + (old_d <> d)::int,
         app_budget_version = CASE WHEN old_d <> d THEN av ELSE app_budget_version END,
         bridge_usage_key = public.notify_usage_key(o.app_id, h.bridge_biz_id, d),
         guard_xid = pg_current_xact_id(), updated_at = t
   WHERE hold_id = hid AND state = 'held' AND shanghai_date = old_d;
  IF NOT FOUND THEN RAISE check_violation; END IF;
  RETURN h.bridge_biz_id;
END $$;

CREATE FUNCTION public.notify_match_sms(lid uuid, gen int, aid bigint, biz text, fp text, kv int, bid bigint)
RETURNS boolean LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
  SELECT session_user = 'sms_accept' AND EXISTS (
    SELECT FROM public.notify_auto_hold h
    JOIN public.notify_sms_bridge_map m USING (leg_id, activation_generation)
    JOIN public.notify_bridged_sms_batches s ON (s.sms_batch_id, s.app_id) = (m.sms_batch_id, h.app_id)
    JOIN public.sms_batch b ON (b.id, b.app_id, b.biz_id) = (s.sms_batch_id, s.app_id, h.bridge_biz_id)
    JOIN public.idempotency_record i ON (i.batch_id, i.app_id, i.scope_kind, i.scope_id, i.biz_id) = (b.id, b.app_id, 'notify_bridge', b.app_id::text, b.biz_id)
    JOIN public.sms_message msg ON (msg.batch_id, msg.id, msg.created_at) = (b.id, m.sms_message_id, m.sms_message_created_at)
    WHERE (h.leg_id, h.activation_generation, h.app_id, h.bridge_biz_id, h.bridge_request_hash, h.bridge_hash_key_version, b.id)
        = (lid, gen, aid, biz, fp, kv, bid)
      AND s.origin = 'v2_bridge' AND i.request_hash = fp AND i.request_hash_key_version = kv
      AND i.fingerprint_format_version = 2 AND m.quota_cost = h.cost_segments AND b.quota_cost = m.quota_cost
  )
$$;

CREATE FUNCTION public.notify_finish_sms(lid uuid, gen int, lease uuid, epoch bigint, hid uuid, bid bigint, mid bigint, mt timestamptz)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE h public.notify_auto_hold%ROWTYPE; l public.notify_leg%ROWTYPE; o public.notify_order%ROWTYPE; t timestamptz; a record;
BEGIN
  IF session_user <> 'sms_accept' THEN RAISE insufficient_privilege; END IF;
  SELECT * INTO STRICT h FROM public.notify_auto_hold
   WHERE hold_id = hid AND state = 'held' AND guard_xid = pg_current_xact_id() AND leg_id = lid AND activation_generation = gen;
  SELECT * INTO STRICT l FROM public.notify_leg WHERE leg_id = lid AND channel = 'sms';
  SELECT * INTO STRICT o FROM public.notify_order WHERE order_id = h.order_id;
  IF NOT EXISTS (
    SELECT FROM public.sms_batch b
    JOIN public.usage_reservation r ON r.id = b.usage_reservation_id AND r.app_id = b.app_id AND r.category = b.category
    JOIN public.notify_app_template_grant g ON (g.app_id, g.template_kind, g.template_id, g.version, g.channel) = (b.app_id, 'sms_v1', b.template_id, l.template_version, 'sms')
    JOIN public.sms_sign s ON s.id = g.sign_id AND ('【' || s.name || '】') = b.sign_name AND s.vendor_state = 'approved'
    JOIN public.sms_template st ON st.id = b.template_id AND st.vendor_state = 'approved'
    WHERE (b.id, b.app_id, b.category, b.channel, b.template_id, b.biz_id, b.quota_cost)
        = (bid, o.app_id, o.category, 'api', l.template_id, h.bridge_biz_id, h.cost_segments)
      AND b.resend_of IS NULL AND NOT b.is_test AND r.state = 'committed' AND r.quota_cost = h.cost_segments AND r.usage_date = h.shanghai_date
      AND r.request_key = public.notify_usage_key(h.app_id, h.bridge_biz_id, h.shanghai_date)
      AND (SELECT count(*) FROM public.sms_message WHERE batch_id = bid) = 1
  ) THEN RAISE EXCEPTION 'batch or usage mismatch' USING ERRCODE = 'P6006'; END IF;
  INSERT INTO public.notify_bridged_sms_batches(sms_batch_id, app_id, hard_expires_at)
  VALUES (bid, o.app_id, LEAST(l.hard_expires_at, o.expires_at, o.auth_expires_at, o.otp_expires_at));
  INSERT INTO public.notify_sms_bridge_map(leg_id, activation_generation, sms_batch_id, recipient_ref, sms_message_id, sms_message_created_at, quota_cost, hard_expires_at)
  VALUES (lid, gen, bid, l.recipient_ref, mid, mt, h.cost_segments, LEAST(l.hard_expires_at, o.expires_at, o.auth_expires_at, o.otp_expires_at));
  IF NOT public.notify_match_sms(lid, gen, h.app_id, h.bridge_biz_id, h.bridge_request_hash, h.bridge_hash_key_version, bid) THEN
    RAISE EXCEPTION 'idempotency mismatch' USING ERRCODE = 'P6007';
  END IF;
  UPDATE public.notify_auto_app_day SET held = held - h.cost_segments, committed = committed + h.cost_segments
   WHERE app_id = h.app_id AND shanghai_date = h.shanghai_date AND held >= h.cost_segments;
  IF NOT FOUND THEN RAISE check_violation; END IF;
  UPDATE public.notify_auto_principal_day SET held = held - h.cost_segments, committed = committed + h.cost_segments
   WHERE app_id = h.app_id AND principal_id = h.principal_id AND shanghai_date = h.shanghai_date AND held >= h.cost_segments;
  IF NOT FOUND THEN RAISE check_violation; END IF;
  UPDATE public.notify_auto_hold SET state = 'committed', guard_xid = NULL, updated_at = clock_timestamp()
   WHERE hold_id = hid AND guard_xid = pg_current_xact_id() AND state = 'held';
  IF NOT FOUND THEN RAISE check_violation; END IF;
  SELECT * INTO a FROM public.verify_channel_leg_live_auth(lid);
  t := clock_timestamp();
  UPDATE public.notify_leg SET status = 'dispatched_sms', bridged_at = t, lease_id = NULL, lease_until = NULL, updated_at = t
   WHERE leg_id = lid AND status = 'bridging' AND activation_generation = gen AND lease_id = lease AND lease_epoch = epoch
     AND a.is_allowed AND t < LEAST(a.hard_deadline, lease_until) AND (t AT TIME ZONE 'Asia/Shanghai')::date = h.shanghai_date;
  IF NOT FOUND THEN RAISE EXCEPTION 'final fence' USING ERRCODE = 'P6001'; END IF;
END $$;

DO $acl$
DECLARE f regprocedure;
BEGIN
  FOREACH f IN ARRAY ARRAY[
    'public.notify_prepare_sms(uuid,int,uuid,bigint,uuid,text,int,text)'::regprocedure,
    'public.notify_match_sms(uuid,int,bigint,text,text,int,bigint)'::regprocedure,
    'public.notify_finish_sms(uuid,int,uuid,bigint,uuid,bigint,bigint,timestamptz)'::regprocedure
  ] LOOP
    EXECUTE format('ALTER FUNCTION %s OWNER TO sms_notify_writer', f);
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC', f);
    EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO sms_accept', f);
  END LOOP;
END $acl$;
