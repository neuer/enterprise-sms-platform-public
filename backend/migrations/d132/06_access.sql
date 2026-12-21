-- 仅通过旧版本表判断新旧头，不以新表探测失败作为旧头证据。
GRANT SELECT(version_num) ON public.alembic_version TO sms_send, sms_callback, sms_export, sms_scheduler;
GRANT SELECT(step_no,migration_rev,step_name,ddl_sha256) ON public.notify_migration_substeps TO sms_accept;
GRANT SELECT ON public.notify_credential, public.notify_principal, public.notify_policy_active, public.notify_credential_policy TO sms_auth;
GRANT SELECT, INSERT ON public.notify_idempotency, public.notify_intent_guard, public.notify_intent_biz_map, public.notify_order,
 public.notify_order_jti, public.notify_leg, public.notify_sms_slot, public.notify_outbox TO sms_accept;
GRANT INSERT ON public.notify_leg_target_secret TO sms_accept;
GRANT SELECT ON public.notify_app_budget_policy, public.notify_app_budget_active, public.notify_principal, public.notify_policy_active,
 public.notify_credential_policy, public.notify_app_template_grant, public.notify_approval, public.notify_leg_attempt,
 public.notify_auto_hold, public.notify_sms_bridge_map, public.notify_recipient_outcome TO sms_accept;
GRANT SELECT(credential_id, app_id, principal_id, kind, policy_id, scopes, expires_at, revoked_at, credential_daily_sms_cap) ON public.notify_credential TO sms_accept;
GRANT UPDATE(status, lease_id, lease_epoch, lease_until, updated_at, activation_generation, queued_bytes) ON public.notify_leg TO sms_accept;
GRANT UPDATE(updated_at, merge_count) ON public.notify_order TO sms_accept;
GRANT UPDATE(updated_at, order_id, acceptance_state, fix_attempts_used, retry_same_used, page_count) ON public.notify_intent_guard TO sms_accept;
GRANT SELECT(order_id, overall_status, terminal_at, payload_expires_at, payload_erased_at, legal_hold_until, reconcile_until) ON public.notify_order TO sms_scheduler;
GRANT SELECT(leg_id, order_id, status, lease_until, reconcile_until) ON public.notify_leg TO sms_scheduler;
GRANT SELECT(queue_name, realtime_streak, max_inflight) ON public.notify_dispatch_cursor TO sms_accept;
GRANT SELECT, UPDATE(realtime_streak, updated_at) ON public.notify_dispatch_cursor TO sms_scheduler;
GRANT SELECT, UPDATE(status, lease_id, lease_epoch, publish_attempts, next_check_at, not_before) ON public.notify_outbox TO sms_scheduler;
GRANT SELECT(outbox_id, leg_id, invoke_started_at, finished_at, outcome, task_seq, generation) ON public.notify_leg_attempt TO sms_scheduler;
GRANT SELECT, INSERT, UPDATE(queued_count, queued_bytes, next_slot_at, cooldown_until) ON public.notify_bucket_backlog TO sms_accept;
GRANT SELECT, INSERT ON public.notify_target_pacer TO sms_accept;
GRANT SELECT ON public.notify_app_callback_meta TO sms_callback;
GRANT SELECT ON public.notify_callback_task TO sms_accept;
GRANT SELECT(id, kind, status, resource_id, generation, task_seq) ON public.notify_outbox TO sms_callback;

ALTER TABLE public.notify_outbox ENABLE ROW LEVEL SECURITY;
CREATE POLICY outbox_notify_callback ON public.notify_outbox TO sms_callback
 USING (kind = 'notify_callback') WITH CHECK (kind = 'notify_callback');
CREATE POLICY outbox_notify_services ON public.notify_outbox TO sms_scheduler, sms_accept, sms_notify_writer
 USING (true) WITH CHECK (true);
CREATE POLICY outbox_channel ON public.notify_outbox TO sms_channel_definer
 USING (kind = 'channel_attempt') WITH CHECK (kind = 'channel_attempt');

GRANT SELECT(key_prefix, key_hash, cred_hash_version, prev_cred_hash_version, prev_key_expires_at, revoked_at, expires_at),
 UPDATE(key_prefix, key_hash, cred_hash_version, prev_key_prefix, prev_key_hash, prev_cred_hash_version, prev_key_expires_at, revoked_at, revoked_reason)
 ON public.notify_credential TO sms_notify_writer;

CREATE FUNCTION public.notify_rotate(cid uuid, expected int, new_prefix text, new_hash text, next_ver int, grace int)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE t timestamptz;
BEGIN
  IF session_user <> 'sms_auth' OR new_prefix IS NULL OR new_prefix !~ '^[a-zA-Z0-9_]{12}$' OR new_hash IS NULL OR new_hash !~ '^[0-9a-f]{64}$'
     OR grace IS NULL OR grace NOT BETWEEN 1 AND 900 OR next_ver IS NULL OR next_ver NOT BETWEEN 1 AND 32767 THEN
    RAISE invalid_parameter_value;
  END IF;
  PERFORM 1 FROM public.notify_credential WHERE credential_id = cid FOR UPDATE;
  t := clock_timestamp();
  UPDATE public.notify_credential
     SET prev_key_prefix = key_prefix, prev_key_hash = key_hash, prev_cred_hash_version = cred_hash_version,
         prev_key_expires_at = LEAST(t + make_interval(secs => grace), expires_at),
         key_prefix = new_prefix, key_hash = new_hash, cred_hash_version = next_ver
   WHERE credential_id = cid AND revoked_at IS NULL AND expires_at > t AND cred_hash_version = expected AND next_ver > expected
     AND key_hash <> new_hash AND (prev_key_expires_at IS NULL OR prev_key_expires_at <= t);
  IF NOT FOUND THEN RAISE no_data_found; END IF;
END $$;
ALTER FUNCTION public.notify_rotate(uuid, int, text, text, int, int) OWNER TO sms_notify_writer;
REVOKE ALL ON FUNCTION public.notify_rotate(uuid, int, text, text, int, int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.notify_rotate(uuid, int, text, text, int, int) TO sms_auth;

CREATE FUNCTION public.notify_revoke(cid uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  IF session_user <> 'sms_auth' THEN RAISE insufficient_privilege; END IF;
  UPDATE public.notify_credential SET revoked_at = clock_timestamp(), revoked_reason = 'ADMIN_REVOKE'
   WHERE credential_id = cid AND revoked_at IS NULL;
  RETURN FOUND;
END $$;
ALTER FUNCTION public.notify_revoke(uuid) OWNER TO sms_notify_writer;
REVOKE ALL ON FUNCTION public.notify_revoke(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.notify_revoke(uuid) TO sms_auth;

CREATE FUNCTION public.notify_extend(oid uuid, iss text, j text, issued bigint, ends bigint, pd text, fp text)
RETURNS timestamptz LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE o public.notify_order%ROWTYPE; t timestamptz; cap timestamptz;
BEGIN
  IF session_user <> 'sms_accept' OR iss = 'service_direct' OR j IS NULL OR length(j) NOT BETWEEN 1 AND 64 OR ends IS NULL OR issued IS NULL THEN
    RAISE insufficient_privilege;
  END IF;
  SELECT * INTO STRICT o FROM public.notify_order WHERE order_id = oid AND issuer = iss AND plan_digest = pd AND request_fingerprint = fp;
  PERFORM public.lock_notify_authority((SELECT leg_id FROM public.notify_leg WHERE order_id = oid ORDER BY (channel = 'sms') DESC, leg_id LIMIT 1));
  PERFORM 1 FROM public.notify_intent_guard WHERE app_id = o.app_id AND principal_id = o.principal_id AND intent_id = o.intent_id AND order_id = oid FOR UPDATE;
  IF NOT FOUND THEN RAISE no_data_found; END IF;
  INSERT INTO public.notify_order_jti(issuer, aud, app_id, jti, order_id, plan_digest, iat, exp)
  VALUES (iss, 'qingluan-v2', o.app_id, j, oid, pd, issued, ends);
  SELECT * INTO STRICT o FROM public.notify_order WHERE order_id = oid FOR UPDATE;
  t := clock_timestamp(); cap := LEAST(o.expires_at, to_timestamp(ends));
  IF issued > extract(epoch FROM t) + 60 OR cap <= t OR cap <= o.auth_expires_at OR o.overall_status NOT IN ('pending_approval', 'queued', 'dispatching')
     OR EXISTS (SELECT FROM public.notify_order_jti WHERE order_id = oid AND jti <> j AND (iat >= issued OR exp >= ends))
     OR NOT EXISTS (
          SELECT FROM public.notify_principal p
          JOIN public.notify_policy_active v ON (v.app_id, v.policy_id) = (p.app_id, p.active_policy_id)
          JOIN public.notify_credential c ON c.credential_id = o.credential_id
          WHERE p.principal_id = o.principal_id AND p.is_active AND p.owner_auth_generation = o.owner_auth_generation
            AND v.active_version = o.policy_version AND c.revoked_at IS NULL AND c.expires_at > t
        ) THEN
    RAISE insufficient_privilege;
  END IF;
  SET CONSTRAINTS public.fk_jti_order IMMEDIATE;
  UPDATE public.notify_order SET auth_expires_at = cap, state_version = state_version + 1, updated_at = t WHERE order_id = oid;
  RETURN cap;
END $$;
ALTER FUNCTION public.notify_extend(uuid, text, text, bigint, bigint, text, text) OWNER TO sms_notify_writer;
REVOKE ALL ON FUNCTION public.notify_extend(uuid, text, text, bigint, bigint, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.notify_extend(uuid, text, text, bigint, bigint, text, text) TO sms_accept;

CREATE FUNCTION public.notify_guard_intent() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.fix_attempts_used < OLD.fix_attempts_used OR NEW.retry_same_used < OLD.retry_same_used OR NEW.lookup_attempts_used < OLD.lookup_attempts_used
     OR NEW.page_count < OLD.page_count OR NEW.state_version < OLD.state_version OR (OLD.order_id IS NOT NULL AND NEW.order_id IS DISTINCT FROM OLD.order_id)
     OR (OLD.acceptance_state = 'unknown' AND NEW.acceptance_state = 'none') THEN
    RAISE check_violation;
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.notify_guard_intent() FROM PUBLIC;
CREATE TRIGGER guard_intent BEFORE UPDATE ON public.notify_intent_guard FOR EACH ROW EXECUTE FUNCTION public.notify_guard_intent();
GRANT SELECT, INSERT ON public.notify_recipient_outcome TO sms_notify_writer;
