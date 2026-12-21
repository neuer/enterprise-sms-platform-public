CREATE FUNCTION public.notify_draft(oid uuid, aid uuid, g int, action text, actor bigint DEFAULT NULL)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE o public.notify_order%ROWTYPE; a public.notify_approval%ROWTYPE; owner_id bigint;
 kinds text[] := ARRAY['global','app','principal']; ids text[]; scopes jsonb; c bigint; t timestamptz;
 mx int[] := ARRAY[500, 100, 10]; mb int[] := ARRAY[33554432, 4194304, 524288];
 mc int[] := ARRAY[2000, 400, 40]; mm int[] := ARRAY[60, 20, 4];
BEGIN
  IF session_user <> 'sms_accept' OR action IS NULL OR action NOT IN ('create','approved','rejected','expired','cancelled') THEN
    RAISE insufficient_privilege;
  END IF;
  SELECT p.owner_account_id INTO STRICT owner_id
    FROM public.notify_principal p JOIN public.notify_order x USING (app_id, principal_id)
   WHERE x.order_id = oid FOR SHARE OF p;
  SELECT * INTO STRICT o FROM public.notify_order WHERE order_id = oid AND overall_status = 'pending_approval' FOR UPDATE;
  ids := ARRAY['all', lpad(o.app_id::text, 20, '0'), o.principal_id::text];
  scopes := jsonb_build_array(jsonb_build_array(kinds[1], ids[1]), jsonb_build_array(kinds[2], ids[2]), jsonb_build_array(kinds[3], ids[3]));
  IF action = 'create' THEN
    IF actor IS NOT NULL THEN RAISE invalid_parameter_value; END IF;
    INSERT INTO public.notify_approval(
      approval_id, order_id, generation, owner_account_id, initiator_account_id, copilot, status,
      plan_digest, reserved_bytes, reserved_recipient_cost, quota_scopes_json, expires_at
    ) VALUES (aid, oid, g, owner_id, o.initiator_id, o.copilot, 'pending', o.plan_digest, o.payload_bytes, o.recipient_cost, scopes, o.expires_at);
  ELSE
    SELECT * INTO STRICT a FROM public.notify_approval
     WHERE approval_id = aid AND order_id = oid AND generation = g AND status = 'pending'
       AND NOT quota_released AND plan_digest = o.plan_digest AND quota_scopes_json = scopes FOR UPDATE;
    IF action = 'approved' AND (a.owner_account_id <> owner_id OR NOT EXISTS (
         SELECT FROM public.notify_principal p
          WHERE p.principal_id = o.principal_id AND p.owner_auth_generation = o.owner_auth_generation AND p.is_active
       )) THEN
      RAISE insufficient_privilege;
    END IF;
    IF action IN ('rejected', 'expired', 'cancelled') THEN
      PERFORM 1 FROM public.notify_leg WHERE order_id = oid ORDER BY leg_id FOR UPDATE;
    END IF;
  END IF;
  FOR k IN 1..3 LOOP
    IF action = 'create' THEN
      INSERT INTO public.notify_draft_quota(scope_kind, scope_id) VALUES (kinds[k], ids[k]) ON CONFLICT DO NOTHING;
    END IF;
    PERFORM 1 FROM public.notify_draft_quota WHERE scope_kind = kinds[k] AND scope_id = ids[k] FOR UPDATE;
    IF NOT FOUND THEN RAISE check_violation; END IF;
  END LOOP;
  t := clock_timestamp(); c := floor(extract(epoch FROM t) / 60)::bigint;
  IF (action IN ('approved', 'rejected', 'create') AND t >= o.expires_at)
     OR (action = 'expired' AND t < o.expires_at)
     OR (action IN ('approved', 'create') AND t >= o.auth_expires_at) THEN
    RAISE invalid_parameter_value;
  END IF;
  FOR k IN 1..3 LOOP
    IF action = 'create' THEN
      UPDATE public.notify_draft_quota
         SET active_pending = active_pending + 1, active_bytes = active_bytes + o.payload_bytes,
             active_recipient_cost = active_recipient_cost + o.recipient_cost,
             window_created = CASE WHEN window_epoch = c THEN window_created + 1 ELSE 1 END, window_epoch = c
       WHERE scope_kind = kinds[k] AND scope_id = ids[k] AND window_epoch <= c AND (window_epoch < c OR window_created < mm[k])
         AND active_pending < mx[k] AND active_bytes + o.payload_bytes <= mb[k] AND active_recipient_cost + o.recipient_cost <= mc[k];
    ELSE
      UPDATE public.notify_draft_quota
         SET active_pending = active_pending - 1, active_bytes = active_bytes - a.reserved_bytes,
             active_recipient_cost = active_recipient_cost - a.reserved_recipient_cost
       WHERE scope_kind = kinds[k] AND scope_id = ids[k]
         AND active_pending >= 1 AND active_bytes >= a.reserved_bytes AND active_recipient_cost >= a.reserved_recipient_cost;
    END IF;
    IF NOT FOUND THEN RAISE EXCEPTION 'quota refused or inconsistent' USING ERRCODE = 'P6008'; END IF;
  END LOOP;
  IF action <> 'create' THEN
    UPDATE public.notify_approval SET status = action, approver_account_id = actor, decided_at = t, quota_released = true
     WHERE approval_id = aid AND status = 'pending' AND NOT quota_released;
    IF NOT FOUND THEN RAISE check_violation; END IF;
    IF action IN ('rejected', 'expired', 'cancelled') THEN
      UPDATE public.notify_leg
         SET status = CASE WHEN action = 'rejected' THEN 'rejected_policy' ELSE action END,
             lease_id = NULL, lease_until = NULL, updated_at = t
       WHERE order_id = oid AND status IN ('blocked_approval', 'blocked_dependency');
    END IF;
    UPDATE public.notify_order
       SET overall_status = CASE WHEN action = 'approved' THEN 'queued' ELSE action END,
           state_version = state_version + 1, updated_at = t
     WHERE order_id = oid;
  END IF;
  RETURN action;
END $$;
GRANT UPDATE(updated_at) ON public.notify_principal TO sms_notify_writer;

CREATE FUNCTION public.notify_lookup(a bigint, p uuid, i text) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE t timestamptz; used integer;
BEGIN
  IF session_user <> 'sms_accept' THEN RAISE insufficient_privilege; END IF;
  PERFORM 1 FROM public.notify_intent_guard WHERE (app_id, principal_id, intent_id) = (a, p, i) FOR UPDATE;
  t := clock_timestamp();
  UPDATE public.notify_intent_guard
     SET lookup_attempts_used = lookup_attempts_used + 1, state_version = state_version + 1,
         next_lookup_at = CASE lookup_attempts_used WHEN 0 THEN t + interval '15 seconds' WHEN 1 THEN t + interval '60 seconds' END
   WHERE (app_id, principal_id, intent_id) = (a, p, i) AND acceptance_state IN ('persisted', 'unknown')
     AND t >= next_lookup_at AND t < LEAST(deadline_at, expires_at) AND lookup_attempts_used < 3
   RETURNING lookup_attempts_used INTO used;
  RETURN used;
END $$;

-- P1-1 & P2-2 Closure: Preserves non-SMS closed reason_code and respects v2_callback_enabled opt-in.
CREATE FUNCTION public.notify_result(oid uuid) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE o public.notify_order%ROWTYPE; v public.notify_app_callback_meta%ROWTYPE;
 s text; d text; n int; tid uuid := gen_random_uuid(); t timestamptz; attempt_reason varchar(48);
BEGIN
  IF session_user NOT IN ('sms_accept', 'sms_scheduler') THEN RAISE insufficient_privilege; END IF;
  SELECT * INTO v FROM public.notify_app_callback_meta WHERE app_id = (SELECT app_id FROM public.notify_order WHERE order_id = oid) FOR SHARE;
  SELECT * INTO STRICT o FROM public.notify_order WHERE order_id = oid FOR UPDATE;
  PERFORM 1 FROM public.notify_leg WHERE order_id = oid ORDER BY leg_id FOR UPDATE;
  IF o.overall_status IN ('rejected', 'cancelled', 'expired') THEN
    s := o.overall_status;
  ELSE
    SELECT CASE
      WHEN count(*) = 0 OR bool_or(status NOT IN ('unknown_terminal','failed','expired','rejected_policy','rejected_safe','cancelled','delivered','accepted_by_provider')) THEN NULL
      WHEN bool_or(status = 'unknown_terminal') THEN 'completed_unknown'
      WHEN o.strategy_mode = 'fallback' AND bool_or(status = 'delivered') THEN 'delivered'
      WHEN o.strategy_mode = 'fallback' AND bool_or(status = 'accepted_by_provider') THEN 'accepted_by_provider'
      WHEN bool_and(status = 'delivered') THEN 'delivered'
      WHEN bool_and(status IN ('delivered', 'accepted_by_provider')) THEN 'accepted_by_provider'
      WHEN bool_or(status IN ('delivered', 'accepted_by_provider')) THEN 'partial_delivered'
      WHEN bool_and(status = 'expired') THEN 'expired'
      WHEN bool_and(status = 'cancelled') THEN 'cancelled'
      ELSE 'failed' END INTO s
      FROM public.notify_leg WHERE order_id = oid;
  END IF;
  IF s IS NULL THEN RETURN 0; END IF;
  IF s IN ('delivered', 'accepted_by_provider') THEN
    o.failure_code := NULL;
  ELSIF s = 'completed_unknown' THEN
    o.failure_code := 'RESULT_UNKNOWN';
  ELSIF s = 'expired' THEN
    o.failure_code := 'EXPIRED';
  ELSIF s = 'cancelled' THEN
    o.failure_code := 'CANCELLED';
  ELSIF s = 'rejected' THEN
    o.failure_code := COALESCE(o.failure_code, 'APPROVAL_REJECTED');
  ELSE
    SELECT r.exclusion_reason INTO o.failure_code
      FROM public.notify_recipient_outcome r JOIN public.notify_leg l USING (leg_id)
     WHERE r.order_id = oid AND r.outcome_status = 'excluded' ORDER BY l.leg_ordinal, r.leg_id LIMIT 1;
    IF o.failure_code IS NULL THEN
      SELECT z.reason_code INTO attempt_reason
        FROM public.notify_leg_attempt z JOIN public.notify_leg l USING (leg_id)
       WHERE l.order_id = oid
         AND z.reason_code IN ('POLICY_DENIED','PROVIDER_NOT_ACCEPTED','LOCAL_STALL','QUOTA_EXCEEDED','RESULT_UNKNOWN')
       ORDER BY l.leg_ordinal DESC, z.lease_epoch DESC LIMIT 1;
      o.failure_code := attempt_reason;
    END IF;
    IF o.failure_code IS NULL AND EXISTS (SELECT FROM public.notify_leg WHERE order_id = oid AND status = 'rejected_policy') THEN
      o.failure_code := 'POLICY_DENIED';
    END IF;
    o.failure_code := COALESCE(o.failure_code, 'DELIVERY_FAILED');
  END IF;
  d := encode(sha256(convert_to(jsonb_build_array(o.order_id::text, s, o.failure_code)::text, 'UTF8')), 'hex');
  IF o.result_digest = d THEN RETURN o.result_version; END IF;
  n := o.result_version + 1; t := clock_timestamp();
  UPDATE public.notify_order
     SET result_digest = d, result_version = n, overall_status = s, failure_code = o.failure_code,
         state_version = state_version + 1, updated_at = t
   WHERE order_id = oid;
  IF v.app_id IS NOT NULL AND v.v2_callback_enabled THEN
    INSERT INTO public.notify_callback_task(
      task_id, order_id, app_id, event_kind, result_version, callback_config_ver, callback_key_version,
      url_sha256, secret_cipher_sha256, payload_digest, status, next_retry_at, overall_status, reason_code
    ) VALUES (
      tid, oid, o.app_id, CASE WHEN n = 1 THEN 'order.finished' ELSE 'order.late_corrected' END,
      n, v.config_version, v.callback_key_version, v.url_sha256, v.secret_cipher_sha256, d, 'pending', t, s, o.failure_code
    );
    INSERT INTO public.notify_outbox(id, kind, resource_id, generation, priority_weight, not_before, expires_at, status, next_check_at)
    VALUES (gen_random_uuid(), 'notify_callback', tid, n, 1, t, t + interval '24 hours', 'ready', t);
  END IF;
  RETURN n;
END $$;

-- P0-2 Closure Part A: Converge expired unknown_pending / bridge_commit_unknown legs to unknown_terminal without refund.
CREATE FUNCTION public.notify_converge_unknown(p_order_id uuid) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE t timestamptz := clock_timestamp(); changed int := 0;
BEGIN
  IF session_user NOT IN ('sms_accept', 'sms_scheduler') THEN RAISE insufficient_privilege; END IF;
  PERFORM 1 FROM public.notify_order WHERE order_id = p_order_id FOR UPDATE;
  IF NOT FOUND THEN RETURN 0; END IF;
  PERFORM 1 FROM public.notify_leg WHERE order_id = p_order_id ORDER BY leg_id FOR UPDATE;
  PERFORM 1 FROM public.notify_auto_hold WHERE order_id = p_order_id ORDER BY hold_id FOR UPDATE;
  UPDATE public.notify_auto_hold h
     SET state = 'committed_unknown', guard_xid = NULL, updated_at = t
    FROM public.notify_leg l
   WHERE h.leg_id = l.leg_id AND h.order_id = p_order_id AND h.state = 'held'
     AND l.status IN ('unknown_pending', 'bridge_commit_unknown') AND l.reconcile_until <= t;
  UPDATE public.notify_leg
     SET status = 'unknown_terminal', lease_id = NULL, lease_until = NULL, updated_at = t
   WHERE order_id = p_order_id AND status IN ('unknown_pending', 'bridge_commit_unknown') AND reconcile_until <= t;
  GET DIAGNOSTICS changed = ROW_COUNT;
  RETURN changed;
END $$;

-- P0-2 Closure Part B: Online whole-row PII/OTP secret erasure keeping notify_sms_slot 4 columns NOT NULL.
CREATE FUNCTION public.notify_erase_payload(p_order_id uuid, p_policy_ver bigint) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE o public.notify_order%ROWTYPE; t timestamptz; reason varchar(48);
BEGIN
  IF session_user NOT IN ('sms_accept', 'sms_scheduler') OR p_policy_ver IS NULL OR p_policy_ver < 1 THEN
    RAISE insufficient_privilege;
  END IF;
  SELECT * INTO STRICT o FROM public.notify_order WHERE order_id = p_order_id FOR UPDATE;
  IF o.payload_erased_at IS NOT NULL THEN RETURN false; END IF;
  PERFORM 1 FROM public.notify_leg WHERE order_id = p_order_id ORDER BY leg_id FOR UPDATE;
  PERFORM 1 FROM public.notify_auto_hold WHERE order_id = p_order_id ORDER BY hold_id FOR SHARE;
  t := clock_timestamp();
  IF o.overall_status NOT IN ('delivered','accepted_by_provider','partial_delivered','failed','rejected','cancelled','expired','completed_unknown')
     OR o.payload_expires_at > t
     OR (o.legal_hold_until IS NOT NULL AND o.legal_hold_until > t)
     OR EXISTS (
          SELECT FROM public.notify_leg
           WHERE order_id = p_order_id
             AND (status NOT IN ('unknown_terminal','failed','expired','rejected_policy','rejected_safe','cancelled','delivered','accepted_by_provider')
                  OR lease_id IS NOT NULL)
        )
     OR EXISTS (
          SELECT FROM public.notify_leg_attempt z JOIN public.notify_leg l USING (leg_id)
           WHERE l.order_id = p_order_id AND z.finished_at IS NULL
        )
     OR EXISTS (
          SELECT FROM public.notify_auto_hold WHERE order_id = p_order_id AND state = 'held'
        )
     OR EXISTS (
          SELECT FROM public.notify_callback_task WHERE order_id = p_order_id AND status NOT IN ('delivered', 'dead')
        ) THEN
    RETURN false;
  END IF;
  reason := CASE WHEN o.category = 'verify' THEN 'OTP_TTL_EXPIRED' ELSE 'PAYLOAD_RETENTION_EXPIRED' END;
  DELETE FROM public.notify_sms_slot WHERE order_id = p_order_id;
  DELETE FROM public.notify_leg_target_secret WHERE leg_id IN (SELECT leg_id FROM public.notify_leg WHERE order_id = p_order_id);
  UPDATE public.notify_leg
     SET payload_erased_at = t, payload_erase_reason = reason, erase_policy_version = p_policy_ver, updated_at = t
   WHERE order_id = p_order_id;
  UPDATE public.notify_order
     SET payload_erased_at = t, payload_erase_reason = reason, erase_policy_version = p_policy_ver,
         state_version = state_version + 1, updated_at = t
   WHERE order_id = p_order_id;
  RETURN true;
END $$;

DO $acl$
DECLARE f regprocedure;
BEGIN
  FOREACH f IN ARRAY ARRAY[
    'public.notify_draft(uuid,uuid,int,text,bigint)'::regprocedure,
    'public.notify_lookup(bigint,uuid,text)'::regprocedure
  ] LOOP
    EXECUTE format('ALTER FUNCTION %s OWNER TO sms_notify_writer', f);
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC', f);
    EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO sms_accept', f);
  END LOOP;
  FOREACH f IN ARRAY ARRAY[
    'public.notify_result(uuid)'::regprocedure,
    'public.notify_converge_unknown(uuid)'::regprocedure,
    'public.notify_erase_payload(uuid,bigint)'::regprocedure
  ] LOOP
    EXECUTE format('ALTER FUNCTION %s OWNER TO sms_notify_writer', f);
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC', f);
    EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO sms_accept, sms_scheduler', f);
  END LOOP;
END $acl$;
