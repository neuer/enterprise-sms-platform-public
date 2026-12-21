-- 只在新建的一次性独立数据库中执行，连接字符串由检查入口提供。
\set ON_ERROR_STOP on
\set QUIET on
\set VERBOSITY verbose
SELECT 1 / (current_user='sms_owner' AND session_user=current_user
    AND current_database()=:'db' AND current_database() IN ('postgres','d132_contract'))::int;
INSERT INTO user_account(id,display_name,dept,role)
VALUES (1,'synthetic owner','mock','operator'), (2,'reviewer','mock','approver'),
       (3,'second reviewer','mock','approver'),(4,'synthetic administrator','mock','admin');
INSERT INTO app(id,name,dept,api_key_hash,api_key_prefix,created_by)
VALUES(1,'synthetic','mock',repeat('0',64),'mock0001','mock');
SELECT gen_random_uuid() AS principal, gen_random_uuid() AS policy, gen_random_uuid() AS credential
\gset
INSERT INTO notify_credential_policy(app_id,policy_id,version,allowed_channels,allowed_categories,
    allowed_lanes,allow_service_auto_sms,principal_auto_sms_daily_segments,auto_approval_free_limit,max_recipients_per_order,created_by)
VALUES (1,:'policy',1,'{wecom_app,sms}','{notice}','{realtime}',true,20,1,2,1);
INSERT INTO notify_policy_active(app_id,policy_id,active_version,updated_by)
VALUES (1,:'policy',1,1);
INSERT INTO notify_principal(host_issuer,app_id,principal_id,kind,name,owner_account_id,active_policy_id)
VALUES('fixture',1,:'principal','standard_service','mock',1,:'policy');
INSERT INTO notify_credential(credential_id,app_id,principal_id,kind,policy_id,key_prefix,key_hash,
    cred_hash_version,key_hash_algorithm,scopes,expires_at,created_by)
VALUES (:'credential',1,:'principal','standard_service',:'policy','mock00000001',repeat('1',64),
    1,'hmac-sha256-v2','{send,query}',now()+interval '1 day',1);
INSERT INTO notify_app_template_grant(app_id,template_kind,template_id,version,channel,category,
    content_digest,variable_schema,template_source_enc,source_version,created_by)
VALUES(1,'group_v2',1,1,'wecom_app','notice',repeat('d',64),'{}',decode(repeat('ab',48),'hex'),1,1);
INSERT INTO notify_app_callback_meta(app_id,v2_callback_enabled,url_sha256,secret_cipher_sha256,callback_key_version)
VALUES (1,true,repeat('b',64),repeat('c',64),1);

\connect - sms_accept
SELECT 1/(session_user='sms_accept' AND current_user=session_user)::int;
SELECT public.notify_lock_admission(1,:'principal',:'credential',1,1,:'policy',1,'send',false,
    jsonb_build_array(jsonb_build_object('kind','group_v2','id',1,'version',1,'channel','wecom_app','digest',repeat('d',64))),NULL);
DO $admit$
DECLARE r record; k text;
BEGIN
  SELECT principal_id, credential_id, policy_id INTO STRICT r FROM public.notify_credential WHERE app_id=1;
  FOREACH k IN ARRAY ARRAY['generation','version','policy','scope','budget','template','user'] LOOP
    BEGIN
      PERFORM public.notify_lock_admission(1,r.principal_id,r.credential_id,
        CASE WHEN k='generation' THEN 2 ELSE 1 END,CASE WHEN k='version' THEN 3 ELSE 1 END,r.policy_id,
        CASE WHEN k='policy' THEN 2 ELSE 1 END,CASE WHEN k='scope' THEN 'discover' ELSE 'send' END,
        k='budget',CASE WHEN k='template' THEN '[{"id":2,"version":1,"kind":"group_v2","channel":"wecom_app","digest":"different"}]'::jsonb
                      ELSE '[]'::jsonb END,CASE WHEN k='user' THEN 999 ELSE NULL END);
      RAISE EXCEPTION 'unbound admission %', k;
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
  END LOOP;
END $admit$;
INSERT INTO notify_order(order_id,order_no,app_id,principal_id,credential_id,owner_auth_generation,
    policy_id,policy_version,category,lane,strategy_mode,overall_status,plan_digest,request_fingerprint,
    intent_id,issuer,payload_bytes,recipient_cost,auth_expires_at,expires_at,reconcile_until,
    payload_expires_at,retention_until,created_at)
SELECT md5('order'||n)::uuid,'SYN'||n,1,:'principal',:'credential',1,:'policy',1,'notice',
    'realtime','single',CASE WHEN n IN (4,5,6) THEN 'pending_approval' ELSE 'queued' END,
    repeat('a',64),repeat('b',64),'SYN'||n,CASE WHEN n=6 THEN 'fixture' ELSE 'service_direct' END,10,1,
    now()+CASE WHEN n=6 THEN interval '2 minutes' ELSE interval '30 minutes' END,now()+interval '1 hour',now()+interval '3 days',
    now()-interval '1 day',now()+interval '180 days',now()-interval '8 days'
FROM generate_series(1,8) n;
INSERT INTO notify_leg(leg_id,order_id,leg_ordinal,channel,provider_bucket_id,recipient_ref,
    template_id,template_kind,template_version,template_digest,status,hard_expires_at,reconcile_until)
SELECT md5('leg'||n)::uuid,md5('order'||n)::uuid,1,'wecom_app','bucket'||n,'r1',
    1,'group_v2',1,repeat('d',64),CASE WHEN n=2 THEN 'accepted_by_provider'
    WHEN n IN (4,5,6) THEN 'blocked_approval' WHEN n=7 THEN 'unknown_pending' ELSE 'ready' END,
    now()+interval '1 hour',now()+interval '3 days' FROM generate_series(1,8) n;
INSERT INTO notify_leg_target_secret(leg_id,recipient_ref,enc_key_version,key_id,target_nonce,
    target_ciphertext,wrapped_target_dek)
SELECT leg_id,'r1',1,'fixture',decode(repeat('00',12),'hex'),decode(repeat('00',16),'hex'),
    decode(repeat('00',93),'hex') FROM notify_leg;
INSERT INTO notify_target_pacer(provider_bucket_id) SELECT provider_bucket_id FROM notify_leg;
INSERT INTO notify_outbox(id,kind,resource_id,generation,priority_weight,not_before,
    expires_at,status,next_check_at)
SELECT md5('work'||n)::uuid,'channel_attempt',md5('leg'||n)::uuid,1,1,now(),
    now()+interval '1 hour','published',now() FROM generate_series(1,8) n WHERE n IN (1,3,8);
SELECT public.lock_notify_authority(md5('leg1')::uuid);
SELECT 1/(public.notify_erase_payload(md5('order2')::uuid,1)=false)::int;
SELECT 1/(public.notify_result(md5('order2')::uuid)=1)::int;
SELECT 1/(payload_expires_at = terminal_at + interval '168 hours' AND terminal_at >= now()-interval '10 minutes')::int
 FROM notify_order WHERE order_no='SYN2';
SELECT 1/(public.notify_result(md5('order2')::uuid)=1)::int;
SELECT 1/(public.notify_erase_payload(md5('order2')::uuid,1)=false)::int;
SELECT 1/(count(*)=0)::int FROM notify_callback_task;
\echo retention_clock_and_global_off_ok

\connect - sms_channel
SELECT 1/(session_user='sms_channel' AND session_user=current_user)::int;
SELECT attempt_id,leg_id,lease_id,lease_epoch
 FROM claim_channel_task(md5('work1')::uuid,md5('leg1')::uuid,1,'mock')
\gset
SELECT 1/(renew_channel_lease(:'leg_id',:'lease_id',:lease_epoch) > now())::int;
SELECT 1/(decision='invoke')::int FROM begin_channel_invoke(:'leg_id',:'lease_id',:lease_epoch,:'attempt_id');
SELECT 1/(final_leg_status='accepted_by_provider')::int FROM finish_channel_attempt(
    :'leg_id',:'lease_id',:lease_epoch,:'attempt_id','accepted_by_provider','PROVIDER_OK',NULL,repeat('a',64)::char(64));
SELECT 1/(count(*)=0)::int FROM claim_channel_task(md5('work1')::uuid,md5('leg1')::uuid,1,'mock');
SELECT attempt_id,leg_id,lease_id,lease_epoch
 FROM claim_channel_task(md5('work3')::uuid,md5('leg3')::uuid,1,'mock')
\gset
SELECT 1/(decision='invoke')::int FROM begin_channel_invoke(:'leg_id',:'lease_id',:lease_epoch,:'attempt_id');
SELECT 1/(final_leg_status='rejected_policy')::int FROM finish_channel_attempt(
    :'leg_id',:'lease_id',:lease_epoch,:'attempt_id','rejected_policy','POST_CHECK_FAILED',NULL,repeat('b',64)::char(64));
\echo four_channel_functions_ok

\connect - sms_scheduler
SELECT 1/(public.notify_result(md5('order1')::uuid)=1)::int;
BEGIN;
SET LOCAL sms.notify_callback_v2='on';
SELECT 1/(public.notify_result(md5('order3')::uuid)=1)::int;
COMMIT;
SELECT 1/(public.notify_result(md5('order3')::uuid)=1)::int;
SELECT 1/(public.notify_converge_unknown(md5('order7')::uuid)=0)::int;
SELECT 1/(public.notify_erase_payload(md5('order3')::uuid,1)=false)::int;

\connect - sms_accept
SELECT 1/(count(*)=1)::int FROM notify_order WHERE order_no='SYN3' AND failure_code='POST_CHECK_FAILED' AND overall_status='failed';
SELECT task_id FROM notify_callback_task WHERE reason_code='POST_CHECK_FAILED' AND result_version=1
\gset
SELECT 1/(count(*)=1)::int FROM notify_callback_task;
\echo post_check_aggregate_ok

\connect - sms_scheduler
SELECT 1/(reap_channel_attempt(md5('work8')::uuid)='republish')::int;
SELECT 1/(notify_callback_step('reap',:'task_id')->>'decision'='skip')::int;
UPDATE notify_outbox SET status='published' WHERE resource_id=:'task_id' AND kind='notify_callback';
DO $$
BEGIN
  PERFORM public.notify_callback_step('claim',gen_random_uuid());
  RAISE EXCEPTION 'scheduler claimed callback';
EXCEPTION WHEN insufficient_privilege THEN NULL; END $$;

\connect - sms_callback
SELECT 1/(count(*)=1 AND bool_and(kind='notify_callback'))::int FROM notify_outbox;
SELECT reply->>'lease_id' AS cbid, reply->>'lease_epoch' AS cbepoch,
    1/((reply->>'decision'='claimed') IS TRUE)::int AS cb_checked
FROM (SELECT notify_callback_step('claim',:'task_id') AS reply) AS x
\gset
SELECT 1/(notify_callback_step('begin',:'task_id',gen_random_uuid(),:cbepoch)->>'decision'='stale')::int;
WITH body AS (
 SELECT notify_callback_step('begin',:'task_id',:'cbid',:cbepoch,1,1,repeat('b',64),repeat('c',64))->'body' b
)
SELECT 1/(count(*)=7 AND bool_and(k IN ('order_id','task_id','result_version','created_at',
    'overall_status','reason_code','event_kind')))::int FROM body,jsonb_object_keys(b) k;
SELECT 1/(notify_callback_step('begin',:'task_id',:'cbid',:cbepoch)->>'decision'='already_started')::int;
SELECT 1/(notify_callback_step('ack',:'task_id',:'cbid',:cbepoch)->>'decision'='delivered')::int;
SELECT 1/(notify_callback_step('ack',:'task_id',:'cbid',:cbepoch)->>'decision'='closed')::int;
DO $$
BEGIN
  PERFORM public.notify_callback_step('reap',gen_random_uuid());
  RAISE EXCEPTION 'callback reaped';
EXCEPTION WHEN insufficient_privilege THEN NULL; END $$;
\echo callback_lease_and_fence_ok

\connect - sms_accept
\connect - sms_owner
-- 在一次性库内生成内存签名夹具，通过现有审计触发器校验当前事务，不输出密钥。
INSERT INTO auth_identity(id,account_id,provider_id,login_name,normalized_login_name,external_subject)
SELECT 4,4,min(id),'mock-admin','mock-admin','synthetic' FROM auth_provider;
INSERT INTO audit_context_signing_key(key_kind,key_material) VALUES ('principal',gen_random_bytes(32))
RETURNING encode(key_material,'hex') AS fixture_signer
\gset
INSERT INTO auth_identity(id,account_id,provider_id,login_name,normalized_login_name,external_subject)
 SELECT n,n,(SELECT min(id) FROM auth_provider),'mock-user-'||n,'mock-user-'||n,'synthetic-'||n
   FROM generate_series(1,3) n;
\connect - sms_accept
SELECT 1/(notify_draft(md5('order'||n)::uuid,md5('draft'||n)::uuid,1,'create')='create')::int
 FROM generate_series(4,6) n;
DO $$
BEGIN
  PERFORM public.notify_draft(md5('order4')::uuid,md5('draft4')::uuid,1,'approved',1);
  RAISE EXCEPTION 'owner approved own order';
EXCEPTION WHEN check_violation OR insufficient_privilege THEN NULL; END $$;
BEGIN;
SET LOCAL sms.audit_subject_kind='human';
SET LOCAL sms.audit_actor_name='mock-user-2';
SET LOCAL sms.audit_account_id='2';
SET LOCAL sms.audit_identity_id='2';
SELECT set_config('sms.correlation_id',gen_random_uuid()::text,true) AS corr
\gset
SELECT set_config('sms.audit_context_signature',encode(public.hmac(convert_to(
    concat_ws(E'\n','v2',txid_current()::text,encode(convert_to(session_user,'UTF8'),'hex'),
    encode(convert_to(:'corr','UTF8'),'hex'),encode(convert_to('human','UTF8'),'hex'),
    encode(convert_to('mock-user-2','UTF8'),'hex'),'2','2',''),'UTF8'),
    decode(:'fixture_signer','hex'),'sha256'),'hex'),true) AS fixture_signature
\gset
INSERT INTO audit_log(actor,role,action,object_type,object_id,after_val)
VALUES('mock-user-2','approver','notify.decide','notify_order','SYN4',
       jsonb_build_object('op','approved','generation',1,'xid',translate(pg_current_xact_id()::text,'0123456789','ghijklmnop')));
SELECT 1/(notify_draft(md5('order4')::uuid,md5('draft4')::uuid,1,'approved',2)='approved')::int;
COMMIT;
BEGIN;
SET LOCAL sms.audit_subject_kind='human';
SET LOCAL sms.audit_actor_name='mock-user-3';
SET LOCAL sms.audit_account_id='3';
SET LOCAL sms.audit_identity_id='3';
SELECT set_config('sms.correlation_id',gen_random_uuid()::text,true) AS corr
\gset
SELECT set_config('sms.audit_context_signature',encode(public.hmac(convert_to(
    concat_ws(E'\n','v2',txid_current()::text,encode(convert_to(session_user,'UTF8'),'hex'),
    encode(convert_to(:'corr','UTF8'),'hex'),encode(convert_to('human','UTF8'),'hex'),
    encode(convert_to('mock-user-3','UTF8'),'hex'),'3','3',''),'UTF8'),
    decode(:'fixture_signer','hex'),'sha256'),'hex'),true) AS fixture_signature
\gset
INSERT INTO audit_log(actor,role,action,object_type,object_id,after_val)
VALUES('mock-user-3','approver','notify.decide','notify_order','SYN5',
       jsonb_build_object('op','rejected','generation',1,'xid',translate(pg_current_xact_id()::text,'0123456789','ghijklmnop')));
SELECT 1/(notify_draft(md5('order5')::uuid,md5('draft5')::uuid,1,'rejected',3)='rejected')::int;
COMMIT;
INSERT INTO notify_intent_guard(app_id,principal_id,intent_id,order_id,acceptance_state,
    next_lookup_at,deadline_at,expires_at)
VALUES (1,:'principal','SYN6',md5('order6')::uuid,'persisted',now(),now()+interval '10 min',now()+interval '1 day');
SELECT 1/((notify_lookup(1,:'principal','SYN6')=1) IS TRUE)::int;
SELECT 1/(notify_lookup(1,:'principal','SYN6') IS NULL)::int;
SELECT 1/(notify_extend(md5('order6')::uuid,'fixture','fixture-jti',extract(epoch FROM now())::bigint,
  extract(epoch FROM now())::bigint+850,repeat('a',64),repeat('b',64))>now()+interval '10 min')::int;
BEGIN;
SET LOCAL sms.audit_subject_kind='human';
SET LOCAL sms.audit_actor_name='mock-user-1';
SET LOCAL sms.audit_account_id='1';
SET LOCAL sms.audit_identity_id='1';
SELECT set_config('sms.correlation_id',gen_random_uuid()::text,true) AS corr
\gset
SELECT set_config('sms.audit_context_signature',encode(public.hmac(convert_to(
    concat_ws(E'\n','v2',txid_current()::text,encode(convert_to(session_user,'UTF8'),'hex'),
    encode(convert_to(:'corr','UTF8'),'hex'),encode(convert_to('human','UTF8'),'hex'),
    encode(convert_to('mock-user-1','UTF8'),'hex'),'1','1',''),'UTF8'),
    decode(:'fixture_signer','hex'),'sha256'),'hex'),true) AS fixture_signature
\gset
INSERT INTO audit_log(actor,role,action,object_type,object_id,after_val)
VALUES('mock-user-1','operator','notify.decide','notify_order','SYN6',
       jsonb_build_object('op','cancelled','generation',1,'xid',translate(pg_current_xact_id()::text,'0123456789','ghijklmnop')));
SELECT 1/(notify_draft(md5('order6')::uuid,md5('draft6')::uuid,1,'cancelled',1)='cancelled')::int;
COMMIT;
\echo quota_and_extension_ok

\connect - sms_owner
SELECT 1/(count(*)=3 AND bool_and(active_pending=0 AND active_bytes=0 AND active_recipient_cost=0))::int
 FROM notify_draft_quota;
SELECT jsonb_build_object('version',1,'daily_segments',20,'security_version',security_version)::text AS spec
 FROM user_account WHERE id=4
\gset
INSERT INTO sms_sign(id,name,vendor_state,created_by) VALUES(1,'synthetic','approved','fixture');
INSERT INTO sms_template(id,name_enc,content_enc,dept,vendor_template_id,vendor_state,created_by)
 VALUES (1,gen_random_bytes(48),gen_random_bytes(48),'mock','1','approved','fixture');
INSERT INTO notify_app_template_grant(app_id,template_kind,template_id,version,channel,category,
    content_digest,variable_schema,template_source_enc,source_version,created_by,sign_id)
VALUES(1,'sms_v1',1,1,'sms','notice',repeat('e',64),'{}',gen_random_bytes(48),1,4,1);

\connect - sms_accept
DO $$
BEGIN
  PERFORM public.notify_configure(1,4,'budget.advance','{}');
  RAISE EXCEPTION 'management without transaction audit';
EXCEPTION WHEN insufficient_privilege THEN NULL; END $$;
BEGIN;
SET LOCAL sms.audit_subject_kind='human';
SET LOCAL sms.audit_actor_name='mock-admin';
SET LOCAL sms.audit_account_id='4';
SET LOCAL sms.audit_identity_id='4';
SELECT set_config('sms.correlation_id',gen_random_uuid()::text,true) AS corr
\gset
SELECT set_config('sms.audit_context_signature',encode(public.hmac(convert_to(
    concat_ws(E'\n','v2',txid_current()::text,encode(convert_to(session_user,'UTF8'),'hex'),
    encode(convert_to(:'corr','UTF8'),'hex'),encode(convert_to('human','UTF8'),'hex'),
    encode(convert_to('mock-admin','UTF8'),'hex'),'4','4',''),'UTF8'),
    decode(:'fixture_signer','hex'),'sha256'),'hex'),true) AS fixture_signature
\gset
\unset fixture_signer
\unset fixture_signature
INSERT INTO audit_log(actor,role,action,object_type,object_id,after_val)
VALUES('mock-admin','admin','notify.configure','notify_app','1',
    jsonb_build_object('op','budget.advance','xid',translate(pg_current_xact_id()::text,'0123456789','ghijklmnop'),
      'digest',translate(encode(sha256(convert_to(:'spec'::jsonb::text,'UTF8')),'hex'),
                  '0123456789','ghijklmnop')));
SELECT notify_configure(1,4,'budget.advance',:'spec'::jsonb);
COMMIT;
\echo audited_configuration_ok

\connect - sms_owner
CREATE TABLE sms_message_contract PARTITION OF sms_message DEFAULT;
\connect - sms_accept
SELECT gen_random_uuid() lid,gen_random_uuid() lease,gen_random_uuid() hid,gen_random_uuid() rid,
    gen_random_uuid() oid, (now() AT TIME ZONE 'Asia/Shanghai')::date AS day
\gset
INSERT INTO notify_order(order_id,order_no,app_id,principal_id,credential_id,owner_auth_generation,
    policy_id,policy_version,category,lane,strategy_mode,overall_status,plan_digest,request_fingerprint,
    intent_id,issuer,payload_bytes,recipient_cost,auth_expires_at,expires_at,reconcile_until,
    payload_expires_at,retention_until,allow_sms,max_sms_segments,quota_cost_expected)
VALUES (:'oid','SYN9',1,:'principal',:'credential',1,:'policy',1,'notice','realtime','single','queued',
    repeat('d',64),repeat('a',64),'SYN9','service_direct',10,1,now()+interval '10 minutes',
    now()+interval '1 hour',now()+interval '3 days','infinity',now()+interval '180 days',true,1,1);
INSERT INTO notify_leg(leg_id,order_id,leg_ordinal,channel,provider_bucket_id,recipient_ref,
    template_id,template_kind,template_version,template_digest,status,hard_expires_at,reconcile_until,
    lease_epoch,lease_id,lease_until)
VALUES(:'lid',:'oid',1,'sms','sms','r1',1,'sms_v1',1,repeat('e',64),'bridging',now()+interval '1 hour',
    now()+interval '3 days',1,:'lease',now()+interval '5 minutes');
SELECT notify_prepare_sms(:'lid',1,:'lease',1,:'hid',repeat('f',64),1) AS biz
\gset
SELECT 1/(length(:'biz')=32)::int;
SELECT notify_usage_key(1,:'biz',:'day') AS rkey
\gset
DO $$
DECLARE h public.notify_auto_hold%ROWTYPE; l public.notify_leg%ROWTYPE;
BEGIN
  SELECT * INTO STRICT h FROM public.notify_auto_hold;
  SELECT * INTO STRICT l FROM public.notify_leg WHERE leg_id=h.leg_id;
  BEGIN
    PERFORM public.notify_finish_sms(l.leg_id,1,l.lease_id,1,h.hold_id,1,1,now());
    RAISE EXCEPTION 'guard leaked across transactions';
  EXCEPTION WHEN no_data_found THEN NULL; END;
  BEGIN
    PERFORM public.notify_check_reservation(h.hold_id,1,'unrelated',h.shanghai_date,l.lease_id,1);
    RAISE EXCEPTION 'wrong reservation key';
  EXCEPTION WHEN SQLSTATE 'P6001' THEN NULL; END;
END $$;
BEGIN;
SELECT notify_check_reservation(:'hid',1,:'rkey',:'day',:'lease',1);
INSERT INTO usage_reservation(id,request_key,app_id,dept,category,usage_date,state,quota_cost)
 VALUES (:'rid',:'rkey',1,'mock','notice',:'day','reserved',1);
COMMIT;
BEGIN;
SELECT 1/(notify_prepare_sms(:'lid',1,:'lease',1,:'hid',repeat('f',64),1)=:'biz')::int;
UPDATE usage_reservation SET state='committed',committed_at=now() WHERE id=:'rid' AND state='reserved';
INSERT INTO sms_batch(batch_no,channel,app_id,dept,display_content_enc,send_content_enc,
    sign_name,template_id,biz_id,total,quota_cost,usage_reservation_id)
 VALUES (repeat('A',32),'api',1,'mock',gen_random_bytes(48),gen_random_bytes(48),'【synthetic】',
    1,:'biz',1,1,:'rid') RETURNING id AS bid
\gset
INSERT INTO sms_message(batch_id,phone_enc,phone_hmac,phone_mask)
 VALUES (:'bid',gen_random_bytes(48),repeat('e',64),'***********') RETURNING id AS mid,created_at AS mt
\gset
INSERT INTO idempotency_record(app_id,scope_kind,scope_id,biz_id,request_hash,request_hash_key_version,
    fingerprint_format_version,batch_id,expires_at)
 VALUES (1,'notify_bridge','1',:'biz',repeat('f',64),1,2,:'bid',now()+interval '1 day');
SELECT notify_finish_sms(:'lid',1,:'lease',1,:'hid',:'bid',:'mid',:'mt');
COMMIT;
SELECT 1/(notify_match_sms(:'lid',1,1,:'biz',repeat('f',64),1,:'bid') IS TRUE)::int;
SELECT 1/(notify_match_sms(:'lid',1,1,:'biz',repeat('a',64),1,:'bid') IS FALSE)::int;
SELECT 1/(count(*)=1 AND bool_and(state='committed' AND guard_xid IS NULL))::int FROM notify_auto_hold;
SELECT 1/(count(*)=1 AND bool_and(sms_batch_id=:'bid' AND app_id=1))::int FROM v_bridged_sms_batches;
\connect - sms_send
SELECT 1/(count(*)=1 AND bool_and(hard_expires_at>clock_timestamp()))::int FROM v_bridged_sms_batches;
SELECT 1/(count(*)=1 AND bool_and(sms_batch_id=:'bid' AND app_id=1))::int FROM v_bridged_sms_batches;
\connect - sms_callback
SELECT 1/(count(*)=1 AND bool_and(sms_batch_id=:'bid' AND app_id=1))::int FROM v_bridged_sms_batches;
\connect - sms_export
SELECT 1/(count(*)=1 AND bool_and(sms_batch_id=:'bid' AND app_id=1))::int FROM v_bridged_sms_batches;
\echo reservation_prepare_finish_and_origin_ok

\connect - sms_auth
SELECT notify_rotate(:'credential',1,'mock00000002',repeat('2',64),2,60);
SELECT 1/(count(*)=1 AND bool_and(cred_hash_version=2 AND prev_cred_hash_version=1))::int
 FROM notify_credential WHERE credential_id=:'credential';
SELECT 1/(notify_revoke(:'credential') IS TRUE)::int;
SELECT 1/(notify_revoke(:'credential') IS FALSE)::int;
\connect - sms_send
SELECT 1/(count(*)=1 AND bool_and(hard_expires_at<=clock_timestamp()))::int FROM v_bridged_sms_batches;
\echo rotate_and_revoke_ok
