-- 独立矩阵。真实登录时验权限，不能仅凭超级用户 SET ROLE 代替。
\set ON_ERROR_STOP on
\connect - sms_owner
\set QUIET on
\set VERBOSITY verbose
SELECT 1/(session_user='sms_owner' AND session_user=current_user
    AND current_database()=:'db' AND current_database() IN ('postgres','d132_contract'))::int;
WITH expected(fn,owner,callers) AS (VALUES
 ('claim_channel_task','channel_definer','channel'),
 ('renew_channel_lease','channel_definer','channel'),
 ('begin_channel_invoke','channel_definer','channel'),
 ('finish_channel_attempt','channel_definer','channel'),
 ('reap_channel_attempt','channel_definer','scheduler'),
 ('lock_notify_authority','channel_auth_verifier','accept channel_definer notify_writer'),
 ('verify_channel_leg_live_auth','channel_auth_verifier','channel_definer notify_writer'),
 ('notify_check_reservation','notify_writer','accept'),
 ('notify_prepare_sms','notify_writer','accept'),
 ('notify_finish_sms','notify_writer','accept'),
 ('notify_match_sms','notify_writer','accept'),
 ('notify_rotate','notify_writer','auth'),
 ('notify_revoke','notify_writer','auth'),
 ('notify_extend','notify_writer','accept'),
 ('notify_draft','notify_writer','accept'),
 ('notify_lookup','notify_writer','accept'),
 ('notify_result','notify_writer','accept scheduler'),
 ('notify_converge_unknown','notify_writer','accept scheduler'),
 ('notify_erase_payload','notify_writer','accept scheduler'),
 ('notify_callback_step','notify_writer','callback scheduler'),
 ('notify_lock_admission','channel_auth_verifier','accept'),
 ('notify_configure','notify_writer','accept'),
 ('notify_callback_invalidate','notify_writer',''),
 ('notify_callback_config_guard','owner',''),
 ('notify_usage_key','owner','accept notify_writer'),
 ('notify_guard_intent','owner',''),
 ('notify_immutable','owner',''),
 ('notify_monotone','owner','')
), facts AS (
 SELECT p.proname fn,e.owner,e.callers,p.oid,p.proowner,p.proconfig,p.prosecdef,
   ARRAY(SELECT CASE WHEN x.grantee=0 THEN 'PUBLIC' ELSE substr(pg_get_userbyid(x.grantee),5) END AS grantee
     FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) x
     WHERE x.grantee<>p.proowner OR x.is_grantable ORDER BY 1) AS acl
 FROM expected e JOIN pg_proc p ON p.proname=e.fn AND p.pronamespace='public'::regnamespace
)
SELECT 1/((count(*)=28 AND count(*) FILTER(WHERE prosecdef)=23
    AND bool_and((pg_get_userbyid(proowner)='sms_'||owner AND
        prosecdef=(owner<>'owner') AND proconfig=ARRAY['search_path=pg_catalog']
        AND acl=string_to_array(callers,' ')) IS TRUE)) IS TRUE)::int FROM facts;
SELECT 1/(count(*)=33 AND bool_and(NOT has_any_column_privilege('sms_channel',oid,
 'SELECT,INSERT,UPDATE,REFERENCES') AND NOT has_table_privilege('sms_channel',oid,
 'DELETE,TRUNCATE,TRIGGER')))::int
 FROM pg_class WHERE relname LIKE 'notify!_%' ESCAPE '!' AND relnamespace='public'::regnamespace AND relkind='r';
SELECT 1/(count(*)=8 AND bool_and(has_table_privilege(r,'v_bridged_sms_batches','SELECT')
    = (r IN ('sms_accept','sms_callback','sms_send','sms_export'))
 AND NOT has_any_column_privilege(r,'notify_bridged_sms_batches','SELECT,INSERT,UPDATE,REFERENCES')
 AND NOT has_table_privilege(r,'notify_bridged_sms_batches','DELETE,TRUNCATE,TRIGGER')))::int
 FROM unnest(ARRAY['sms_accept','sms_auth','sms_callback','sms_channel','sms_send','sms_export','sms_metrics','sms_scheduler']) r;
\echo owner_function_acl_matrix_ok
\connect - sms_metrics
DO $$
DECLARE f record; denied int:=0;
BEGIN
  FOR f IN
    SELECT p.proname, (SELECT string_agg('NULL::'||format_type(a,NULL),',' ORDER BY ord)
       FROM unnest(p.proargtypes) WITH ORDINALITY AS x(a,ord)) AS args
    FROM pg_proc p WHERE p.pronamespace='public'::regnamespace
      AND (p.proname LIKE 'notify!_%' ESCAPE '!' OR p.proname IN
        ('lock_notify_authority','verify_channel_leg_live_auth','claim_channel_task','renew_channel_lease',
         'begin_channel_invoke','finish_channel_attempt','reap_channel_attempt'))
  LOOP
    BEGIN
      -- STRICT 函数若传全 NULL，优化器可在权限检查前折叠表达式。
      IF f.proname='notify_usage_key' THEN
        PERFORM public.notify_usage_key(1,'synthetic',current_date);
      ELSE
        EXECUTE format('SELECT public.%I(%s)',f.proname,f.args);
      END IF;
      RAISE EXCEPTION 'unexpected grant %', f.proname;
    EXCEPTION WHEN insufficient_privilege THEN denied:=denied+1; END;
  END LOOP;
  IF denied<>28 THEN RAISE EXCEPTION 'incomplete function denial matrix'; END IF;
END $$;
\echo all_28_execute_denied_ok
\connect - sms_owner
BEGIN;
SET LOCAL ROLE sms_channel;
DO $$
BEGIN
  PERFORM public.claim_channel_task(gen_random_uuid(),gen_random_uuid(),1,'fake');
  RAISE EXCEPTION 'SET ROLE must not replace session user';
EXCEPTION WHEN insufficient_privilege THEN NULL; END $$;
ROLLBACK;
DO $$
BEGIN
  BEGIN
    UPDATE notify_app_template_grant SET template_source_enc=gen_random_bytes(48);
    RAISE EXCEPTION 'template replacement';
  EXCEPTION WHEN check_violation THEN NULL; END;
  BEGIN
    UPDATE notify_principal SET owner_account_id=2;
    RAISE EXCEPTION 'owner generation missing';
  EXCEPTION WHEN check_violation THEN NULL; END;
  BEGIN
    UPDATE notify_intent_guard SET lookup_attempts_used=0;
    RAISE EXCEPTION 'lookup budget reset';
  EXCEPTION WHEN check_violation THEN NULL; END;
  BEGIN
    UPDATE notify_app_callback_meta SET url_sha256=repeat('2',64);
    RAISE EXCEPTION 'configuration version missing';
  EXCEPTION WHEN check_violation THEN NULL; END;
END $$;
\echo trigger_fences_ok
\connect - sms_owner
SELECT 1/(count(*)=8 AND bool_and(has_table_privilege(r,'notify_protected_usage','SELECT')
   = (r IN ('sms_accept','sms_send'))))::int
 FROM unnest(ARRAY['sms_accept','sms_auth','sms_callback','sms_channel','sms_send','sms_export','sms_metrics','sms_scheduler']) r;
SELECT 1/(count(*)=3 AND bool_and(NOT has_any_column_privilege(r,'public.user_account',
    'UPDATE,INSERT,REFERENCES') AND NOT has_table_privilege(r,'public.user_account',
    'DELETE,TRIGGER,TRUNCATE')))::int
 FROM unnest(ARRAY['sms_channel_definer','sms_notify_writer','sms_channel_auth_verifier']) r;
