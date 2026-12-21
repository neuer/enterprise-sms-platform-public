#!/bin/sh
# 在迁移前为八个运行身份设置独立 LOGIN 密码；密码只经 secret 文件进入 psql 内存。
set -eu

owner_secret="/run/secrets/db_owner_password"
pgpass_file="/tmp/db-role-provision.pgpass"
umask 077
trap 'rm -f "$pgpass_file"' EXIT
owner_password="$(tr -d '\r\n' < "$owner_secret")"
printf '%s:%s:%s:%s:%s\n' \
  "${DB_HOST:-postgres}" \
  "${DB_PORT:-5432}" \
  "${DB_NAME:-sms}" \
  sms_owner \
  "$owner_password" >"$pgpass_file"
unset owner_password
export PGPASSFILE="$pgpass_file"

psql -X -v ON_ERROR_STOP=1 \
  --host "${DB_HOST:-postgres}" \
  --port "${DB_PORT:-5432}" \
  --username sms_owner \
  --dbname "${DB_NAME:-sms}" <<'SQL'
\set QUIET on
BEGIN;
\set channel_password `tr -d '\r\n' < /run/secrets/db_channel_password`
\set auth_password `tr -d '\r\n' < /run/secrets/db_auth_password`
\set accept_password `tr -d '\r\n' < /run/secrets/db_accept_password`
\set send_password `tr -d '\r\n' < /run/secrets/db_send_password`
\set callback_password `tr -d '\r\n' < /run/secrets/db_callback_password`
\set export_password `tr -d '\r\n' < /run/secrets/db_export_password`
\set scheduler_password `tr -d '\r\n' < /run/secrets/db_scheduler_password`
\set metrics_password `tr -d '\r\n' < /run/secrets/db_metrics_password`

DO $roles$
DECLARE
  role_name text;
BEGIN
  FOREACH role_name IN ARRAY ARRAY[
    'sms_auth','sms_accept','sms_send','sms_callback',
    'sms_export','sms_scheduler','sms_metrics',
    'sms_channel','sms_channel_definer','sms_channel_auth_verifier','sms_notify_writer'
  ]
  LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname=role_name) THEN
      EXECUTE format(
        'CREATE ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOINHERIT NOBYPASSRLS',
        role_name
      );
    END IF;
  END LOOP;
  IF EXISTS (
    SELECT 1 FROM pg_roles r
    WHERE r.rolname IN ('sms_channel','sms_channel_definer','sms_channel_auth_verifier','sms_notify_writer')
      AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls
        OR rolinherit OR (rolname <> 'sms_channel' AND rolcanlogin)
        OR EXISTS (SELECT FROM pg_auth_members m WHERE r.oid IN (m.member,m.roleid))
        OR has_database_privilege(r.oid, current_database(), 'CREATE')
        OR has_schema_privilege(r.oid, 'public', 'CREATE'))
  ) THEN
    RAISE EXCEPTION 'unsafe notification role';
  END IF;
END
$roles$;

SELECT format(
  'ALTER ROLE sms_channel LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOINHERIT NOBYPASSRLS PASSWORD %L',
  :'channel_password'
) \gexec
SELECT format(
  'ALTER ROLE sms_auth LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOINHERIT PASSWORD %L',
  :'auth_password'
) \gexec
SELECT format(
  'ALTER ROLE sms_accept LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOINHERIT PASSWORD %L',
  :'accept_password'
) \gexec
SELECT format(
  'ALTER ROLE sms_send LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOINHERIT PASSWORD %L',
  :'send_password'
) \gexec
SELECT format(
  'ALTER ROLE sms_callback LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOINHERIT PASSWORD %L',
  :'callback_password'
) \gexec
SELECT format(
  'ALTER ROLE sms_export LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOINHERIT PASSWORD %L',
  :'export_password'
) \gexec
SELECT format(
  'ALTER ROLE sms_scheduler LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOINHERIT PASSWORD %L',
  :'scheduler_password'
) \gexec
SELECT format(
  'ALTER ROLE sms_metrics LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOINHERIT PASSWORD %L',
  :'metrics_password'
) \gexec
SELECT format(
  'REVOKE CONNECT, TEMPORARY ON DATABASE %I FROM PUBLIC',
  current_database()
) \gexec
SELECT format(
  'GRANT CONNECT ON DATABASE %I TO sms_owner,sms_auth,sms_accept,sms_send,sms_callback,sms_export,sms_scheduler,sms_metrics,sms_channel',
  current_database()
) \gexec
-- 首次安装时版本表由迁移创建。存量 0003 先授最窄读权，避免在旧头探测任何新对象。
DO $origin$
BEGIN
  IF to_regclass('public.alembic_version') IS NOT NULL THEN
    GRANT SELECT(version_num) ON public.alembic_version TO sms_send, sms_callback, sms_export;
  END IF;
END
$origin$;
COMMIT;
SQL
