#!/usr/bin/env bash
# scripts/verify_all.sh — 受保护变更、专项复验与生产候选的完整 G2 门禁
# 约定：隔离开发栈 ENVIRONMENT=development DEBUG=1 VENDOR_MOCK=1 AUTH_MOCK=1；禁止削弱门禁。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ "${SMS_DOCKER_PUBLIC_SESSION:-0}" != "1" ]]; then
  exec "$ROOT/scripts/docker_public.sh" run -- bash "$0" "$@"
fi
cd "$ROOT"
mode="full"
include_release_control=0
e2e_shard=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode)
      [[ $# -ge 2 ]] || exit 2
      mode="$2"
      shift 2
      ;;
    --include-release-control)
      include_release_control=1
      shift
      ;;
    --e2e-shard)
      [[ $# -ge 2 && "$2" =~ ^[123]$ ]] || exit 2
      e2e_shard="$2"
      shift 2
      ;;
    *)
      echo "usage: scripts/verify_all.sh [--mode full|integration] [--include-release-control] [--e2e-shard 1|2|3]" >&2
      exit 2
      ;;
  esac
done
case "$mode" in
  full)
    [[ "$e2e_shard" == 0 ]] || { echo 'full G2 requires all API cases' >&2; exit 2; }
    include_release_control=1
    ;;
  integration) ;;
  *)
    echo "verify_all: --mode must be full or integration" >&2
    exit 2
    ;;
esac
api_port="${API_PORT:-8000}"
mock_vendor_port="${MOCK_VENDOR_PORT:-9028}"
web_port="${WEB_PORT:-18080}"
STEP(){ printf '\n\033[1;36m── %s ──\033[0m\n' "$*"; }
timing_file="${G2_TIMING_FILE:-}"
if [ -n "$timing_file" ]; then
  : > "$timing_file"
fi
run_stage(){
  local stage="$1" name="$2" stage_function="$3"
  local started_ns ended_ns duration_ms stage_status status record_status=0
  STEP "${stage}/10 ${name}"
  started_ns="$(python3 -c 'import time; print(time.monotonic_ns())')"
  set +e
  ( set -euo pipefail; "$stage_function" )
  stage_status=$?
  set -e
  ended_ns="$(python3 -c 'import time; print(time.monotonic_ns())')"
  duration_ms=$(((ended_ns - started_ns) / 1000000))
  status="success"
  if [ "$stage_status" -ne 0 ]; then
    status="failure"
  fi
  printf 'G2_TIMING stage=%s status=%s duration_ms=%s\n' \
    "$stage" "$status" "$duration_ms"
  if [ -n "$timing_file" ]; then
    set +e
    python3 scripts/g2_timing.py record \
      --file "$timing_file" \
      --stage "$stage" \
      --name "$name" \
      --status "$status" \
      --duration-ms "$duration_ms"
    record_status=$?
    set -e
  fi
  if [ "$stage_status" -ne 0 ]; then
    return "$stage_status"
  fi
  return "$record_status"
}
compose(){
  SMS_PLATFORM_ROOT="$ROOT" \
  SMS_SECRETS_MODE=development \
  SMS_DEV_API_PORT=1 \
  SMS_RUNTIME_ROOT="${SMS_RUNTIME_ROOT:-${TMPDIR:-/tmp}/sms-platform-${UID}/secrets}" \
  CALLBACK_EGRESS_ALLOWED_PORTS="${CALLBACK_EGRESS_ALLOWED_PORTS:-80,443,9028}" \
  COMPOSE_PROFILES=dev \
    "$ROOT/deploy/sms-compose" "$@"
}
frontend_gate(){
  local -a docker_args=(
    run --rm -v "$PWD/frontend:/app" -v /app/node_modules -w /app
  )
  if [ -n "${G2_NPM_CACHE_DIR:-}" ]; then
    mkdir -p "$G2_NPM_CACHE_DIR"
    docker_args+=(-v "$G2_NPM_CACHE_DIR:/root/.npm" -e npm_config_cache=/root/.npm)
  fi
  local node_image="node:24-alpine"
  if [[ -n "${G2_DISPOSABLE_RUN:-}" ]]; then
    # 隔离任务复用构建时已取得的摘要，禁止隐式创建或移动主机的共享标签。
    node_image="$(awk '$1=="FROM" {print $2; exit}' frontend/Dockerfile)"
    [[ "$node_image" =~ ^node:24-alpine@sha256:[0-9a-f]{64}$ ]] || return 1
    docker_args+=(--pull=never --label "org.sms.g2.run=$G2_DISPOSABLE_RUN")
    docker_args+=(
      -e G2_ISOLATED=1
      -e "VITE_APP_VERSION=$G2_BUILD_APP_VERSION"
      -e "VITE_GIT_SHA=$G2_BUILD_SHA"
      -e "VITE_SCHEMA_REVISION=$G2_BUILD_SCHEMA"
    )
  fi
  docker "${docker_args[@]}" "$node_image" \
    sh -ec '
      npm ci --silent
      npm audit --audit-level=high
      npm run build:g2 & build_pid=$!
      npm run typecheck & typecheck_pid=$!
      # 保留全部用例、原始超时和三个并发检查。隔离 Docker 只限制 Vitest 的进程数。
      if [ "${G2_ISOLATED:-0}" = 1 ]; then
        npm test -- --maxWorkers=3 &
      else
        npm test &
      fi
      test_pid=$!
      check_status=0
      wait "$build_pid" || check_status=$?
      wait "$typecheck_pid" || check_status=$?
      wait "$test_pid" || check_status=$?
      exit "$check_status"
    '
}
seed_dev(){
  local destination="deploy/secrets/dev-apikeys.txt"
  local temporary
  compose exec -T api \
    python -m app.cli seed-dev --keys-file /tmp/dev-apikeys.txt
  temporary="$(mktemp "${destination}.tmp.XXXXXX")"
  chmod 600 "$temporary"
  if ! compose exec -T api sh -ec \
    'exec dd if="$1" status=none' sh /tmp/dev-apikeys.txt > "$temporary"; then
    rm -f "$temporary"
    return 1
  fi
  mv "$temporary" "$destination"
  chmod 600 "$destination"
}
wait_api_ready(){
  local attempt
  for attempt in $(seq 1 30); do
    if curl -sf "http://localhost:${api_port}/readyz"; then
      return 0
    fi
    sleep 2
  done
  echo "readyz 超时" >&2
  return 1
}
metrics_gate(){
  metrics_token="$(tr -d '\r\n' < deploy/secrets/metrics_scrape_token)"
  metrics_body="$(curl -sf -H "Authorization: Bearer ${metrics_token}" \
    "http://localhost:${api_port}/metrics")"
    for family in sms_queue_depth sms_send_rate_per_second sms_vendor_error_chunks \
    sms_uncertain_chunks sms_uncertain_lifecycle_chunks sms_callback_failures \
    sms_frequency_filtered_messages \
    sms_poll_lag_seconds sms_usage_projection_drift_dimensions \
    sms_usage_projection_drift_absolute_delta sms_metrics_snapshot_age_seconds \
    sms_send_admission sms_outbox_oldest_age_seconds sms_send_submit_outcome \
    sms_uncertain_effect sms_uncertain_effect_usage_subject_error \
    sms_uncertain_effect_oldest_pending_seconds \
    sms_uncertain_effect_child_recovered \
    auth_transition_created_total auth_transition_audit_success_total \
    auth_transition_audit_failure_total auth_transition_orphan_total \
    auth_transition_integrity_repair_total \
    auth_transition_envelope_invalid_total \
    auth_transition_pending_without_due auth_transition_due_without_payload \
    auth_transition_dead_letter_total auth_admit_total \
    auth_policy_cache_hit_total auth_policy_cache_miss_total \
    auth_policy_load_failure_total auth_policy_snapshot_age_seconds \
    auth_guard_db_queries_total; do
    # 读完输入，避免 grep -q 提前退出让 printf 在 pipefail 下误报 SIGPIPE。
    printf '%s\n' "$metrics_body" | grep "^# TYPE ${family} gauge$" >/dev/null || {
      echo "Prometheus 指标缺失: ${family}" >&2
      exit 1
    }
  done
}

stage_0(){
python3 scripts/check_spec_consistency.py
python3 scripts/check_public_readiness.py
python3 scripts/check_invariants.py
}

stage_1(){
python3 scripts/check_backend_static.py
}

stage_2(){
  local evidence
  evidence="$(mktemp -d "${TMPDIR:-/tmp}/sms-g2-tests.XXXXXX")"
  if [[ -n "${G2_DISPOSABLE_RUN:-}" && "${G2_KEEP_BACKEND_EVIDENCE:-0}" == 1 ]]; then
    # 由隔离运行保存测试清单、分片与合并摘要。目录仍由 mktemp 独占创建。
    bash scripts/run_backend_tests.sh full "$evidence"
  else
    ( trap 'rm -rf "$evidence"' EXIT
      bash scripts/run_backend_tests.sh full "$evidence" )
  fi
}

stage_3(){
( cd backend && ENVIRONMENT=test DEBUG=1 VENDOR_MOCK=1 CHANNEL_MOCK=1 AUTH_MOCK=1 \
    uv run --locked python scripts_support/check_migration.py )
}

stage_4(){
( cd backend && ENVIRONMENT=test DEBUG=1 VENDOR_MOCK=1 CHANNEL_MOCK=1 AUTH_MOCK=1 \
    uv run --locked python ../scripts/check_contract.py ../openapi.yaml )
}

stage_5(){
if [[ -z "${G2_DISPOSABLE_RUN:-}" ]]; then compose down -v; fi
if [ -n "${G2_DOCKER_CACHE_DIR:-}" ]; then
  bash scripts/build_g2_images.sh
  if [[ -n "${G2_DISPOSABLE_RUN:-}" ]]; then
    compose up -d --pull never
  else
    compose up -d
  fi
elif [[ -n "${G2_DISPOSABLE_RUN:-}" ]]; then
  compose up -d --build --pull never
else
  compose up -d --build
fi
if [[ -n "${G2_DISPOSABLE_RUN:-}" ]]; then
  : > "$link_dir/start"
  for _ in $(seq 1 120); do
    [[ ! -e "$link_dir/ready" ]] || break
    kill -0 "$link_pid" || return 1
    sleep 1
  done
  [[ -e "$link_dir/ready" ]] || return 1
fi
REDIS_IMAGE="${SMS_REDIS_IMAGE:-sms-platform-redis:local}" bash scripts/verify_redis_domains.sh
wait_api_ready
metrics_gate
compose exec -T api test ! -e /run/secrets/db_owner_password
bash scripts/verify_database_roles.sh
compose exec -T api test ! -e /run/secrets/redis_broker_password
compose exec -T worker-report test ! -e /run/secrets/audit_system_realtime_context_key
compose exec -T worker-report test ! -e /run/secrets/db_callback_password
compose exec -T worker-callback test ! -e /run/secrets/redis_auth_password
seed_dev
}

stage_6(){
python3 scripts/security_acceptance.py --base "http://localhost:${web_port}" --compose-file deploy/docker-compose.yml --secrets-dir deploy/secrets
}

stage_7(){
uv run --locked --project backend python scripts/e2e_api.py --base "http://localhost:${api_port}" --mock-base "http://localhost:${mock_vendor_port}" --keys deploy/secrets/dev-apikeys.txt --compose-file deploy/docker-compose.yml --ci-shard "$e2e_shard"
python3 scripts/verify_tls_termination_e2e.py \
  --project "$COMPOSE_PROJECT_NAME" \
  --web-port "$web_port" \
  --mock-password-file deploy/secrets/ldap_bind_password
}

stage_8(){
frontend_gate
}

stage_9(){
# Data image role/AOF persistence smoke does not replace the Trivy release gate.
POSTGRES_IMAGE="${SMS_POSTGRES_IMAGE:-sms-platform-postgres:local}" \
REDIS_IMAGE="${SMS_REDIS_IMAGE:-sms-platform-redis:local}" \
  bash scripts/verify_data_images.sh
}

if [[ "$mode" == full ]]; then
run_stage 0 "规格一致性与安全规则" stage_0
run_stage 1 "后端静态检查" stage_1
run_stage 2 "单元与集成测试" stage_2
run_stage 3 "迁移一致性" stage_3
run_stage 4 "完整契约一致性" stage_4
fi

# 新建专用项目时拒绝复用任何已有对象，退出前重新验证归属。
if [[ -n "${G2_DISPOSABLE_RUN:-}" ]]; then
  # 只有干净工作树才能以 HEAD 标记镜像。预演的未提交变更继续标记为 development。
  G2_BUILD_SHA=development
  candidate_changes="$(git status --porcelain --untracked-files=normal)"
  if [[ -z "$candidate_changes" ]]; then
    G2_BUILD_SHA="$(git rev-parse --verify HEAD)"
  fi
  if [[ -n "${SMS_GATE_SHA:-}" && "$SMS_GATE_SHA" != "$G2_BUILD_SHA" ]]; then
    echo "verify_all: disposable build SHA mismatch" >&2
    exit 1
  fi
  metadata="$(python3 scripts/release_metadata.py --root "$ROOT")"
  G2_BUILD_APP_VERSION="$(printf '%s' "$metadata" | python3 -c 'import json,sys; print(json.load(sys.stdin)["app_version"])')"
  G2_BUILD_SCHEMA="$(printf '%s' "$metadata" | python3 -c 'import json,sys; print(json.load(sys.stdin)["schema_revision"])')"
  export G2_BUILD_SHA G2_BUILD_APP_VERSION G2_BUILD_SCHEMA
  python3 scripts/g2_scope.py before
  link_dir="$(mktemp -d "${TMPDIR:-/tmp}/g2-link.XXXXXXXX")"
  python3 -B scripts/g2_loopback.py host "$link_dir" &
  link_pid=$!
fi
cleanup(){
  local link_status=0
  if [[ -n "${G2_DISPOSABLE_RUN:-}" ]]; then
    : > "$link_dir/stop"
    wait "$link_pid" || link_status=$?
    rm -f -- "$link_dir/start" "$link_dir/stop" "$link_dir/ready"
    rmdir "$link_dir"
    python3 scripts/g2_scope.py after || return 1
  fi
  compose down -v
  return "$link_status"
}
trap cleanup EXIT
run_stage 5 "干净整栈拉起" stage_5
run_stage 6 "运行态安全验收" stage_6
run_stage 7 "API 级 E2E" stage_7
if [[ "$mode" == full ]]; then
run_stage 8 "前端门禁" stage_8
fi
if [[ "$include_release_control" == 1 ]]; then
run_stage 9 "发布控制恢复烟测" stage_9
fi

echo -e "\n\033[1;32m✔ verify_all 全绿 mode=$mode release_control=$include_release_control\033[0m"
