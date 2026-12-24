CREATE FUNCTION public.notify_immutable() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF TG_OP = 'DELETE' OR TG_NARGS = 0 THEN
    RAISE EXCEPTION 'append only %', TG_TABLE_NAME USING ERRCODE = '23514';
  END IF;
  FOR i IN 0..TG_NARGS - 1 LOOP
    IF (to_jsonb(NEW) -> TG_ARGV[i]) IS DISTINCT FROM (to_jsonb(OLD) -> TG_ARGV[i]) THEN
      RAISE EXCEPTION 'immutable identity %', TG_TABLE_NAME USING ERRCODE = '23514';
    END IF;
  END LOOP;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.notify_immutable() FROM PUBLIC;

CREATE TRIGGER immutable_credential BEFORE UPDATE OR DELETE ON public.notify_credential
 FOR EACH ROW EXECUTE FUNCTION public.notify_immutable('credential_id','app_id','principal_id','kind','policy_id','created_by','created_at');
CREATE TRIGGER immutable_principal BEFORE UPDATE OR DELETE ON public.notify_principal
 FOR EACH ROW EXECUTE FUNCTION public.notify_immutable('app_id','principal_id','kind','active_policy_id','host_issuer','require_initiator');
CREATE TRIGGER immutable_policy BEFORE UPDATE OR DELETE ON public.notify_credential_policy
 FOR EACH ROW EXECUTE FUNCTION public.notify_immutable();
CREATE TRIGGER immutable_budget BEFORE UPDATE OR DELETE ON public.notify_app_budget_policy
 FOR EACH ROW EXECUTE FUNCTION public.notify_immutable();
CREATE TRIGGER immutable_grant BEFORE UPDATE OR DELETE ON public.notify_app_template_grant
 FOR EACH ROW EXECUTE FUNCTION public.notify_immutable('app_id','template_kind','template_id','version','channel','category','content_digest','sign_id','variable_schema','template_source_enc','source_version','created_by','created_at');
CREATE TRIGGER immutable_order BEFORE UPDATE ON public.notify_order FOR EACH ROW EXECUTE FUNCTION public.notify_immutable(
 'order_id','order_no','app_id','principal_id','credential_id','owner_auth_generation','policy_id','policy_version','category',
 'lane','strategy_mode','plan_digest','request_fingerprint','intent_id','issuer','quota_cost_expected','otp_expires_at','expires_at',
 'allow_sms','max_sms_segments','incident_key','copilot','initiator_id','payload_bytes','recipient_cost');
CREATE TRIGGER immutable_leg BEFORE UPDATE ON public.notify_leg FOR EACH ROW EXECUTE FUNCTION public.notify_immutable(
 'leg_id','order_id','leg_ordinal','channel','provider_bucket_id','recipient_ref','template_kind','template_id','template_version','template_digest','fallback_from');
CREATE TRIGGER immutable_route BEFORE UPDATE ON public.notify_outbox FOR EACH ROW EXECUTE FUNCTION public.notify_immutable(
 'id','kind','resource_id','generation','task_seq','expires_at');
CREATE TRIGGER immutable_biz BEFORE UPDATE ON public.notify_intent_biz_map FOR EACH ROW EXECUTE FUNCTION public.notify_immutable();
CREATE TRIGGER immutable_jti BEFORE UPDATE ON public.notify_order_jti FOR EACH ROW EXECUTE FUNCTION public.notify_immutable();
CREATE TRIGGER immutable_evidence BEFORE UPDATE ON public.notify_channel_attempt_evidence FOR EACH ROW EXECUTE FUNCTION public.notify_immutable();
CREATE TRIGGER immutable_callback BEFORE UPDATE ON public.notify_callback_task FOR EACH ROW EXECUTE FUNCTION public.notify_immutable(
 'task_id','app_id','order_id','event_kind','result_version','callback_config_ver','callback_key_version','created_at','url_sha256','secret_cipher_sha256','overall_status','reason_code','payload_digest');
CREATE TRIGGER immutable_approval BEFORE UPDATE ON public.notify_approval FOR EACH ROW EXECUTE FUNCTION public.notify_immutable(
 'order_id','approval_id','generation','plan_digest','reserved_bytes','reserved_recipient_cost','quota_scopes_json','owner_account_id','initiator_account_id','copilot','expires_at');

CREATE FUNCTION public.notify_monotone() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF TG_TABLE_NAME = 'notify_draft_quota' THEN
    IF NEW.window_epoch < OLD.window_epoch OR (NEW.window_epoch = OLD.window_epoch AND NEW.window_created < OLD.window_created) THEN
      RAISE EXCEPTION 'stale epoch' USING ERRCODE = '23514';
    END IF;
  ELSIF TG_TABLE_NAME = 'notify_principal' THEN
    IF NEW.owner_auth_generation <> OLD.owner_auth_generation + (NEW.owner_account_id <> OLD.owner_account_id)::int THEN
      RAISE EXCEPTION 'owner generation' USING ERRCODE = '23514';
    END IF;
  ELSIF TG_TABLE_NAME = 'notify_approval' THEN
    IF OLD.status <> 'pending' OR NEW.status = 'pending' THEN
      RAISE EXCEPTION 'approval final' USING ERRCODE = '23514';
    END IF;
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.notify_monotone() FROM PUBLIC;
CREATE TRIGGER owner_generation BEFORE UPDATE ON public.notify_principal FOR EACH ROW EXECUTE FUNCTION public.notify_monotone();
CREATE TRIGGER monotone_draft BEFORE UPDATE ON public.notify_draft_quota FOR EACH ROW EXECUTE FUNCTION public.notify_monotone();
CREATE TRIGGER approval_once BEFORE UPDATE ON public.notify_approval FOR EACH ROW EXECUTE FUNCTION public.notify_monotone();

GRANT SELECT(id, status, allowed_categories, dept) ON public.app TO sms_channel_auth_verifier;
GRANT SELECT(id, status, dept) ON public.user_account TO sms_channel_auth_verifier;
GRANT SELECT ON public.notify_order, public.notify_leg, public.notify_principal, public.notify_policy_active,
 public.notify_credential_policy, public.notify_app_budget_active, public.notify_app_budget_policy,
 public.notify_app_template_grant TO sms_channel_auth_verifier;
GRANT SELECT(credential_id, app_id, principal_id, kind, policy_id, revoked_at, expires_at, scopes, credential_daily_sms_cap)
 ON public.notify_credential TO sms_channel_auth_verifier;
GRANT UPDATE(updated_at) ON public.notify_principal, public.notify_policy_active, public.notify_app_budget_active TO sms_channel_auth_verifier;
GRANT UPDATE(revoked_reason) ON public.notify_credential TO sms_channel_auth_verifier;
GRANT UPDATE(is_active) ON public.notify_app_template_grant TO sms_channel_auth_verifier;

-- 视图所有者按主键序加共享行锁，调用方不获得旧表更新权。
CREATE VIEW public.notify_account_lock WITH (security_barrier = true) AS
 SELECT id,dept,status FROM public.user_account ORDER BY id FOR SHARE;
REVOKE ALL ON public.notify_account_lock FROM PUBLIC;
GRANT SELECT ON public.notify_account_lock TO sms_notify_writer,sms_channel_auth_verifier;

CREATE FUNCTION public.lock_notify_authority(p_leg_id uuid) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE k record;
BEGIN
  SELECT o.app_id, o.principal_id, o.policy_id, o.credential_id, l.template_id, l.template_kind, l.template_version, l.channel
    INTO STRICT k
    FROM public.notify_leg l JOIN public.notify_order o USING (order_id)
   WHERE l.leg_id = p_leg_id;
  PERFORM 1 FROM public.notify_account_lock u WHERE u.id IN (
    SELECT p.owner_account_id FROM public.notify_principal p
      WHERE p.app_id=k.app_id AND p.principal_id=k.principal_id
    UNION ALL SELECT o.initiator_id FROM public.notify_order o
      JOIN public.notify_leg l USING(order_id) WHERE l.leg_id=p_leg_id
  ) ORDER BY u.id;
  IF k.channel = 'sms' THEN
    PERFORM 1 FROM public.notify_app_budget_active WHERE app_id = k.app_id FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'budget missing' USING ERRCODE = '42501'; END IF;
  END IF;
  PERFORM 1 FROM public.notify_principal WHERE app_id = k.app_id AND principal_id = k.principal_id FOR SHARE;
  PERFORM 1 FROM public.notify_policy_active WHERE app_id = k.app_id AND policy_id = k.policy_id FOR SHARE;
  PERFORM 1 FROM public.notify_credential WHERE credential_id = k.credential_id FOR SHARE;
  IF k.template_id IS NOT NULL THEN
    PERFORM 1 FROM public.notify_app_template_grant g
     WHERE (g.app_id, g.template_kind, g.template_id, g.version, g.channel)
         = (k.app_id, k.template_kind, k.template_id, k.template_version, k.channel)
       FOR SHARE;
  END IF;
END $$;
ALTER FUNCTION public.lock_notify_authority(uuid) OWNER TO sms_channel_auth_verifier;
REVOKE ALL ON FUNCTION public.lock_notify_authority(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.lock_notify_authority(uuid) TO sms_channel_definer, sms_accept;

CREATE FUNCTION public.verify_channel_leg_live_auth(p_leg_id uuid)
RETURNS TABLE(is_allowed boolean, deny_code varchar(32), effective_policy_version bigint, hard_deadline timestamptz)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE now_ts timestamptz := clock_timestamp();
BEGIN
  RETURN QUERY WITH facts AS (
    SELECT v.active_version AS ver,
      LEAST(l.hard_expires_at, o.expires_at, o.auth_expires_at, c.expires_at, o.otp_expires_at) AS deadline,
      (a.status = 1 AND u.status = 1 AND u.dept <> '' AND u.dept=a.dept AND p.is_active
       AND (o.issuer = 'service_direct' AND p.kind='standard_service' AND NOT p.require_initiator
         OR o.issuer = p.host_issuer AND p.require_initiator = o.copilot)
       AND (NOT o.copilot OR EXISTS (SELECT FROM public.user_account actor
           WHERE actor.id=o.initiator_id AND actor.status=1 AND actor.dept=a.dept)) AND c.revoked_at IS NULL AND
       p.owner_auth_generation = o.owner_auth_generation AND v.active_version = o.policy_version AND
       'send' = ANY(c.scopes) AND o.category = ANY(regexp_split_to_array(a.allowed_categories, '\s*,\s*')) AND
       l.channel = ANY(cp.allowed_channels) AND o.category = ANY(cp.allowed_categories) AND o.lane = ANY(cp.allowed_lanes) AND
       o.overall_status::text IN ('queued', 'dispatching') AND o.payload_erased_at IS NULL AND l.payload_erased_at IS NULL AND
       (o.category <> 'verify' OR (l.channel = 'sms' AND p.kind = 'standard_service' AND o.otp_expires_at IS NOT NULL)) AND
       ((l.template_id IS NULL AND p.kind = 'standard_service' AND o.category = 'notice' AND l.channel <> 'sms'
         AND cp.allow_inline_map -> l.channel::text = 'true'::jsonb)
        OR (g.is_active AND g.content_digest = l.template_digest AND g.category = o.category)) AND
       (l.channel <> 'sms' OR (o.allow_sms AND o.quota_cost_expected BETWEEN 1 AND o.max_sms_segments
         AND bp.daily_auto_sms_limit > 0 AND cp.principal_auto_sms_daily_segments > 0
         AND COALESCE(c.credential_daily_sms_cap, 1) > 0 AND (o.issuer <> 'service_direct' OR
              (p.kind = 'standard_service' AND cp.allow_service_auto_sms))))
      ) AS valid
    FROM public.notify_leg l
    JOIN public.notify_order o USING (order_id)
    JOIN public.app a ON a.id = o.app_id
    JOIN public.notify_principal p ON (p.app_id, p.principal_id, p.active_policy_id) = (o.app_id, o.principal_id, o.policy_id)
    JOIN public.user_account u ON u.id = p.owner_account_id
    JOIN public.notify_credential c ON (c.app_id, c.principal_id, c.credential_id, c.policy_id) = (o.app_id, o.principal_id, o.credential_id, o.policy_id)
    JOIN public.notify_policy_active v ON (v.app_id, v.policy_id) = (o.app_id, o.policy_id)
    JOIN public.notify_credential_policy cp ON (cp.app_id, cp.policy_id, cp.version) = (v.app_id, v.policy_id, v.active_version)
    LEFT JOIN public.notify_app_budget_active b ON b.app_id = o.app_id
    LEFT JOIN public.notify_app_budget_policy bp ON (bp.app_id, bp.version) = (b.app_id, b.active_version)
    LEFT JOIN public.notify_app_template_grant g
      ON (g.app_id, g.template_kind, g.template_id, g.version, g.channel)
       = (o.app_id, l.template_kind, l.template_id, l.template_version, l.channel)
    WHERE l.leg_id = p_leg_id
  )
  SELECT (valid IS TRUE AND now_ts < deadline),
    CASE WHEN valid IS NOT TRUE THEN 'AUTH_REVOKED' WHEN now_ts >= deadline THEN 'EXPIRED' END::varchar,
    ver, deadline FROM facts;
  IF NOT FOUND THEN RETURN QUERY SELECT false, 'MISSING'::varchar, NULL::bigint, NULL::timestamptz; END IF;
END $$;
ALTER FUNCTION public.verify_channel_leg_live_auth(uuid) OWNER TO sms_channel_auth_verifier;
REVOKE ALL ON FUNCTION public.verify_channel_leg_live_auth(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.verify_channel_leg_live_auth(uuid) TO sms_channel_definer;

-- 来源行始终可见。关联丢失、授权撤销或状态不符时只关闭出站，不能把桥接批变成原生批。
-- 视图不会向 v1 角色开放验权函数、原始授权行或其他业务列。两处事实表达式由测试逐字对照。
CREATE VIEW public.v_bridged_sms_batches
WITH (security_barrier = true) AS
SELECT src.sms_batch_id, src.app_id, src.origin,
  COALESCE((
    WITH facts AS (
    SELECT v.active_version AS ver,
      LEAST(l.hard_expires_at, o.expires_at, o.auth_expires_at, c.expires_at, o.otp_expires_at) AS deadline,
      (a.status = 1 AND u.status = 1 AND u.dept <> '' AND u.dept=a.dept AND p.is_active
       AND (o.issuer = 'service_direct' AND p.kind='standard_service' AND NOT p.require_initiator
         OR o.issuer = p.host_issuer AND p.require_initiator = o.copilot)
       AND (NOT o.copilot OR EXISTS (SELECT FROM public.user_account actor
           WHERE actor.id=o.initiator_id AND actor.status=1 AND actor.dept=a.dept)) AND c.revoked_at IS NULL AND
       p.owner_auth_generation = o.owner_auth_generation AND v.active_version = o.policy_version AND
       'send' = ANY(c.scopes) AND o.category = ANY(regexp_split_to_array(a.allowed_categories, '\s*,\s*')) AND
       l.channel = ANY(cp.allowed_channels) AND o.category = ANY(cp.allowed_categories) AND o.lane = ANY(cp.allowed_lanes) AND
       o.overall_status::text IN ('queued', 'dispatching') AND o.payload_erased_at IS NULL AND l.payload_erased_at IS NULL AND
       (o.category <> 'verify' OR (l.channel = 'sms' AND p.kind = 'standard_service' AND o.otp_expires_at IS NOT NULL)) AND
       ((l.template_id IS NULL AND p.kind = 'standard_service' AND o.category = 'notice' AND l.channel <> 'sms'
         AND cp.allow_inline_map -> l.channel::text = 'true'::jsonb)
        OR (g.is_active AND g.content_digest = l.template_digest AND g.category = o.category)) AND
       (l.channel <> 'sms' OR (o.allow_sms AND o.quota_cost_expected BETWEEN 1 AND o.max_sms_segments
         AND bp.daily_auto_sms_limit > 0 AND cp.principal_auto_sms_daily_segments > 0
         AND COALESCE(c.credential_daily_sms_cap, 1) > 0 AND (o.issuer <> 'service_direct' OR
              (p.kind = 'standard_service' AND cp.allow_service_auto_sms))))
      ) AS valid
    FROM public.notify_leg l
    JOIN public.notify_order o USING (order_id)
    JOIN public.app a ON a.id = o.app_id
    JOIN public.notify_principal p ON (p.app_id, p.principal_id, p.active_policy_id) = (o.app_id, o.principal_id, o.policy_id)
    JOIN public.user_account u ON u.id = p.owner_account_id
    JOIN public.notify_credential c ON (c.app_id, c.principal_id, c.credential_id, c.policy_id) = (o.app_id, o.principal_id, o.credential_id, o.policy_id)
    JOIN public.notify_policy_active v ON (v.app_id, v.policy_id) = (o.app_id, o.policy_id)
    JOIN public.notify_credential_policy cp ON (cp.app_id, cp.policy_id, cp.version) = (v.app_id, v.policy_id, v.active_version)
    LEFT JOIN public.notify_app_budget_active b ON b.app_id = o.app_id
    LEFT JOIN public.notify_app_budget_policy bp ON (bp.app_id, bp.version) = (b.app_id, b.active_version)
    LEFT JOIN public.notify_app_template_grant g
      ON (g.app_id, g.template_kind, g.template_id, g.version, g.channel)
       = (o.app_id, l.template_kind, l.template_id, l.template_version, l.channel)
    JOIN public.notify_sms_bridge_map m ON (m.leg_id, m.activation_generation) =
         (l.leg_id, l.activation_generation)
    WHERE m.sms_batch_id=src.sms_batch_id AND o.app_id=src.app_id
      AND l.channel='sms' AND l.status::text IN ('dispatched_sms','balance_blocked')
      AND m.recipient_ref=l.recipient_ref AND m.hard_expires_at=src.hard_expires_at
    )
    SELECT LEAST(src.hard_expires_at, deadline) FROM facts WHERE valid IS TRUE
  ), '-infinity'::timestamptz) AS hard_expires_at
FROM public.notify_bridged_sms_batches src;
REVOKE ALL ON public.notify_bridged_sms_batches FROM PUBLIC;
REVOKE ALL ON public.v_bridged_sms_batches FROM PUBLIC;
GRANT SELECT ON public.v_bridged_sms_batches TO sms_accept, sms_send, sms_callback, sms_export;
