#!/usr/bin/env bash
# 安全的一键本地测试栈：仅允许 dev mock 配置，不读取或打印任何 secret。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${LOCAL_ENV_FILE:-$ROOT/.env}"
SECRETS_DIR="${LOCAL_SECRETS_DIR:-$ROOT/deploy/secrets}"
WEB_PORT="${WEB_PORT:-18180}"
API_PORT="${API_PORT:-18100}"
MOCK_VENDOR_PORT="${MOCK_VENDOR_PORT:-19128}"
LOCAL_HEALTH_ATTEMPTS="${LOCAL_HEALTH_ATTEMPTS:-60}"

fail() {
  printf '错误：%s\n' "$*" >&2
  return 1
}

usage() {
  cat <<EOF
用法：scripts/local_test.sh prepare|up|status|down|reset|help

  prepare 创建缺失的开发配置/secrets，但不启动容器
  up      创建缺失的开发配置/secrets，启动全栈并 seed
  status  查看容器与 Web/API/mock 健康状态
  down    停止本地栈，保留数据库与 Redis 卷
  reset   销毁本地测试卷并重新启动、seed
  help    显示本帮助

默认地址：
  Web:         http://localhost:${WEB_PORT}
  API:         http://localhost:${API_PORT}
  Mock vendor: http://localhost:${MOCK_VENDOR_PORT}

本地 mock 登录（密码从本机 0600 secret 文件读取）：
  admin01 / approver01 / operator01 / viewer01
  密码文件：${SECRETS_DIR}/ldap_bind_password

可在命令前设置 WEB_PORT、API_PORT、MOCK_VENDOR_PORT 覆盖默认端口。
EOF
}

env_value() {
  local key="$1"
  awk -v key="$key" '
    $0 ~ "^[[:space:]]*" key "[[:space:]]*=" {
      sub("^[[:space:]]*" key "[[:space:]]*=[[:space:]]*", "")
      sub("[[:space:]]*#.*$", "")
      gsub("^[[:space:]]+|[[:space:]]+$", "")
      print
      exit
    }
  ' "$ENV_FILE"
}

ensure_dev_env() {
  if [[ ! -f "$ENV_FILE" ]]; then
    install -m 0600 "$ROOT/deploy/.env.example" "$ENV_FILE"
    printf '已创建本地开发配置：%s\n' "$ENV_FILE"
  fi
  chmod 0600 "$ENV_FILE"
}

validate_dev_env() {
  [[ -f "$ENV_FILE" ]] || fail "缺少 $ENV_FILE，请先执行 local_test.sh up"
  [[ "$(env_value ENVIRONMENT)" == "development" ]] || \
    fail "本地测试要求 ENVIRONMENT=development"
  [[ "$(env_value DEBUG)" == "1" ]] || fail "本地测试要求 DEBUG=1"
  [[ "$(env_value AUTH_MOCK)" == "1" ]] || fail "本地测试要求 AUTH_MOCK=1"
  [[ "$(env_value VENDOR_MOCK)" == "1" ]] || fail "本地测试要求 VENDOR_MOCK=1"
  [[ "$(env_value CHANNEL_MOCK)" == "1" ]] || fail "本地测试要求 CHANNEL_MOCK=1"
  [[ "$(env_value VENDOR_BASE_URL)" == "http://mock-vendor:9028" ]] || \
    fail "本地测试要求 VENDOR_BASE_URL=http://mock-vendor:9028"
}

create_text_secret() {
  local name="$1"
  local value="$2"
  local target="$SECRETS_DIR/$name"
  [[ -e "$target" ]] && { chmod 0600 "$target"; return; }
  local temporary="$SECRETS_DIR/.${name}.$$"
  printf '%s' "$value" > "$temporary"
  chmod 0600 "$temporary"
  mv "$temporary" "$target"
}

create_random_secret() {
  local name="$1"
  local bytes="$2"
  local target="$SECRETS_DIR/$name"
  [[ -e "$target" ]] && { chmod 0600 "$target"; return; }
  local temporary="$SECRETS_DIR/.${name}.$$"
  openssl rand -base64 "$bytes" > "$temporary"
  chmod 0600 "$temporary"
  mv "$temporary" "$target"
}

ensure_random_login_secret() {
  local target="$SECRETS_DIR/ldap_bind_password"
  if [[ -f "$target" ]]; then
    local length
    length="$(wc -c < "$target" | tr -d '[:space:]')"
    if [[ "$length" -ge 32 ]]; then
      chmod 0600 "$target"
      return
    fi
  fi
  local temporary="$SECRETS_DIR/.ldap_bind_password.$$"
  openssl rand -base64 32 > "$temporary"
  chmod 0600 "$temporary"
  mv "$temporary" "$target"
}

ensure_alert_credential_keypair() {
  local prefix="${1:-alert_credential}"
  local public_target="$SECRETS_DIR/${prefix}_public_key"
  local private_target="$SECRETS_DIR/${prefix}_private_key"
  if [[ ( -f "$public_target" && ! -f "$private_target" ) || ( ! -f "$public_target" && -f "$private_target" ) ]]; then fail "密钥对残缺，请检查本地 Mock 配置"; fi
  if [[ -f "$public_target" && -f "$private_target" ]]; then
    chmod 0600 "$public_target" "$private_target"
    return
  fi

  local temporary_pem="$SECRETS_DIR/.alert-credential-private.$$.pem"
  local temporary_private_der="$SECRETS_DIR/.alert-credential-private.$$.der"
  local temporary_public_der="$SECRETS_DIR/.alert-credential-public.$$.der"
  local temporary_private="$SECRETS_DIR/.alert_credential_private_key.$$"
  local temporary_public="$SECRETS_DIR/.alert_credential_public_key.$$"
  trap 'rm -f -- "$temporary_pem" "$temporary_private_der" "$temporary_public_der" "$temporary_private" "$temporary_public"' RETURN
  openssl genpkey -algorithm X25519 -out "$temporary_pem"
  openssl pkey -in "$temporary_pem" -outform DER -out "$temporary_private_der"
  openssl pkey -in "$temporary_pem" -pubout -outform DER -out "$temporary_public_der"
  tail -c 32 "$temporary_private_der" | openssl base64 -A > "$temporary_private"
  tail -c 32 "$temporary_public_der" | openssl base64 -A > "$temporary_public"
  printf '\n' >> "$temporary_private"
  printf '\n' >> "$temporary_public"
  chmod 0600 "$temporary_private" "$temporary_public"
  mv "$temporary_private" "$private_target"
  mv "$temporary_public" "$public_target"
  rm -f -- "$temporary_pem" "$temporary_private_der" "$temporary_public_der"
  trap - RETURN
}

ensure_dev_secrets() {
  install -d -m 0700 "$SECRETS_DIR"
  umask 077
  create_text_secret vendor_secret_name mock
  create_text_secret vendor_secret_key mock
  create_random_secret data_aes_key 32
  create_random_secret data_hmac_key 32
  create_random_secret api_key_pepper_key 32
  create_random_secret audit_context_key 32
  create_random_secret audit_system_api_context_key 32
  create_random_secret audit_system_realtime_context_key 32
  create_random_secret audit_system_bulk_context_key 32
  ensure_alert_credential_keypair
  create_random_secret jwt_secret 48
  ensure_random_login_secret
  create_random_secret metrics_scrape_token 48
  create_random_secret db_owner_password 32
  create_random_secret db_auth_password 32
  create_random_secret db_accept_password 32
  create_random_secret db_send_password 32
  create_random_secret db_callback_password 32
  create_random_secret db_export_password 32
  create_random_secret db_scheduler_password 32
  create_random_secret db_metrics_password 32
  create_random_secret db_channel_password 32
  create_random_secret api_host_ingress_private_key 32
  ensure_alert_credential_keypair channel_endpoint
  create_text_secret host_intent_verify_pubkeys '{}'
  create_random_secret notify_credential_pepper 32
  create_random_secret notify_plan_binding_key 32
  create_random_secret notify_cursor_key 32
  create_text_secret channel_wecom_credentials '{"mock":true}'
  create_text_secret channel_smtp_credentials '{"mock":true}'
  create_random_secret redis_broker_password 32
  create_random_secret redis_auth_password 32
  create_random_secret redis_control_password 32
  # 开发栈不启用 Redis TLS；仍生成有界占位值以保持 26 个原有槽位和 10 个通知槽位齐全。
  create_random_secret redis_tls_server_key 32
}

compose() {
  local catalog_dir="${SMS_MOCK_CATALOG_DIR:-$ROOT/.test-update/mock-vendor-catalog}"
  install -d -m 0777 "$catalog_dir"
  SMS_MOCK_CATALOG_DIR="$catalog_dir" \
  WEB_PORT="$WEB_PORT" API_PORT="$API_PORT" MOCK_VENDOR_PORT="$MOCK_VENDOR_PORT" \
  SMS_PLATFORM_ROOT="$ROOT" \
  SMS_SECRETS_MODE=development \
  SMS_DEV_API_PORT=1 \
  SMS_TRUSTED_PROXY_CONF="${SMS_TRUSTED_PROXY_CONF:-$ROOT/.test-update/trusted-proxies.conf}" \
  SMS_RUNTIME_ROOT="${SMS_RUNTIME_ROOT:-${TMPDIR:-/tmp}/sms-platform-${UID}/secrets}" \
  COMPOSE_PROFILES=dev \
    "$ROOT/deploy/sms-compose" "$@"
}

require_commands() {
  local command_name
  for command_name in docker curl openssl awk install tail python3; do
    command -v "$command_name" >/dev/null || fail "缺少主机命令：$command_name"
  done
  docker compose version >/dev/null
}

require_prepare_commands() {
  local command_name
  for command_name in openssl awk install tail; do
    command -v "$command_name" >/dev/null || fail "缺少主机命令：$command_name"
  done
}

prepare() {
  require_prepare_commands
  ensure_dev_env
  validate_dev_env
  ensure_dev_secrets
  printf '开发配置与 secrets 已准备完成\n'
}

check_mock_catalog() {
  local state_file catalog_status template_count sign_count db_counts db_templates db_signs
  state_file="$(mktemp)"
  if ! curl -fsS "http://localhost:${MOCK_VENDOR_PORT}/_mock/state" >"$state_file"; then
    rm -f "$state_file"
    printf 'Mock 目录：无法读取（厂商模拟未就绪）\n'
    return 1
  fi
  catalog_status="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["catalog"]["status"])' "$state_file")"
  template_count="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["catalog"]["template_count"])' "$state_file")"
  sign_count="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["catalog"]["sign_count"])' "$state_file")"
  rm -f "$state_file"
  if [[ "$catalog_status" == "invalid" ]]; then
    fail "Mock 厂商目录损坏或版本不受支持，已停止绑定验收。不要静默把序列回零。隔离测试环境在获得完整重置授权后，执行 scripts/local_test.sh reset 成对重建数据库与目录。"
    return 1
  fi
  db_counts="$(compose exec -T postgres sh -ec 'export PGPASSWORD="$(cat /run/secrets/db_owner_password)"; exec psql -U sms_owner -d "${POSTGRES_DB:-sms}" -Atqc "SELECT (SELECT count(*) FROM sms_template WHERE vendor_template_id IS NOT NULL), (SELECT count(*) FROM sms_sign WHERE vendor_sign_id IS NOT NULL)"')" \
    || fail "无法核对数据库中的厂商模板/签名绑定"
  db_templates="${db_counts%%|*}"
  db_signs="${db_counts##*|}"
  if [[ "$template_count" == "0" && "$sign_count" == "0" && ( "$db_templates" != "0" || "$db_signs" != "0" ) ]]; then
    fail "Mock 目录为空，但数据库仍有厂商模板或签名绑定。继续绑定会复用编号。请在隔离测试环境获得完整重置授权后执行 scripts/local_test.sh reset；不要改死信、放宽唯一约束或删除未知卷。"
    return 1
  fi
  printf 'Mock 目录：%s（模板 %s，签名 %s）\n' "$catalog_status" "$template_count" "$sign_count"
}

wait_url() {
  local label="$1"
  local url="$2"
  local attempt
  for attempt in $(seq 1 "$LOCAL_HEALTH_ATTEMPTS"); do
    if curl -fsS "$url" >/dev/null; then
      printf '%s 已就绪\n' "$label"
      return 0
    fi
    sleep 2
  done
  fail "$label 健康检查超时：$url"
}

seed_dev() {
  local destination="$SECRETS_DIR/dev-apikeys.txt"
  local temporary
  if [[ -f "$SECRETS_DIR/dev-apikeys.txt" ]]; then
    chmod 0600 "$SECRETS_DIR/dev-apikeys.txt"
    compose exec -T api sh -ec \
      'umask 077; exec dd of="$1" status=none' sh /tmp/dev-apikeys.txt \
      < "$SECRETS_DIR/dev-apikeys.txt"
  fi
  compose exec -T api python -m app.cli seed-dev --keys-file /tmp/dev-apikeys.txt
  temporary="$(mktemp "${destination}.tmp.XXXXXX")"
  chmod 0600 "$temporary"
  if ! compose exec -T api sh -ec \
    'exec dd if="$1" status=none' sh /tmp/dev-apikeys.txt > "$temporary"; then
    rm -f "$temporary"
    return 1
  fi
  mv "$temporary" "$destination"
  chmod 0600 "$destination"
}

print_ready() {
  printf '\n本地测试环境已就绪\n'
  printf '  Web 登录：    http://localhost:%s/login\n' "$WEB_PORT"
  printf '  API 存活：    http://localhost:%s/livez\n' "$API_PORT"
  printf '  API 就绪：    http://localhost:%s/readyz\n' "$API_PORT"
  printf '  Mock 状态：   http://localhost:%s/_mock/state\n' "$MOCK_VENDOR_PORT"
  printf '  用户名：      admin01 / approver01 / operator01 / viewer01\n'
  printf '  密码文件：    %s/ldap_bind_password（不回显）\n' "$SECRETS_DIR"
  printf '  停止命令：    scripts/local_test.sh down\n'
}

up() {
  require_commands
  ensure_dev_env
  validate_dev_env
  ensure_dev_secrets
  compose up -d --build
  wait_url API "http://localhost:${API_PORT}/readyz"
  wait_url 'Mock vendor' "http://localhost:${MOCK_VENDOR_PORT}/_mock/state"
  check_mock_catalog
  seed_dev
  print_ready
}

status() {
  require_commands
  compose ps
  printf '\n访问地址：Web http://localhost:%s/login · API http://localhost:%s · Mock http://localhost:%s\n' \
    "$WEB_PORT" "$API_PORT" "$MOCK_VENDOR_PORT"
  curl -fsS "http://localhost:${API_PORT}/livez" >/dev/null \
    && printf 'API process: alive\n' || printf 'API process: unavailable\n'
  curl -fsS "http://localhost:${API_PORT}/readyz" >/dev/null \
    && printf 'API traffic: ready\n' || printf 'API traffic: not ready\n'
  curl -fsS "http://localhost:${MOCK_VENDOR_PORT}/_mock/state" >/dev/null \
    && printf 'Mock vendor: healthy\n' || printf 'Mock vendor: unavailable\n'
  check_mock_catalog || true
}

down() {
  require_commands
  compose down
}

reset() {
  require_commands
  ensure_dev_env
  validate_dev_env
  ensure_dev_secrets
  compose down -v
  local catalog_dir="${SMS_MOCK_CATALOG_DIR:-$ROOT/.test-update/mock-vendor-catalog}"
  case "$catalog_dir" in
    "$ROOT"/.test-update/*) rm -rf -- "$catalog_dir" ;;
  esac
  up
}

public_docker_session() {
  case "${1:-}" in
    up|status|down|reset)
      if [[ "${SMS_DOCKER_PUBLIC_SESSION:-0}" != "1" ]]; then
        exec "$ROOT/scripts/docker_public.sh" run -- bash "$0" "$@"
      fi
      ;;
  esac
}

main() {
  case "${1:-help}" in
    prepare) prepare ;;
    up) up ;;
    status) status ;;
    down) down ;;
    reset) reset ;;
    help|-h|--help) usage ;;
    *)
      printf '不支持的命令：%s\n' "$1" >&2
      usage >&2
      return 2
      ;;
  esac
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  public_docker_session "$@"
  main "$@"
fi
