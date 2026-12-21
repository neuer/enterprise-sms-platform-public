-- D3 受控配置。受理身份没有对策略、预算、模板、凭据或负责人的直接写权限。
GRANT SELECT(id, dept, status, role, security_version) ON public.user_account TO sms_notify_writer;
GRANT SELECT(id, dept, status) ON public.app TO sms_notify_writer;
GRANT SELECT(correlation_id, actor_account_id, actor_subject_kind, action, object_type, object_id, after_val)
  ON public.audit_log TO sms_notify_writer;
GRANT INSERT ON public.notify_principal, public.notify_credential_policy, public.notify_policy_active,
  public.notify_credential, public.notify_app_template_grant, public.notify_app_budget_policy,
  public.notify_app_budget_active, public.notify_app_callback_meta TO sms_notify_writer;
GRANT UPDATE(owner_account_id,owner_auth_generation,is_active,next_owner,proposed_by,proposal_until)
  ON public.notify_principal TO sms_notify_writer;
GRANT UPDATE(active_version,updated_by,updated_at)
  ON public.notify_policy_active,public.notify_app_budget_active TO sms_notify_writer;
GRANT UPDATE(is_active) ON public.notify_app_template_grant TO sms_notify_writer;
GRANT UPDATE(v2_callback_enabled,config_version,url_sha256,secret_cipher_sha256,callback_key_version)
  ON public.notify_app_callback_meta TO sms_notify_writer;

CREATE FUNCTION public.notify_configure(aid bigint, p_actor bigint, op text, spec jsonb)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
  dept_name text; actor_role text; actor_dept text; now_ts timestamptz := clock_timestamp();
  p public.notify_principal%ROWTYPE; pid uuid; policy uuid; ver bigint; owner_id bigint;
BEGIN
  -- 控制器先写由既有签名触发器验证的实名审计。用当前事务号及请求摘要阻断跨操作借用。
  IF session_user <> 'sms_accept' OR aid IS NULL OR p_actor IS NULL OR op IS NULL
     OR jsonb_typeof(spec) IS DISTINCT FROM 'object' OR octet_length(spec::text)>196608
     OR NOT EXISTS (
        SELECT FROM public.audit_log h
         WHERE h.actor_subject_kind='human' AND h.actor_account_id=p_actor
           AND h.correlation_id=nullif(current_setting('sms.correlation_id', true),'')::uuid
           AND h.action='notify.configure' AND h.object_type='notify_app' AND h.object_id=aid::text
           AND h.after_val=jsonb_build_object('op',op,'xid',translate(pg_current_xact_id()::text,'0123456789','ghijklmnop'),
             'digest', translate(encode(sha256(convert_to(spec::text,'UTF8')),'hex'),
                  '0123456789','ghijklmnop'))
     ) THEN RAISE insufficient_privilege; END IF;
  -- 锁住办理人和所有相关人员的在职状态，按稳定账号 ID 升序。配置写入不依赖浏览器快照。
  PERFORM 1 FROM public.notify_account_lock u WHERE u.id IN
    (p_actor, (spec->>'owner_id')::bigint,
     (SELECT pp.proposed_by FROM public.notify_principal pp
       WHERE pp.app_id=aid AND pp.principal_id=(spec->>'principal_id')::uuid))
    ORDER BY u.id;
  SELECT a.dept,u.role,u.dept INTO dept_name,actor_role,actor_dept
    FROM public.app a JOIN public.user_account u ON u.id=p_actor
   WHERE a.id=aid AND a.status=1 AND a.dept<>'' AND u.status=1
     AND u.security_version=(spec->>'security_version')::bigint;
  IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
  IF op IN ('handover.request','handover.confirm') THEN
    IF actor_role <> 'approver' OR actor_dept IS DISTINCT FROM dept_name THEN
      RAISE insufficient_privilege;
    END IF;
  ELSIF actor_role <> 'admin' THEN RAISE insufficient_privilege;
  END IF;
  pid := (spec->>'principal_id')::uuid;
  ver := (spec->>'version')::bigint;
  owner_id := (spec->>'owner_id')::bigint;
  IF op IN ('policy.advance','credential.create','principal.disable','handover.request','handover.confirm') THEN
    SELECT * INTO STRICT p FROM public.notify_principal
     WHERE app_id=aid AND principal_id=pid AND is_active FOR UPDATE;
    IF p.owner_auth_generation IS DISTINCT FROM (spec->>'owner_generation')::bigint THEN
      RAISE serialization_failure;
    END IF;
  END IF;

  now_ts := clock_timestamp();
  IF op IN ('principal.create','policy.advance') THEN
    policy := (spec->>'policy_id')::uuid;
    IF op='principal.create' THEN
      IF ver IS DISTINCT FROM 1 OR NOT EXISTS (
        SELECT FROM public.user_account u WHERE u.id=owner_id AND u.status=1 AND u.dept=dept_name
      ) THEN RAISE insufficient_privilege; END IF;
    ELSE
      PERFORM 1 FROM public.notify_policy_active WHERE app_id=aid AND policy_id=policy
        AND active_version=ver-1 FOR UPDATE;
      IF NOT FOUND OR policy IS DISTINCT FROM p.active_policy_id THEN RAISE serialization_failure; END IF;
    END IF;
    INSERT INTO public.notify_credential_policy(
      app_id,policy_id,version,allowed_channels,allowed_categories,allowed_lanes,allowed_email_domains,
      allowed_link_domains,allow_service_auto_sms,auto_approval_free_limit,max_recipients_per_order,
      principal_auto_sms_daily_segments,allow_inline_map,created_by)
    VALUES (aid,policy,ver,ARRAY(SELECT jsonb_array_elements_text(spec->'channels')),
      ARRAY(SELECT jsonb_array_elements_text(spec->'categories')),
      ARRAY(SELECT jsonb_array_elements_text(spec->'lanes')),
      ARRAY(SELECT jsonb_array_elements_text(spec->'email_domains')),
      ARRAY(SELECT jsonb_array_elements_text(spec->'link_domains')),
      (spec->>'auto_sms')::boolean,(spec->>'free_limit')::int,(spec->>'max_recipients')::int,
      (spec->>'daily_segments')::int,spec->'inline',p_actor);
    IF op='principal.create' THEN
      INSERT INTO public.notify_policy_active(app_id,policy_id,active_version,updated_by)
      VALUES (aid,policy,ver,p_actor);
      INSERT INTO public.notify_principal(app_id,principal_id,kind,name,owner_account_id,
        active_policy_id,host_issuer,require_initiator)
      VALUES (aid,pid,spec->>'kind',spec->>'name',owner_id,policy,
        spec->>'host_issuer',(spec->>'require_initiator')::boolean);
    ELSE
      UPDATE public.notify_policy_active SET active_version=ver,updated_by=p_actor,updated_at=now_ts
        WHERE app_id=aid AND policy_id=policy AND active_version=ver-1;
      IF NOT FOUND THEN RAISE serialization_failure; END IF;
    END IF;
  ELSIF op='credential.create' THEN
    IF (spec->>'expires_at')::timestamptz<=now_ts OR length(spec->>'prefix')<>12 THEN
      RAISE invalid_parameter_value;
    END IF;
    INSERT INTO public.notify_credential(credential_id,app_id,principal_id,kind,policy_id,key_prefix,
      key_hash,cred_hash_version,key_hash_algorithm,scopes,credential_daily_sms_cap,expires_at,created_by)
    VALUES ((spec->>'credential_id')::uuid,aid,pid,p.kind,p.active_policy_id,spec->>'prefix',
      spec->>'digest',1,'hmac-sha256-v2',ARRAY(SELECT jsonb_array_elements_text(spec->'scopes')),
      (spec->>'daily_cap')::int,(spec->>'expires_at')::timestamptz,p_actor);
  ELSIF op='principal.disable' THEN
    UPDATE public.notify_principal SET is_active=false,next_owner=NULL,proposed_by=NULL,
      proposal_until=NULL,updated_at=now_ts WHERE app_id=aid AND principal_id=pid;
  ELSIF op='budget.advance' THEN
    IF ver<>1 THEN
      PERFORM 1 FROM public.notify_app_budget_active WHERE app_id=aid AND active_version=ver-1 FOR UPDATE;
      IF NOT FOUND THEN RAISE serialization_failure; END IF;
    END IF;
    INSERT INTO public.notify_app_budget_policy(app_id,version,daily_auto_sms_limit,created_by)
    VALUES (aid,ver,(spec->>'daily_segments')::int,p_actor);
    IF ver=1 THEN
      INSERT INTO public.notify_app_budget_active(app_id,active_version,updated_by)
      VALUES (aid,ver,p_actor);
    ELSE
      UPDATE public.notify_app_budget_active SET active_version=ver,updated_at=now_ts,updated_by=p_actor
       WHERE app_id=aid AND active_version=ver-1;
      IF NOT FOUND THEN RAISE serialization_failure; END IF;
    END IF;
  ELSIF op='template.create' THEN
    INSERT INTO public.notify_app_template_grant(app_id,template_kind,template_id,version,channel,category,
      content_digest,sign_id,variable_schema,template_source_enc,source_version,created_by)
    VALUES (aid,spec->>'kind',(spec->>'template_id')::bigint,ver,spec->>'channel',spec->>'category',
      spec->>'digest',(spec->>'sign_id')::bigint,spec->'schema',decode(spec->>'sealed','hex'),
      (spec->>'source_version')::smallint,p_actor);
  ELSIF op='template.disable' THEN
    UPDATE public.notify_app_template_grant SET is_active=false
      WHERE (app_id,template_kind,template_id,version,channel)=
       (aid,spec->>'kind',(spec->>'template_id')::bigint,ver,spec->>'channel') AND is_active;
    IF NOT FOUND THEN RAISE no_data_found; END IF;
  ELSIF op='callback.rotate' THEN
    INSERT INTO public.notify_app_callback_meta(app_id,v2_callback_enabled,config_version,
      url_sha256,secret_cipher_sha256,callback_key_version)
    SELECT aid,(spec->>'enabled')::boolean,ver,spec->>'url_digest',spec->>'cipher_digest',(spec->>'key_version')::int
     WHERE ver=1 OR EXISTS (SELECT FROM public.notify_app_callback_meta WHERE app_id=aid AND config_version=ver-1)
    ON CONFLICT (app_id) DO UPDATE SET v2_callback_enabled=excluded.v2_callback_enabled,
      config_version=excluded.config_version,url_sha256=excluded.url_sha256,updated_at=now_ts,
      secret_cipher_sha256=excluded.secret_cipher_sha256,callback_key_version=excluded.callback_key_version
     WHERE notify_app_callback_meta.config_version=excluded.config_version-1;
    IF NOT FOUND THEN RAISE serialization_failure; END IF;
  ELSIF op IN ('handover.request','handover.confirm') THEN
    IF p_actor IN (owner_id,p.owner_account_id) OR owner_id=p.owner_account_id
      OR NOT EXISTS (SELECT FROM public.user_account u WHERE u.id=owner_id AND u.status=1 AND u.dept=dept_name)
    THEN RAISE insufficient_privilege; END IF;
    IF op='handover.request' THEN
      UPDATE public.notify_principal SET next_owner=owner_id,proposed_by=p_actor,
        proposal_until=now_ts+interval '15 minutes',updated_at=now_ts
       WHERE app_id=aid AND principal_id=pid AND (proposal_until IS NULL OR proposal_until<=now_ts);
      IF NOT FOUND THEN RAISE serialization_failure; END IF;
    ELSE
      IF p.next_owner IS DISTINCT FROM owner_id OR p.proposed_by=p_actor OR p.proposal_until<=clock_timestamp()
         OR NOT EXISTS (SELECT FROM public.user_account u WHERE u.id=p.proposed_by
                          AND u.role='approver' AND u.status=1 AND u.dept=dept_name)
      THEN RAISE insufficient_privilege; END IF;
      UPDATE public.notify_principal SET next_owner=NULL,proposed_by=NULL,proposal_until=NULL,
        owner_account_id=owner_id,owner_auth_generation=owner_auth_generation+1,updated_at=now_ts
       WHERE app_id=aid AND principal_id=pid;
    END IF;
  ELSE RAISE invalid_parameter_value;
  END IF;
END $$;
ALTER FUNCTION public.notify_configure(bigint,bigint,text,jsonb) OWNER TO sms_notify_writer;
REVOKE ALL ON FUNCTION public.notify_configure(bigint,bigint,text,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.notify_configure(bigint,bigint,text,jsonb) TO sms_accept;

-- 受理时尚无腿标识。仅受理身份可在第一次写入前按统一顺序锁住当前授权。
GRANT SELECT(cred_hash_version,prev_cred_hash_version,prev_key_expires_at)
 ON public.notify_credential TO sms_channel_auth_verifier;
CREATE FUNCTION public.notify_lock_admission(
  aid bigint, pid uuid, cid uuid, generation bigint, cred_ver int, policy uuid, ver bigint,
  required_scope text, paid boolean, templates jsonb, initiator bigint
) RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE k record; owner_id bigint; count_locked int; authenticated boolean; t timestamptz;
BEGIN
  IF session_user<>'sms_accept' OR jsonb_typeof(templates) IS DISTINCT FROM 'array'
     OR jsonb_array_length(templates)>100 OR paid IS NULL OR required_scope IS NULL
     OR required_scope NOT IN ('send','query','preview','discover','templates','capabilities:health')
  THEN RAISE insufficient_privilege; END IF;
  SELECT p.owner_account_id INTO STRICT owner_id FROM public.notify_principal p
    WHERE p.app_id=aid AND p.principal_id=pid;
  PERFORM 1 FROM public.notify_account_lock u JOIN public.app a ON a.id=aid
    WHERE u.id IN (owner_id,initiator) AND u.status=1 AND u.dept=a.dept AND u.dept<>''
      AND a.status=1 ORDER BY u.id;
  GET DIAGNOSTICS count_locked=ROW_COUNT;
  IF count_locked<>1+(initiator IS NOT NULL AND initiator<>owner_id)::int THEN
    RAISE insufficient_privilege;
  END IF;
  IF paid THEN
    PERFORM 1 FROM public.notify_app_budget_active WHERE app_id=aid FOR UPDATE;
    IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
  END IF;
  PERFORM 1 FROM public.notify_principal WHERE app_id=aid AND principal_id=pid AND is_active
     AND owner_account_id=owner_id AND owner_auth_generation=generation AND active_policy_id=policy FOR SHARE;
  IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
  PERFORM 1 FROM public.notify_policy_active WHERE app_id=aid AND policy_id=policy AND active_version=ver FOR SHARE;
  IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
  PERFORM 1 FROM public.notify_credential WHERE app_id=aid AND principal_id=pid
    AND credential_id=cid AND policy_id=policy FOR SHARE;
  IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
  FOR k IN SELECT * FROM jsonb_to_recordset(templates)
       AS x(kind text,id bigint,version int,channel text,digest text)
       ORDER BY x.kind COLLATE "C",x.id,x.version,x.channel COLLATE "C"
  LOOP
    PERFORM 1 FROM public.notify_app_template_grant g WHERE g.app_id=aid
      AND (g.template_kind,g.template_id,g.version,g.channel,g.content_digest)
          =(k.kind,k.id,k.version,k.channel,k.digest) AND g.is_active FOR SHARE;
    IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
  END LOOP;
  t:=clock_timestamp();
  SELECT EXISTS(SELECT FROM public.notify_credential c WHERE c.credential_id=cid
    AND c.revoked_at IS NULL AND c.expires_at>t AND required_scope=ANY(c.scopes)
    AND (c.cred_hash_version=cred_ver OR (c.prev_cred_hash_version=cred_ver
                                            AND c.prev_key_expires_at>t))) INTO authenticated;
  IF authenticated IS NOT TRUE THEN RAISE insufficient_privilege; END IF;
END $$;
ALTER FUNCTION public.notify_lock_admission(bigint,uuid,uuid,bigint,int,uuid,bigint,text,boolean,jsonb,bigint)
 OWNER TO sms_channel_auth_verifier;
REVOKE ALL ON FUNCTION public.notify_lock_admission(bigint,uuid,uuid,bigint,int,uuid,bigint,text,boolean,jsonb,bigint)
 FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.notify_lock_admission(bigint,uuid,uuid,bigint,int,uuid,bigint,text,boolean,jsonb,bigint)
 TO sms_accept;
