GRANT INSERT(provider_bucket_id) ON public.notify_target_pacer TO sms_notify_writer;
CREATE FUNCTION public.notify_draft(oid uuid, aid uuid, g int, action text, actor bigint DEFAULT NULL)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE o public.notify_order%ROWTYPE; a public.notify_approval%ROWTYPE; owner_id bigint; r record;
 kinds text[] := ARRAY['global','app','principal']; ids text[]; scopes jsonb; c bigint; t timestamptz;
 mx int[] := ARRAY[500, 100, 10]; mb int[] := ARRAY[33554432, 4194304, 524288];
 mc int[] := ARRAY[2000, 400, 40]; mm int[] := ARRAY[60, 20, 4];
BEGIN
  IF session_user <> 'sms_accept' OR action IS NULL OR action NOT IN ('create','approved','rejected','expired','cancelled') THEN
    RAISE insufficient_privilege;
  END IF;
  IF action IN ('approved','rejected','cancelled') THEN
    IF actor IS NULL OR NOT EXISTS (
      SELECT FROM public.audit_log h JOIN public.notify_order x ON x.order_no=h.object_id
       WHERE h.actor_subject_kind='human' AND h.actor_account_id=$5
         AND h.correlation_id=nullif(current_setting('sms.correlation_id',true),'')::uuid
         AND h.action='notify.decide' AND h.object_type='notify_order' AND x.order_id=oid
         AND h.after_val=jsonb_build_object('op',$4,'generation',g,
                    'xid',translate(pg_current_xact_id()::text,'0123456789','ghijklmnop'))
    ) THEN RAISE insufficient_privilege; END IF;
  ELSIF actor IS NOT NULL THEN RAISE insufficient_privilege;
  END IF;
  IF action='approved' THEN
    -- 先锁预算指针，再按获批模板的键序取得全部授权。尚未审批的依赖腿也须有效。
    FOR r IN SELECT l.leg_id FROM public.notify_leg l WHERE l.order_id=oid
         ORDER BY (l.channel='sms') DESC,l.template_kind COLLATE "C",l.template_id,
             l.template_version,l.channel COLLATE "C", l.leg_id
    LOOP
      PERFORM public.lock_notify_authority(r.leg_id);
    END LOOP;
  END IF;
  SELECT p.owner_account_id INTO STRICT owner_id
    FROM public.notify_principal p JOIN public.notify_order x USING (app_id, principal_id)
   WHERE x.order_id = oid FOR SHARE OF p;
  SELECT * INTO STRICT o FROM public.notify_order WHERE order_id = oid AND overall_status = 'pending_approval' FOR UPDATE;
  IF o.category<>'notice' OR g<1 OR (o.copilot AND o.initiator_id IS NULL) THEN
    RAISE insufficient_privilege;
  END IF;
  IF action='cancelled' AND (actor IS DISTINCT FROM owner_id AND actor IS DISTINCT FROM o.initiator_id
        OR NOT EXISTS (SELECT FROM public.user_account u JOIN public.app a0 ON a0.id=o.app_id
          WHERE u.id=actor AND u.status=1 AND u.dept=a0.dept AND u.dept<>'')) THEN
    RAISE insufficient_privilege;
  END IF;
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
    IF action IN ('approved','rejected') AND NOT EXISTS (
         SELECT FROM public.user_account u JOIN public.app app ON app.id=o.app_id
         WHERE u.id=actor AND u.id NOT IN (owner_id,a.owner_account_id)
           AND u.id IS DISTINCT FROM o.initiator_id AND u.status=1 AND u.role='approver'
           AND u.dept<>'' AND u.dept=app.dept
       ) THEN RAISE insufficient_privilege; END IF;
    -- 截止检查和后续激活均只使用已锁定的腿，先于配额锁。
    PERFORM 1 FROM public.notify_leg WHERE order_id = oid ORDER BY leg_id FOR UPDATE;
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
    UPDATE public.notify_approval SET status = action, approver_account_id = CASE WHEN action IN ('approved','rejected') THEN actor END, decided_at = t, quota_released = true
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
    IF action='approved' THEN
      IF EXISTS (SELECT FROM public.notify_leg l WHERE l.order_id=oid
                 AND (l.status NOT IN ('blocked_approval','blocked_dependency')
                   OR (l.status='blocked_dependency')<>(l.fallback_from IS NOT NULL)))
         OR NOT EXISTS (SELECT FROM public.notify_leg WHERE order_id=oid AND status='blocked_approval')
      THEN RAISE check_violation; END IF;
      FOR r IN SELECT * FROM public.notify_leg WHERE order_id=oid ORDER BY leg_id
      LOOP
        IF (SELECT is_allowed FROM public.verify_channel_leg_live_auth(r.leg_id)) IS NOT TRUE
           OR r.hard_expires_at<=clock_timestamp()
           OR (r.channel='sms' AND NOT EXISTS (SELECT FROM public.notify_sms_slot WHERE leg_id=r.leg_id))
           OR (r.channel<>'sms' AND NOT EXISTS (SELECT FROM public.notify_leg_target_secret WHERE leg_id=r.leg_id))
        THEN RAISE insufficient_privilege; END IF;
        IF r.status='blocked_approval' THEN
          UPDATE public.notify_leg SET status='ready',updated_at=t WHERE leg_id=r.leg_id;
          IF r.channel<>'sms' THEN
            INSERT INTO public.notify_target_pacer(provider_bucket_id)
             VALUES(r.provider_bucket_id) ON CONFLICT DO NOTHING;
            INSERT INTO public.notify_outbox(id,kind,resource_id,generation,priority_weight,not_before,
                expires_at,status,next_check_at)
             VALUES(gen_random_uuid(),'channel_attempt',r.leg_id,r.activation_generation,
                CASE WHEN o.lane='realtime' THEN 4 ELSE 1 END,t,r.hard_expires_at,'ready',t);
          END IF;
        END IF;
      END LOOP;
      IF clock_timestamp()>=LEAST(o.auth_expires_at,o.expires_at) THEN RAISE invalid_parameter_value; END IF;
    END IF;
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
GRANT SELECT(status) ON public.sms_batch TO sms_notify_writer;
GRANT SELECT(status,chunk_id) ON public.sms_message TO sms_notify_writer;
GRANT SELECT(id,batch_id,status) ON public.sms_chunk TO sms_notify_writer;
GRANT UPDATE(outcome_status,recorded_at) ON public.notify_recipient_outcome TO sms_notify_writer;

CREATE FUNCTION public.notify_result(oid uuid) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE o public.notify_order%ROWTYPE; v public.notify_app_callback_meta%ROWTYPE;
 s text; d text; n int; tid uuid := gen_random_uuid(); t timestamptz; attempt_reason varchar(48); msg record;
BEGIN
  IF session_user NOT IN ('sms_accept', 'sms_scheduler') THEN RAISE insufficient_privilege; END IF;
  SELECT * INTO v FROM public.notify_app_callback_meta WHERE app_id = (SELECT app_id FROM public.notify_order WHERE order_id = oid) FOR SHARE;
  SELECT * INTO STRICT o FROM public.notify_order WHERE order_id = oid FOR UPDATE;
  PERFORM 1 FROM public.notify_leg WHERE order_id = oid ORDER BY leg_id FOR UPDATE;
  -- 在新事务中读旧链已提交快照。绝不对旧表加行锁或从旧链回调本函数。
  IF o.allow_sms THEN
    SELECT l.leg_id,l.recipient_ref,l.status AS current_status,
           CASE
             WHEN m.status='delivered' THEN 'delivered'
             WHEN m.status='failed' THEN 'failed'
             WHEN l.status='unknown_terminal' THEN l.status
             WHEN c.status IN ('uncertain','unknown_terminal') OR b.status='completed_unknown'
               OR m.status IN ('unknown','other') OR l.status='unknown_pending'
               OR l.reconcile_until<=clock_timestamp() THEN 'unknown_pending'
             WHEN c.status='failed' OR b.status IN ('rejected','cancelled','expired') THEN 'failed'
             WHEN m.status='sent' OR c.status='submitted' OR l.status='awaiting_report' THEN 'awaiting_report'
             WHEN b.status='balance_blocked' THEN 'balance_blocked'
             ELSE 'dispatched_sms'
           END AS projected INTO msg
      FROM public.notify_leg l
      JOIN public.notify_sms_bridge_map bm ON (bm.leg_id,bm.activation_generation,bm.recipient_ref)
         =(l.leg_id,l.activation_generation,l.recipient_ref)
      JOIN public.sms_batch b ON b.id=bm.sms_batch_id AND b.app_id=o.app_id
      JOIN public.sms_message m ON (m.batch_id,m.id,m.created_at)
          =(b.id,bm.sms_message_id,bm.sms_message_created_at)
      LEFT JOIN public.sms_chunk c ON c.id=m.chunk_id AND c.batch_id=b.id
     WHERE l.order_id=oid AND l.channel='sms'
       AND l.status IN ('dispatched_sms','awaiting_report','balance_blocked','unknown_pending','unknown_terminal');
    IF FOUND AND msg.projected<>msg.current_status THEN
      UPDATE public.notify_leg SET status=msg.projected,updated_at=clock_timestamp()
        WHERE leg_id=msg.leg_id;
      IF msg.projected IN ('awaiting_report','delivered','failed','unknown_pending') THEN
        INSERT INTO public.notify_recipient_outcome(order_id,leg_id,recipient_ref,outcome_status)
          VALUES (oid,msg.leg_id,msg.recipient_ref,
            CASE msg.projected WHEN 'awaiting_report' THEN 'submitted'
               WHEN 'unknown_pending' THEN 'unknown' ELSE msg.projected END)
          ON CONFLICT(leg_id,recipient_ref) DO UPDATE
            SET outcome_status=excluded.outcome_status,recorded_at=clock_timestamp()
            WHERE public.notify_recipient_outcome.outcome_status IN ('submitted','unknown');
      END IF;
      IF msg.projected NOT IN ('delivered','failed') THEN
        UPDATE public.notify_order SET overall_status='dispatching',state_version=state_version+1,
               updated_at=clock_timestamp() WHERE order_id=oid AND terminal_at IS NULL;
      END IF;
    END IF;
  END IF;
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
         AND (z.reason_code IN ('POLICY_DENIED','PROVIDER_NOT_ACCEPTED','LOCAL_STALL','QUOTA_EXCEEDED','RESULT_UNKNOWN')
           OR (z.reason_code='POST_CHECK_FAILED' AND z.outcome='rejected_policy' AND z.finished_at IS NOT NULL))
       ORDER BY l.leg_ordinal DESC, z.lease_epoch DESC LIMIT 1;
      o.failure_code := attempt_reason;
    END IF;
    IF o.failure_code IS NULL AND EXISTS (SELECT FROM public.notify_leg WHERE order_id = oid AND status = 'rejected_policy') THEN
      o.failure_code := 'POLICY_DENIED';
    END IF;
    o.failure_code := COALESCE(o.failure_code, 'DELIVERY_FAILED');
  END IF;
  d := encode(sha256(convert_to(jsonb_build_array(o.order_id::text, s, o.failure_code)::text, 'UTF8')), 'hex');
  IF o.result_digest = d AND o.terminal_at IS NOT NULL THEN RETURN o.result_version; END IF;
  n := o.result_version + 1; t := clock_timestamp();
  UPDATE public.notify_order
     SET terminal_at = COALESCE(o.terminal_at, t),
         payload_expires_at = CASE WHEN o.category = 'verify' THEN o.otp_expires_at
                                   ELSE COALESCE(o.terminal_at,t) + interval '168 hours' END,
         result_digest = d, result_version = n, overall_status = s, failure_code = o.failure_code,
         state_version = state_version + 1, updated_at = t
   WHERE order_id = oid;
  IF v.app_id IS NOT NULL AND v.v2_callback_enabled
     AND current_setting('sms.notify_callback_v2',true) = 'on' THEN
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
DECLARE t timestamptz; changed int := 0; h_row record;
BEGIN
  IF session_user NOT IN ('sms_accept', 'sms_scheduler') THEN RAISE insufficient_privilege; END IF;
  PERFORM 1 FROM public.notify_order WHERE order_id = p_order_id FOR UPDATE;
  IF NOT FOUND THEN RETURN 0; END IF;
  PERFORM 1 FROM public.notify_leg WHERE order_id = p_order_id ORDER BY leg_id FOR UPDATE;
  PERFORM 1 FROM public.notify_auto_hold WHERE order_id = p_order_id ORDER BY hold_id FOR UPDATE;
  t:=clock_timestamp();
  FOR h_row IN SELECT h.* FROM public.notify_auto_hold h JOIN public.notify_leg l USING(leg_id)
       WHERE h.order_id=p_order_id AND h.state='held'
        AND l.status IN ('unknown_pending','bridge_commit_unknown') AND l.reconcile_until<=t
       ORDER BY h.shanghai_date,h.app_id,h.principal_id
  LOOP
    UPDATE public.notify_auto_app_day SET held=held-h_row.cost_segments,committed=committed+h_row.cost_segments
     WHERE app_id=h_row.app_id AND shanghai_date=h_row.shanghai_date AND held>=h_row.cost_segments;
    IF NOT FOUND THEN RAISE check_violation; END IF;
    UPDATE public.notify_auto_principal_day SET held=held-h_row.cost_segments,committed=committed+h_row.cost_segments
     WHERE app_id=h_row.app_id AND principal_id=h_row.principal_id AND shanghai_date=h_row.shanghai_date AND held>=h_row.cost_segments;
    IF NOT FOUND THEN RAISE check_violation; END IF;
  END LOOP;
  UPDATE public.notify_auto_hold h
     SET state = 'committed_unknown', guard_xid = NULL, updated_at = t
    FROM public.notify_leg l
   WHERE h.leg_id = l.leg_id AND h.order_id = p_order_id AND h.state IN ('held','committed')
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
     OR o.terminal_at IS NULL OR o.result_version < 1
     OR (o.category='notice' AND o.terminal_at + interval '168 hours' > t)
     OR (o.category='verify' AND o.otp_expires_at > t)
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
