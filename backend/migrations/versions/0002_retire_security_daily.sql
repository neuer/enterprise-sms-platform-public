-- 仅归档日报数据。历史短信、正常任务和审计行不变。
DROP VIEW security_daily_audit_evidence;
REVOKE ALL ON TABLE security_daily_report, security_daily_delivery_request,
    security_daily_recipient FROM sms_accept, sms_send;
REVOKE ALL ON SEQUENCE security_daily_report_id_seq FROM sms_accept, sms_send;

-- 与运行配置物理分离。历史配置按原值归档，不对任何运行角色授权。
CREATE TABLE security_daily_config_archive (
    LIKE sys_config INCLUDING INDEXES,
    CHECK (starts_with(key, 'security_daily_'))
);
WITH archived AS (
    DELETE FROM sys_config
    WHERE starts_with(key, 'security_daily_')
    RETURNING key, value, value_type, description, updated_by, updated_at
)
INSERT INTO security_daily_config_archive
    (key, value, value_type, description, updated_by, updated_at)
SELECT key, value, value_type, description, updated_by, updated_at
FROM archived;

ALTER POLICY sys_config_accept_all ON sys_config
    USING (NOT starts_with(key, 'security_daily_'))
    WITH CHECK (NOT starts_with(key, 'security_daily_'));
ALTER POLICY sys_config_callback_select ON sys_config
    USING (NOT starts_with(key, 'security_daily_'));
ALTER POLICY sys_config_nonsecret_select ON sys_config
    USING (key <> 'alert_wecom_webhook' AND NOT starts_with(key, 'security_daily_'));

-- 已撤销的手动任务不再重投或允许人工重试。completed 只关闭调度，不代表邮件送达。
UPDATE outbox_event
SET state='completed', completed_at=now(), updated_at=now(),
    lease_id=NULL, lease_expires_at=NULL, last_error='security_daily_retired'
WHERE task_name='app.tasks.outbox.trigger_job'
  AND event_type='job.trigger' AND aggregate_type='job'
  AND aggregate_id='security_daily_generate'
  AND args='["app.tasks.security_daily_generate"]'::jsonb
  AND state<>'completed';

-- 撤销退役的采集、配置、调度与投递主体，其余系统主体及签名校验保持不变。
CREATE OR REPLACE FUNCTION enforce_live_audit_principal()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
DECLARE
  context_kind text := NULLIF(current_setting('sms.audit_subject_kind', TRUE),'');
  context_actor text := NULLIF(current_setting('sms.audit_actor_name', TRUE),'');
  context_account bigint := NULLIF(
    current_setting('sms.audit_account_id', TRUE),''
  )::bigint;
  context_identity bigint := NULLIF(
    current_setting('sms.audit_identity_id', TRUE),''
  )::bigint;
  context_app bigint := NULLIF(current_setting('sms.audit_app_id', TRUE),'')::bigint;
  context_correlation text := NULLIF(
    current_setting('sms.correlation_id', TRUE),''
  );
  context_signature text := NULLIF(
    current_setting('sms.audit_context_signature', TRUE),''
  );
  context_action text := NULLIF(current_setting('sms.audit_action', TRUE),'');
  context_domain text := NULLIF(
    current_setting('sms.audit_producer_domain', TRUE),''
  );
  audit_key bytea;
  expected_signature text;
  signature_payload text;
  stable_context boolean := FALSE;
  system_allowed boolean := FALSE;
BEGIN
  stable_context := (
    context_actor IS NOT NULL
    AND context_correlation IS NOT NULL
    AND (
      (context_kind='human' AND context_account IS NOT NULL
       AND context_identity IS NOT NULL AND context_app IS NULL)
      OR
      (context_kind='api_app' AND context_account IS NULL
       AND context_identity IS NULL AND context_app IS NOT NULL)
    )
  );

  IF stable_context THEN
    IF session_user<>'sms_owner' THEN
      SELECT key_material INTO audit_key
      FROM public.audit_context_signing_key WHERE key_kind='principal';
      IF audit_key IS NULL THEN
        RAISE EXCEPTION 'audit context signing key is unavailable'
          USING ERRCODE='23514';
      END IF;
      signature_payload := concat_ws(E'\n',
        'v2',txid_current()::text,
        encode(convert_to(session_user,'UTF8'),'hex'),
        encode(convert_to(context_correlation,'UTF8'),'hex'),
        encode(convert_to(context_kind,'UTF8'),'hex'),
        encode(convert_to(context_actor,'UTF8'),'hex'),
        coalesce(context_account::text,''),
        coalesce(context_identity::text,''),
        coalesce(context_app::text,'')
      );
      expected_signature := encode(
        public.hmac(convert_to(signature_payload,'UTF8'),audit_key,'sha256'),
        'hex'
      );
      IF context_signature IS NULL
         OR length(context_signature)<>64
         OR context_signature IS DISTINCT FROM expected_signature
      THEN
        RAISE EXCEPTION 'audit context signature is invalid'
          USING ERRCODE='23514';
      END IF;
    END IF;
    IF NEW.actor_subject_kind<>'legacy_unknown'
       AND (
         NEW.actor_subject_kind IS DISTINCT FROM context_kind
         OR NEW.actor IS DISTINCT FROM context_actor
         OR NEW.actor_account_id IS DISTINCT FROM context_account
         OR NEW.actor_identity_id IS DISTINCT FROM context_identity
         OR NEW.actor_app_id IS DISTINCT FROM context_app
       )
    THEN
      RAISE EXCEPTION 'audit subject does not match authenticated context'
        USING ERRCODE='23514';
    END IF;
    NEW.correlation_id := context_correlation::uuid;
    NEW.actor_subject_kind := context_kind;
    NEW.actor := context_actor;
    NEW.actor_account_id := context_account;
    NEW.actor_identity_id := context_identity;
    NEW.actor_app_id := context_app;
    RETURN NEW;
  END IF;

  IF NEW.actor_subject_kind IN ('human','api_app','legacy_unknown') THEN
    RAISE EXCEPTION 'live audit event has no authenticated actor context'
      USING ERRCODE='23514';
  END IF;

  IF NEW.actor_subject_kind='system' THEN
    IF NEW.actor_account_id IS NOT NULL OR NEW.actor_identity_id IS NOT NULL
       OR NEW.actor_app_id IS NOT NULL
    THEN
      RAISE EXCEPTION 'system audit event cannot name a stable user or app'
        USING ERRCODE='23514';
    END IF;

    IF context_kind IS DISTINCT FROM 'system'
       OR context_actor IS DISTINCT FROM NEW.actor
       OR context_action IS DISTINCT FROM NEW.action
       OR context_domain NOT IN ('api','realtime','bulk')
       OR context_correlation IS NULL
    THEN
      RAISE EXCEPTION 'system audit event has no authenticated producer context'
        USING ERRCODE='23514';
    END IF;

    IF session_user<>'sms_owner' THEN
      SELECT key_material INTO audit_key
      FROM public.audit_context_signing_key
      WHERE key_kind='system:' || context_domain;
      IF audit_key IS NULL THEN
        RAISE EXCEPTION 'system audit signing key is unavailable'
          USING ERRCODE='23514';
      END IF;
      signature_payload := concat_ws(E'\n',
        'system-v2',txid_current()::text,
        encode(convert_to(session_user,'UTF8'),'hex'),
        encode(convert_to(context_correlation,'UTF8'),'hex'),
        encode(convert_to(context_domain,'UTF8'),'hex'),
        encode(convert_to(context_actor,'UTF8'),'hex'),
        encode(convert_to(context_action,'UTF8'),'hex')
      );
      expected_signature := encode(
        public.hmac(convert_to(signature_payload,'UTF8'),audit_key,'sha256'),
        'hex'
      );
      IF context_signature IS NULL
         OR length(context_signature)<>64
         OR context_signature IS DISTINCT FROM expected_signature
      THEN
        RAISE EXCEPTION 'system audit context signature is invalid'
          USING ERRCODE='23514';
      END IF;
    END IF;

    system_allowed := session_user='sms_owner'
      OR (context_domain='api' AND (
          (session_user='sms_auth' AND NEW.actor='auth-system'
           AND NEW.action IN (
             'account_source_conflict','auth_account_locked','auth_ip_banned'))
          OR (session_user='sms_accept' AND (
            (NEW.actor IN (
                  'system:usage-projection','system:usage-projection-auto',
                  'operator:usage-projection-cli')
                AND NEW.action='usage_projection_rebuild')))))
      OR (context_domain='realtime' AND session_user='sms_send' AND (
          (NEW.action='sensitive_hit' AND NEW.object_type='sms_uncertain_resolution'
           AND NEW.actor ~ '^system_resend:[1-9][0-9]*$'
           AND jsonb_typeof(NEW.after_val->'hit_count')='number'
           AND EXISTS (
             SELECT 1 FROM sms_uncertain_resolution r
             JOIN sms_chunk c ON c.id=r.chunk_id AND c.batch_id=r.batch_id
             JOIN sms_batch b ON b.id=r.batch_id
             JOIN user_account proposer ON proposer.id=r.proposer_account_id
             JOIN user_account confirmer ON confirmer.id=r.confirmer_account_id
             WHERE NEW.actor='system_resend:' || r.id::text
               AND NEW.object_id=r.id::text
               AND NEW.after_val->>'effect_generation'=r.effect_generation::text
               AND r.action='resend_new_batch'
               AND r.state IN ('approved','effect_pending','applying','retryable_effect_error')
               AND r.proposer_account_id<>r.confirmer_account_id
               AND proposer.status=1 AND proposer.role='admin'
               AND confirmer.status=1 AND confirmer.role='admin'
               AND c.status='unknown_terminal'
               AND b.channel=r.source_channel AND b.category=r.source_category
               AND b.dept=r.source_dept
               AND b.app_id IS NOT DISTINCT FROM r.source_app_id
           ))
          OR
          (NEW.action='message_send' AND NEW.object_type='batch'
           AND NEW.actor ~ '^system_resend:[1-9][0-9]*$'
           AND NEW.after_val @> '{"uncertain_resend": true}'::jsonb
           AND EXISTS (
             SELECT 1 FROM sms_uncertain_resolution r
             JOIN sms_uncertain_child uc ON uc.resolution_id=r.id
             JOIN sms_batch child ON child.id=uc.child_batch_id
             WHERE NEW.actor='system_resend:' || r.id::text
               AND NEW.object_id=trim(child.batch_no)
               AND uc.provenance_verified AND r.child_batch_id=child.id
               AND uc.generation=r.effect_generation
               AND NEW.after_val->>'effect_generation'=r.effect_generation::text
               AND r.action='resend_new_batch'
               AND r.state IN ('approved','effect_pending','applying','retryable_effect_error')
               AND r.proposer_account_id<>r.confirmer_account_id
           ))
          OR
          (NEW.actor='vendor-state-sync'
           AND NEW.action IN ('template_sync','sign_sync','sign_adopt'))
          OR (NEW.actor='system-reconcile' AND NEW.action='raw_replay')
          OR (NEW.actor IN ('system:usage-projection','system:usage-projection-auto')
              AND NEW.action='usage_projection_rebuild')
          OR (NEW.actor='dispatch-blacklist' AND NEW.action='dispatch_excluded')))
      OR (context_domain='bulk' AND session_user='sms_send' AND (
          (NEW.actor='import-parser' AND NEW.action='message_import')
          OR (NEW.actor IN ('system:usage-projection','system:usage-projection-auto')
              AND NEW.action='usage_projection_rebuild')
          OR (NEW.actor='dispatch-blacklist' AND NEW.action='dispatch_excluded')));

    IF NOT system_allowed THEN
      RAISE EXCEPTION 'system audit producer/action is not authorized for database role'
        USING ERRCODE='23514';
    END IF;
    NEW.correlation_id := context_correlation::uuid;
    RETURN NEW;
  END IF;

  RAISE EXCEPTION 'unsupported live audit subject kind'
    USING ERRCODE='23514';
END
$$;
