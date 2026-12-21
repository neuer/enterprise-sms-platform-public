#!/usr/bin/env bash
# 使用一次性 PostgreSQL 固定真实数据库并发/租约恢复合同；不连接真实厂商。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ "${SMS_DOCKER_PUBLIC_SESSION:-0}" != "1" ]]; then
  exec "$ROOT/scripts/docker_public.sh" run -- bash "$0" "$@"
fi

tmp_root="$(mktemp -d "${TMPDIR:-/tmp}/sms-vendor-postgres.XXXXXX")"
chmod 700 "$tmp_root"
claim="$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"
container="sms-vendor-postgres-$claim"
redis_container="sms-vendor-auth-redis-$claim"
label="org.sms.test.claim=$claim"
pg_id=""
redis_id=""
database="sms_vendor_recovery"
owner_password_file="$tmp_root/db_owner_password"
data_aes_key_file="$tmp_root/data_aes_key"
data_hmac_key_file="$tmp_root/data_hmac_key"
owner_password="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
data_aes_key="$(python3 -c 'import base64, secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())')"
data_hmac_key="$(python3 -c 'import base64, secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())')"
umask 077
printf '%s\n' "$owner_password" >"$owner_password_file"
printf '%s\n' "$data_aes_key" >"$data_aes_key_file"
printf '%s\n' "$data_hmac_key" >"$data_hmac_key_file"
# 外层目录保持仅当前操作者可遍历；文件使用 Docker secrets 的只读模式，
# 让容器内已降权的 postgres 用户能够读取只读 bind mount。
chmod 0444 "$owner_password_file"

owned() {
  [[ "$1" =~ ^[a-f0-9]{64}$ ]] &&
    [[ "$(docker inspect --type container --format '{{index .Config.Labels "org.sms.test.claim"}}' "$1")" == "$claim" ]]
}
cleanup() {
  local id rc=0
  for id in "$pg_id" "$redis_id"; do
    [[ -n "$id" ]] || continue
    if owned "$id"; then
      docker rm -fv "$id" >/dev/null || rc=1
    else
      echo "拒绝清理归属不明的临时容器" >&2
      rc=1
    fi
  done
  rm -rf "$tmp_root"
  if [[ "$rc" != 0 ]]; then exit "$rc"; fi
}
trap cleanup EXIT

pg_id="$(docker run --detach --name "$container" --label "$label" \
  --tmpfs /var/lib/postgresql/data:rw,nosuid,nodev,size=512m \
  --publish 127.0.0.1::5432 \
  --env POSTGRES_DB="$database" \
  --env POSTGRES_USER=sms_owner \
  --env POSTGRES_PASSWORD_FILE=/run/secrets/db_owner_password \
  --volume "$owner_password_file:/run/secrets/db_owner_password:ro" \
  --volume "$ROOT/deploy/initdb/01-create-app-role.sh:/docker-entrypoint-initdb.d/01-create-app-role.sh:ro" \
  postgres:16-alpine)"
owned "$pg_id"
container="$pg_id"

ready=0
for _ in $(seq 1 90); do
  if docker exec "$container" pg_isready -h 127.0.0.1 -U sms_owner -d "$database" >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
[ "$ready" = "1" ] || {
  container_status="$(docker inspect --format="{{.State.Status}}" "$container" 2>/dev/null || printf '%s' unknown)"
  printf '一次性 PostgreSQL 未就绪（容器状态：%s）\n' "$container_status" >&2
  docker logs "$container" >&2 || true
  exit 1
}

redis_id="$(docker run --detach --name "$redis_container" --label "$label" \
  --publish 127.0.0.1::6379 \
  redis:7-alpine)"
owned "$redis_id"
redis_container="$redis_id"
redis_ready=0
for _ in $(seq 1 30); do
  if docker exec "$redis_container" redis-cli ping >/dev/null 2>&1; then
    redis_ready=1
    break
  fi
  sleep 1
done
[ "$redis_ready" = "1" ] || {
  printf '一次性 Redis 未就绪\n' >&2
  docker logs "$redis_container" >&2 || true
  exit 1
}
redis_port_mapping="$(docker port "$redis_container" 6379/tcp)"
case "$redis_port_mapping" in
  127.0.0.1:[0-9]*)
    redis_port="${redis_port_mapping#127.0.0.1:}"
    ;;
  *)
    printf '%s\n' "一次性 Redis 端口映射不安全" >&2
    exit 1
    ;;
esac

port_mapping="$(docker port "$container" 5432/tcp)"
case "$port_mapping" in
  127.0.0.1:[0-9]*)
    port="${port_mapping#127.0.0.1:}"
    ;;
  *)
    printf '%s\n' "一次性 PostgreSQL 端口映射不安全" >&2
    exit 1
    ;;
esac

(
  cd "$ROOT/backend"
  # 可传 pytest 文件/nodeid 做定向修复；CI 默认全收集并由独立清单核验。
  pytest_args=(-q --tb=short "$@")
  if [[ "${SMS_COVERAGE:-0}" == "1" ]]; then
    if [[ -n "${SMS_COVERAGE_CONFIG:-}" ]]; then
      pytest_args+=(--cov --cov-config="$SMS_COVERAGE_CONFIG" --cov-report=)
    else
      pytest_args+=(--cov=app --cov-report=)
    fi
  fi
  ENVIRONMENT=test DEBUG=1 AUTH_MOCK=1 VENDOR_MOCK=1 CHANNEL_MOCK=1 \
  DB_HOST=127.0.0.1 \
  DB_PORT="$port" \
  DB_NAME="$database" \
  DB_OWNER_PASSWORD_FILE="$owner_password_file" \
  DATA_AES_KEY_FILE="$data_aes_key_file" \
  DATA_HMAC_KEY_FILE="$data_hmac_key_file" \
    uv run --locked alembic upgrade head

  docker exec -i "$container" psql -qAt \
    -U sms_owner -d "$database" -v ON_ERROR_STOP=1 <<'SQL' >/dev/null
DO $$
DECLARE
  anchor timestamptz;
  m timestamptz;
  next_m timestamptz;
  suffix text;
  parent_name text;
BEGIN
  anchor := date_trunc('month', now() AT TIME ZONE 'Asia/Shanghai') AT TIME ZONE 'Asia/Shanghai';
  FOREACH parent_name IN ARRAY ARRAY['sms_message', 'sms_reply'] LOOP
    FOR m IN
      SELECT unnest(ARRAY[
        timestamptz '2026-07-01 00:00:00+08',
        timestamptz '2026-08-01 00:00:00+08',
        anchor,
        (anchor AT TIME ZONE 'Asia/Shanghai' + interval '1 month') AT TIME ZONE 'Asia/Shanghai'
      ])
    LOOP
      next_m := (m AT TIME ZONE 'Asia/Shanghai' + interval '1 month') AT TIME ZONE 'Asia/Shanghai';
      suffix := to_char(m AT TIME ZONE 'Asia/Shanghai', 'YYYY_MM');
      EXECUTE format(
        'CREATE TABLE IF NOT EXISTS public.%I PARTITION OF public.%I FOR VALUES FROM (%L) TO (%L)',
        parent_name || '_' || suffix,
        parent_name,
        m,
        next_m
      );
    END LOOP;
  END LOOP;
END
$$;
SQL

  role_boundary_result="$(
    docker exec -i "$container" psql -qAt \
      -U sms_owner -d "$database" -v ON_ERROR_STOP=1 <<'SQL'
BEGIN;
-- 模拟存量键被所有者意外重新写入，所有运行角色仍须拒绝读取。
INSERT INTO sys_config(key, value) VALUES ('security_daily_resend_api_key', 'synthetic');
UPDATE sys_config
SET value=CASE key
  -- 本测试只验证 RLS/SECURITY DEFINER 可见性，不解密凭据；使用非敏感的
  -- 合成信封标记，避免绕过生产中禁止 Webhook 明文落库的约束。
  WHEN 'alert_wecom_webhook' THEN 'sealed:v1:synthetic-non-secret'
  WHEN 'alert_mail_to' THEN 'security@example.invalid'
  ELSE value
END
WHERE key IN (
  'alert_wecom_webhook','alert_mail_to'
);
SET ROLE sms_auth;
SELECT
  EXISTS(SELECT 1 FROM sys_config WHERE key='alert_wecom_webhook'),
  EXISTS(SELECT 1 FROM sys_config WHERE key='security_daily_resend_api_key'),
  (SELECT wecom_configured FROM alert_channel_availability()),
  (SELECT smtp_configured FROM alert_channel_availability());
RESET ROLE;
SET ROLE sms_callback;
SELECT
  EXISTS(SELECT 1 FROM sys_config WHERE key='alert_wecom_webhook'),
  EXISTS(SELECT 1 FROM sys_config WHERE key='security_daily_resend_api_key'),
  (SELECT wecom_configured FROM alert_channel_availability()),
  (SELECT smtp_configured FROM alert_channel_availability());
RESET ROLE;
SET ROLE sms_accept;
SELECT
  EXISTS(SELECT 1 FROM sys_config WHERE key='alert_wecom_webhook'),
  EXISTS(SELECT 1 FROM sys_config WHERE key='security_daily_resend_api_key');
RESET ROLE;
ROLLBACK;
SQL
  )"
  expected_role_boundary=$'f|f|t|t\nt|f|t|t\nt|f'
  if [[ "$role_boundary_result" != "$expected_role_boundary" ]]; then
    printf 'sys_config 敏感行运行角色隔离异常\n' >&2
    exit 1
  fi
  export_boundary_result="$(
    docker exec "$container" psql -qAt \
      -U sms_owner -d "$database" -v ON_ERROR_STOP=1 -c "
      SELECT
        has_column_privilege('sms_export','export_task','status','UPDATE'),
        has_column_privilege('sms_export','export_task','file_path','UPDATE'),
        NOT has_column_privilege('sms_export','export_task','decrypted','UPDATE'),
        NOT has_column_privilege('sms_export','export_task','filters','UPDATE'),
        NOT has_column_privilege('sms_export','export_task','scope_dept','UPDATE'),
        NOT has_column_privilege(
          'sms_export','export_task','creator_account_id','UPDATE'
        );"
  )"
  if [[ "$export_boundary_result" != "t|t|t|t|t|t" ]]; then
    printf 'export_task 授权元数据更新边界异常\n' >&2
    exit 1
  fi

  ENVIRONMENT=test DEBUG=1 AUTH_MOCK=1 VENDOR_MOCK=1 CHANNEL_MOCK=1 \
  SMS_ISOLATED_TEST_DATABASE="$database" \
  DB_OWNER_PASSWORD_FILE="$owner_password_file" \
  DATA_AES_KEY_FILE="$data_aes_key_file" \
  DATA_HMAC_KEY_FILE="$data_hmac_key_file" \
  EXPORT_AUTH_POSTGRES_DSN="postgresql+asyncpg://sms_owner:${owner_password}@127.0.0.1:${port}/${database}" \
  SECURITY_SESSION_POSTGRES_DSN="postgresql+asyncpg://sms_owner:${owner_password}@127.0.0.1:${port}/${database}" \
  OUTBOX_POSTGRES_DSN="postgresql+asyncpg://sms_owner:${owner_password}@127.0.0.1:${port}/${database}" \
  AUTH_GUARD_REDIS_URL="redis://127.0.0.1:${redis_port}/0" \
    uv run --locked python -m pytest -c pyproject.toml --rootdir=. "${pytest_args[@]}" --strict-markers \
      -p scripts_support.gate_evidence --gate-shard postgres \
      --gate-evidence "${SMS_TEST_EVIDENCE:-$tmp_root/tests.json}" \
      --junitxml "${SMS_TEST_JUNIT:-$tmp_root/junit.xml}" --durations=30
)

printf '%s\n' "真实 PostgreSQL 恢复、稳定主体授权与安全会话合同通过：一次性数据库，仅合成数据"
