#!/usr/bin/env bash
# 在已启动的测试 Compose 中验证数据库职责隔离；只使用合成空操作。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
compose() {
  SMS_PLATFORM_ROOT="$ROOT" \
  SMS_SECRETS_MODE=development \
  SMS_RUNTIME_ROOT="${SMS_RUNTIME_ROOT:-${TMPDIR:-/tmp}/sms-platform-${UID}/secrets}" \
  COMPOSE_PROFILES=dev \
    "$ROOT/deploy/sms-compose" "$@"
}

result="$(
  compose exec -T postgres psql -U sms_owner -d sms -v ON_ERROR_STOP=1 -Atc "
    WITH runtime(role_name) AS (
      VALUES
        ('sms_auth'),('sms_accept'),('sms_send'),('sms_callback'),
        ('sms_export'),('sms_scheduler'),('sms_metrics'),('sms_channel')
    )
    SELECT
      (SELECT count(*)=8 AND bool_and(
         rolcanlogin AND NOT rolsuper AND NOT rolcreatedb
         AND NOT rolcreaterole AND NOT rolreplication AND NOT rolinherit AND NOT rolbypassrls
       ) FROM runtime JOIN pg_roles ON rolname=role_name),
      (SELECT bool_and(
         NOT has_database_privilege(role_name,current_database(),'TEMP')
       ) FROM runtime),
      (SELECT bool_and(
         has_table_privilege(role_name,'audit_log','INSERT')
         AND NOT has_table_privilege(role_name,'audit_log','UPDATE')
         AND NOT has_table_privilege(role_name,'audit_log','DELETE')
         AND NOT has_table_privilege(role_name,'audit_log','TRUNCATE')
       ) FROM runtime WHERE role_name NOT IN ('sms_metrics','sms_channel')),
      (NOT has_table_privilege('sms_metrics','audit_log','INSERT')),
      (NOT has_table_privilege('sms_callback','user_account','UPDATE')),
      (NOT has_table_privilege('sms_callback','auth_provider','UPDATE')),
      (NOT has_table_privilege('sms_callback','app','UPDATE')),
      (NOT has_table_privilege('sms_callback','sys_config','UPDATE')),
      (has_table_privilege('sms_auth','password_change_token','SELECT')
       AND has_table_privilege('sms_auth','password_change_token','INSERT')
       AND has_table_privilege('sms_auth','password_change_token','UPDATE')
       AND NOT has_table_privilege('sms_auth','password_change_token','DELETE')
       AND NOT has_table_privilege('sms_auth','password_change_token','TRUNCATE')
      AND has_sequence_privilege(
         'sms_auth','password_change_token_id_seq','USAGE')),
      (has_table_privilege('sms_callback','callback_task','UPDATE')
       AND has_column_privilege(
         'sms_callback','callback_authority_lease','expires_at','UPDATE'
       )
       AND NOT has_column_privilege(
         'sms_callback','callback_authority_lease','app_id','UPDATE'
       )
       AND NOT has_column_privilege(
         'sms_callback','callback_authority_lease','task_id','UPDATE'
       )
       AND NOT has_column_privilege(
         'sms_callback','callback_authority_lease','lease_id','UPDATE'
       )
       AND NOT has_column_privilege(
         'sms_callback','callback_authority_lease','created_at','UPDATE'
       )),
      (has_table_privilege('sms_send','callback_task','INSERT')
       AND has_table_privilege('sms_send','callback_task','UPDATE')
       AND has_table_privilege('sms_send','callback_report_event','INSERT')
       AND has_sequence_privilege('sms_send','callback_task_id_seq','USAGE')),
      (has_column_privilege(
         'sms_send','sms_template','vendor_template_id','UPDATE')
       AND has_column_privilege(
         'sms_send','sms_template','vendor_state','UPDATE')
       AND has_column_privilege(
         'sms_send','sms_template','vendor_reject_reason','UPDATE')
       AND has_column_privilege(
         'sms_send','sms_template','updated_at','UPDATE')
       AND NOT has_column_privilege(
         'sms_send','sms_template','content','UPDATE')
       AND NOT has_column_privilege(
         'sms_send','sms_template','var_specs','UPDATE')
       AND has_column_privilege('sms_send','sms_sign','vendor_sign_id','UPDATE')
       AND has_column_privilege('sms_send','sms_sign','vendor_state','UPDATE')
       AND has_column_privilege(
         'sms_send','sms_sign','vendor_reject_reason','UPDATE')
       AND NOT has_column_privilege('sms_send','sms_sign','name','UPDATE')
       AND NOT has_table_privilege('sms_send','sms_template','INSERT')
       AND NOT has_table_privilege('sms_send','sms_template','DELETE')
       AND NOT has_table_privilege('sms_send','sms_template','TRUNCATE')
       AND NOT has_table_privilege('sms_send','sms_sign','INSERT')
       AND NOT has_table_privilege('sms_send','sms_sign','DELETE')
       AND NOT has_table_privilege('sms_send','sms_sign','TRUNCATE')),
      (has_table_privilege('sms_send','user_account','SELECT')
       AND (SELECT bool_and(
         NOT has_table_privilege(role_name,rel,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
         AND NOT has_any_column_privilege(role_name,rel,'SELECT,INSERT,UPDATE,REFERENCES')
       ) FROM runtime CROSS JOIN unnest(ARRAY[
         'import_task','import_phone','retired_send_config_archive'
       ]) AS retired(rel))
       AND (SELECT bool_and(
         NOT has_sequence_privilege(role_name,rel,'USAGE,SELECT,UPDATE')
       ) FROM runtime CROSS JOIN unnest(ARRAY[
         'import_task_id_seq','import_phone_id_seq'
       ]) AS retired(rel))
       AND has_table_privilege('sms_send','idempotency_record','DELETE')
       AND has_table_privilege('sms_send','callback_task','DELETE')
       AND has_table_privilege('sms_send','callback_report_event','DELETE')
       AND NOT has_column_privilege('sms_send','app','allow_market_api_bulk','SELECT')),
      (has_column_privilege('sms_metrics','sms_batch','category','SELECT')
       AND has_column_privilege('sms_metrics','sms_chunk','status','SELECT')
       AND has_column_privilege('sms_metrics','outbox_event','queue','SELECT')
       AND has_column_privilege('sms_metrics','outbox_event','state','SELECT')
       AND has_column_privilege(
         'sms_metrics','callback_task','lease_expires_at','SELECT'
       )
       AND NOT has_column_privilege(
         'sms_metrics','sms_batch','batch_no','SELECT'
       )
       AND NOT has_column_privilege(
         'sms_metrics','sms_chunk','custom_id','SELECT'
       )
       AND NOT has_column_privilege(
         'sms_metrics','outbox_event','dedup_key','SELECT'
       )),
      (NOT EXISTS (
        SELECT 1 FROM information_schema.role_table_grants
        WHERE grantee='sms_metrics' AND privilege_type <> 'SELECT'
      )),
      (has_table_privilege('sms_accept','alembic_version','SELECT')
       AND has_table_privilege('sms_accept','callback_task','INSERT')
       AND has_table_privilege('sms_accept','alert_log','INSERT')
       AND has_sequence_privilege('sms_accept','alert_log_id_seq','USAGE')),
      (has_table_privilege('sms_callback','job_run','SELECT')
       AND has_table_privilege('sms_callback','job_run','INSERT')
       AND has_table_privilege('sms_callback','job_run','UPDATE')
       AND NOT has_table_privilege('sms_callback','job_run','DELETE')
       AND NOT has_table_privilege('sms_callback','job_run','TRUNCATE')),
      (has_column_privilege('sms_accept','raw_vendor_log','custom_ids','UPDATE')
       AND has_column_privilege('sms_accept','raw_vendor_log','item_count','UPDATE')
       AND NOT has_column_privilege('sms_accept','raw_vendor_log','payload_enc','UPDATE')
       AND NOT has_column_privilege('sms_accept','raw_vendor_log','payload_sha256','UPDATE')
       AND NOT has_column_privilege('sms_accept','raw_vendor_log','source','UPDATE')
       AND NOT has_column_privilege(
         'sms_accept','raw_vendor_log','system_replay_audit_state','UPDATE')
       AND has_column_privilege('sms_accept','sms_chunk','late_evidence_at','UPDATE')
       AND NOT has_column_privilege('sms_accept','sms_chunk','status','UPDATE')
       AND NOT has_column_privilege('sms_accept','sms_chunk','id','UPDATE')
       AND NOT has_table_privilege('sms_accept','sms_chunk','UPDATE')
       AND has_column_privilege('sms_accept','report_event','event_key','INSERT')
       AND NOT has_table_privilege('sms_accept','report_event','UPDATE')
       AND NOT has_table_privilege('sms_accept','report_event','DELETE')
       AND NOT has_table_privilege('sms_accept','reply_event','UPDATE')
       AND NOT has_table_privilege('sms_accept','reply_event','DELETE')
       AND has_column_privilege(
         'sms_accept','report_event_projection','projection_changed','UPDATE')
       AND NOT has_column_privilege(
         'sms_accept','report_event_projection','batch_id','UPDATE')
       AND has_column_privilege('sms_accept','callback_task','message_ids','UPDATE')
       AND has_column_privilege('sms_accept','callback_task','message_times','UPDATE')
       AND has_column_privilege('sms_accept','callback_task','event_keys','UPDATE')
       AND NOT has_column_privilege('sms_accept','callback_task','url','UPDATE')
       AND NOT has_column_privilege(
         'sms_accept','callback_task','callback_secret_enc','UPDATE')
       AND NOT has_column_privilege('sms_accept','callback_task','status','UPDATE')
       AND has_sequence_privilege('sms_accept','sms_reply_id_seq','USAGE')
       AND has_sequence_privilege('sms_accept','sms_reply_id_seq','SELECT')
       AND has_sequence_privilege('sms_accept','unmatched_report_id_seq','USAGE')
       AND has_sequence_privilege('sms_accept','unmatched_report_id_seq','SELECT')
       AND has_column_privilege('sms_accept','sms_vendor_attempt','vendor_id','SELECT')
       AND NOT has_table_privilege('sms_accept','sms_vendor_attempt','INSERT')
       AND NOT has_table_privilege('sms_accept','sms_vendor_attempt','UPDATE')
       AND NOT has_table_privilege('sms_accept','audit_log','UPDATE')
       AND NOT has_table_privilege('sms_accept','audit_log','DELETE')
       AND NOT has_table_privilege('sms_accept','audit_log','TRUNCATE')
       AND NOT has_table_privilege('sms_metrics','audit_log','INSERT')
       AND NOT has_column_privilege('sms_metrics','sms_chunk','late_evidence_at','UPDATE')),
      (SELECT NOT rolcanlogin FROM pg_roles WHERE rolname='sms_app'),
      (NOT EXISTS (
        SELECT 1 FROM information_schema.role_table_grants
        WHERE grantee='sms_app'
      )),
      (SELECT bool_and(
         NOT has_table_privilege(role_name,'audit_context_signing_key','SELECT')
         AND NOT has_table_privilege(role_name,'audit_context_signing_key','INSERT')
         AND NOT has_table_privilege(role_name,'audit_context_signing_key','UPDATE')
         AND NOT has_table_privilege(role_name,'audit_context_signing_key','DELETE')
       ) FROM runtime),
      (NOT has_table_privilege('sms_send','sms_uncertain_resolution','DELETE')
       AND NOT has_table_privilege('sms_send','sms_uncertain_child','DELETE')
       AND NOT has_table_privilege('sms_send','usage_chunk_allocation','DELETE')
       AND NOT has_table_privilege('sms_send','usage_chunk_release','DELETE')
       AND NOT has_table_privilege('sms_send','send_inflight_balance','DELETE')
       AND NOT has_table_privilege('sms_send','send_inflight_reservation','DELETE')
       AND NOT has_table_privilege('sms_send','send_inflight_reconcile_fact','DELETE')
       AND NOT has_table_privilege('sms_send','send_admission_state','DELETE')
       AND NOT has_table_privilege('sms_send','send_runtime_heartbeat','DELETE')
       AND has_function_privilege('sms_send','compact_lifecycle_ledgers(text,timestamptz,integer)','EXECUTE')
       AND NOT has_function_privilege('sms_accept','compact_lifecycle_ledgers(text,timestamptz,integer)','EXECUTE'));
  "
)"
  [ "$result" = "t|t|t|t|t|t|t|t|t|t|t|t|t|t|t|t|t|t|t|t|t|t" ] || {
  echo "数据库运行角色矩阵异常: $result" >&2
  exit 1
}

if compose exec -T postgres psql -U sms_owner -d sms -v ON_ERROR_STOP=1 \
  -c "SET ROLE sms_callback; UPDATE user_account SET display_name=display_name" \
  >/dev/null 2>&1; then
  echo "sms_callback 不得修改账号" >&2
  exit 1
fi
if compose exec -T postgres psql -U sms_owner -d sms -v ON_ERROR_STOP=1 \
  -c "SET ROLE sms_metrics; INSERT INTO job_run(job_name,status) VALUES('forbidden','running')" \
  >/dev/null 2>&1; then
  echo "sms_metrics 不得写入业务表" >&2
  exit 1
fi
compose exec -T postgres psql -U sms_owner -d sms -v ON_ERROR_STOP=1 \
  -c "SET ROLE sms_metrics; SELECT
    (SELECT count(status) FROM sms_chunk)
    +(SELECT count(lease_id) FROM callback_task)
    +(SELECT count(lease_id) FROM export_task)
    +(SELECT count(event_type) FROM worker_lease_event)
    +(SELECT count(job_name) FROM job_run)
    +(SELECT count(kind) FROM usage_projection_drift)
    +(SELECT count(category) FROM sms_batch)" \
  >/dev/null
if compose exec -T postgres psql -U sms_owner -d sms -v ON_ERROR_STOP=1 \
  -c "SET ROLE sms_metrics; SELECT batch_no FROM sms_batch LIMIT 1" \
  >/dev/null 2>&1; then
  echo "sms_metrics 不得读取批次号等非聚合列" >&2
  exit 1
fi
if compose exec -T postgres psql -U sms_owner -d sms -v ON_ERROR_STOP=1 \
  -c "SET ROLE sms_send; UPDATE sms_template SET content=content" \
  >/dev/null 2>&1; then
  echo "sms_send 不得修改模板正文" >&2
  exit 1
fi
if compose exec -T postgres psql -U sms_owner -d sms -v ON_ERROR_STOP=1 \
  -c "SET ROLE sms_send; UPDATE sms_sign SET name=name" \
  >/dev/null 2>&1; then
  echo "sms_send 不得修改签名名称" >&2
  exit 1
fi

compose exec -T postgres psql -U sms_owner -d sms -v ON_ERROR_STOP=1 >/dev/null <<'SQL'
BEGIN;
CREATE TABLE role_matrix_future_probe(id bigint PRIMARY KEY);
DO $verify$
BEGIN
  IF NOT (
    SELECT count(*)=4 AND bool_and(
      (rolcanlogin = (rolname = 'sms_channel')) AND NOT rolsuper
      AND NOT rolcreatedb AND NOT rolcreaterole AND NOT rolbypassrls
      AND NOT rolreplication AND NOT rolinherit
      AND NOT has_schema_privilege(r.oid,'public','CREATE')
      AND NOT has_database_privilege(r.oid,current_database(),'CREATE,TEMP')
      AND NOT has_table_privilege(r.oid,'audit_log','UPDATE,DELETE,TRUNCATE')
      AND NOT EXISTS (SELECT FROM pg_auth_members m WHERE r.oid IN (m.member,m.roleid))
    ) FROM pg_roles r WHERE rolname IN ('sms_channel','sms_channel_definer','sms_channel_auth_verifier','sms_notify_writer')
  ) OR has_table_privilege('sms_channel','audit_log','INSERT')
    OR has_any_column_privilege('sms_channel','sms_message','SELECT,INSERT,UPDATE') THEN
    RAISE EXCEPTION 'untrusted notification roles';
  END IF;
  IF EXISTS (
    SELECT 1 FROM information_schema.role_table_grants
    WHERE table_schema='public'
      AND table_name='role_matrix_future_probe'
      AND grantee IN (
        'sms_auth','sms_accept','sms_send','sms_callback',
        'sms_export','sms_scheduler','sms_metrics','sms_app',
        'sms_channel','sms_channel_definer','sms_channel_auth_verifier','sms_notify_writer'
      )
  ) THEN
    RAISE EXCEPTION 'future table inherited runtime privileges';
  END IF;
END
$verify$;
ROLLBACK;
SQL

echo "数据库角色矩阵验证通过：八职责隔离与三个受限属主、审计不可篡改、未来表默认拒绝"
