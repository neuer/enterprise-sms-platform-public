#!/usr/bin/env bash
set -euo pipefail

report_path=""
if [ "$#" -eq 0 ]; then
  :
elif [ "$#" -eq 2 ] && [ "$1" = "--report" ]; then
  report_path="$2"
  case "$report_path" in
    /*) ;;
    *) echo "--report 必须使用绝对路径" >&2; exit 2 ;;
  esac
  if [ "$report_path" = "/" ]; then
    echo "--report 路径无效" >&2
    exit 2
  fi
else
  echo "用法: scripts/verify_data_images.sh [--report <absolute-path>]" >&2
  exit 2
fi
if [ -n "$report_path" ]; then
  rm -f -- "$report_path"
fi

root="$(git rev-parse --show-toplevel)"
if [[ "${SMS_DOCKER_PUBLIC_SESSION:-0}" != "1" ]]; then
  exec "$root/scripts/docker_public.sh" run -- bash "$0" "$@"
fi
cd "$root"

candidate="${CANDIDATE_SHA:-$(git rev-parse HEAD)}"
postgres_image="${POSTGRES_IMAGE:-sms-platform-release-postgres:${candidate}}"
redis_image="${REDIS_IMAGE:-sms-platform-release-redis:${candidate}}"

for image in "$postgres_image" "$redis_image"; do
  if ! docker image inspect "$image" >/dev/null 2>&1; then
    echo "缺少数据服务候选镜像: $image" >&2
    exit 1
  fi
done

umask 077
tmpdir="$(mktemp -d)"
trap 'rm -rf "$tmpdir"' EXIT
smoke_id="$(openssl rand -hex 16)"
[[ -n "$smoke_id" ]] || exit 1
labels=(--label "org.sms.image-smoke=$smoke_id")
if [[ -n "${G2_DISPOSABLE_RUN:-}" ]]; then
  labels+=(--label "org.sms.g2.run=$G2_DISPOSABLE_RUN")
fi
suffix="$(date +%s)-$$-$smoke_id"
postgres_container="sms-pg-image-smoke-${suffix}"
redis_container="sms-redis-image-smoke-${suffix}"
postgres_volume="sms-pg-image-smoke-${suffix}"
postgres_secret_volume="sms-pg-image-smoke-secrets-${suffix}"
redis_volume="sms-redis-image-smoke-${suffix}"

containers=("$postgres_container" "$redis_container")
volumes=("$postgres_volume" "$postgres_secret_volume" "$redis_volume")

owned_smoke_resource() {
  local kind="$1" name="$2" format
  case "$kind" in
    container) format='{{index .Config.Labels "org.sms.image-smoke"}}' ;;
    volume) format='{{index .Labels "org.sms.image-smoke"}}' ;;
    *) return 2 ;;
  esac
  [[ "$(docker "$kind" inspect --format "$format" "$name" 2>/dev/null)" == "$smoke_id" ]]
}

cleanup() {
  status=$?
  trap - EXIT
  set +e
  for name in "${containers[@]}"; do
    if owned_smoke_resource container "$name"; then
      if [ "$status" -ne 0 ]; then docker logs "$name" >&2; fi
      docker rm -f "$name" >/dev/null || status=1
    elif [ "$status" -eq 0 ]; then
      status=1
    fi
  done
  for name in "${volumes[@]}"; do
    if owned_smoke_resource volume "$name"; then
      docker volume rm "$name" >/dev/null || status=1
    elif [ "$status" -eq 0 ]; then
      status=1
    fi
  done
  rm -rf "$tmpdir"
  if [[ "$status" != 0 && -n "$report_path" ]]; then rm -f -- "$report_path"; fi
  exit "$status"
}

# 所有名称均先查重。Docker 对已有卷执行 create 可能成功，因此挂载前还要核对独占标签。
known_containers="$(docker container ls -a --format '{{.Names}}')"
known_volumes="$(docker volume ls --format '{{.Name}}')"
for name in "${containers[@]}"; do
  if grep -Fqx -- "$name" <<<"$known_containers"; then
    echo "容器已存在，无法确认资源归属" >&2; exit 1
  fi
done
for name in "${volumes[@]}"; do
  if grep -Fqx -- "$name" <<<"$known_volumes"; then
    echo "卷已存在，无法确认资源归属" >&2; exit 1
  fi
done

trap cleanup EXIT
openssl rand -hex 32 >"$tmpdir/db_owner_password"
for name in "${volumes[@]}"; do
  docker volume create "${labels[@]}" "$name" >/dev/null
  owned_smoke_resource volume "$name" || { echo "无法确认数据卷资源归属" >&2; exit 1; }
done

docker run --rm --network none --pull=never "${labels[@]}" \
  --user 0:0 \
  --entrypoint sh \
  --mount "type=bind,source=${tmpdir},target=/source,readonly" \
  --mount "type=volume,source=${postgres_secret_volume},target=/run/secrets" \
  "$postgres_image" -ec '
    cp /source/db_owner_password /run/secrets/db_owner_password
    chown postgres:postgres /run/secrets/db_owner_password
    chmod 0400 /run/secrets/db_owner_password
  '

start_postgres() {
  docker run -d --network none --pull=never "${labels[@]}" \
    --name "$postgres_container" \
    --mount "type=volume,source=${postgres_volume},target=/var/lib/postgresql/data" \
    --mount "type=volume,source=${postgres_secret_volume},target=/run/secrets,readonly" \
    --mount "type=bind,source=${root}/deploy/initdb/01-create-app-role.sh,target=/docker-entrypoint-initdb.d/01-create-app-role.sh,readonly" \
    -e POSTGRES_DB=sms_image_smoke \
    -e POSTGRES_USER=sms_owner \
    -e POSTGRES_PASSWORD_FILE=/run/secrets/db_owner_password \
    "$postgres_image" >/dev/null
}

wait_postgres() {
  for _ in $(seq 1 60); do
    # initdb 的临时实例仅监听 Unix socket；必须等正式 TCP 实例再校验角色。
    if docker exec "$postgres_container" pg_isready -h 127.0.0.1 \
      -U sms_owner -d sms_image_smoke >/dev/null 2>&1 && [ "$(
      docker exec "$postgres_container" psql -U sms_owner -d sms_image_smoke -Atc \
        "SELECT 1 FROM pg_roles WHERE rolname = 'sms_accept'" 2>/dev/null
    )" = "1" ]; then
      return 0
    fi
    sleep 1
  done
  echo "PostgreSQL 候选镜像未在 60 秒内就绪" >&2
  return 1
}

start_redis() {
  docker run -d --network none --pull=never "${labels[@]}" \
    --name "$redis_container" \
    --mount "type=volume,source=${redis_volume},target=/data" \
    "$redis_image" redis-server --appendonly yes --appendfsync always >/dev/null
}

wait_redis() {
  for _ in $(seq 1 30); do
    if docker exec "$redis_container" redis-cli ping 2>/dev/null | grep -qx PONG; then
      return 0
    fi
    sleep 1
  done
  echo "Redis 候选镜像未在 30 秒内就绪" >&2
  return 1
}

start_postgres
owned_smoke_resource container "$postgres_container"
wait_postgres
postgres_version_output="$(docker exec "$postgres_container" postgres --version)"
role_flags="$(
  docker exec "$postgres_container" psql -U sms_owner -d sms_image_smoke -Atc \
    "SELECT count(*)||'|'||bool_and(NOT rolcanlogin AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole AND NOT rolreplication AND NOT rolinherit AND NOT rolbypassrls)
     FROM pg_roles WHERE rolname IN ('sms_auth','sms_accept','sms_send','sms_callback','sms_export','sms_scheduler','sms_metrics',
       'sms_channel','sms_channel_definer','sms_channel_auth_verifier','sms_notify_writer')"
)"
if [ "$role_flags" != "11|true" ]; then
  echo "数据库运行角色占位属性异常: $role_flags" >&2
  exit 1
fi
docker exec "$postgres_container" psql -U sms_owner -d sms_image_smoke -v ON_ERROR_STOP=1 -c \
  "CREATE TABLE image_smoke (value text PRIMARY KEY);
   INSERT INTO image_smoke VALUES ('persisted');
   GRANT USAGE ON SCHEMA public TO sms_accept;
   GRANT SELECT ON image_smoke TO sms_accept;" \
  >/dev/null
docker exec "$postgres_container" psql -U sms_owner -d sms_image_smoke -v ON_ERROR_STOP=1 -c \
  "SET ROLE sms_accept; SELECT value FROM image_smoke WHERE value = 'persisted';" >/dev/null
owned_smoke_resource container "$postgres_container"
docker stop "$postgres_container" >/dev/null
owned_smoke_resource container "$postgres_container"
docker rm "$postgres_container" >/dev/null

start_postgres
owned_smoke_resource container "$postgres_container"
wait_postgres
postgres_marker="$(
  docker exec "$postgres_container" psql -U sms_owner -d sms_image_smoke -Atc \
    "SELECT value FROM image_smoke WHERE value = 'persisted'"
)"
if [ "$postgres_marker" != "persisted" ]; then
  echo "PostgreSQL 重启后未找到持久化标记" >&2
  exit 1
fi

start_redis
owned_smoke_resource container "$redis_container"
wait_redis
redis_version_output="$(docker exec "$redis_container" redis-server --version)"
docker exec "$redis_container" redis-cli SET image_smoke persisted >/dev/null
owned_smoke_resource container "$redis_container"
docker stop "$redis_container" >/dev/null
owned_smoke_resource container "$redis_container"
docker rm "$redis_container" >/dev/null

start_redis
owned_smoke_resource container "$redis_container"
wait_redis
redis_marker="$(docker exec "$redis_container" redis-cli GET image_smoke)"
if [ "$redis_marker" != "persisted" ]; then
  echo "Redis 重启后未找到 AOF 持久化标记" >&2
  exit 1
fi

if [ -n "$report_path" ]; then
  postgres_id="$(docker image inspect --format '{{.Id}}' "$postgres_image")"
  redis_id="$(docker image inspect --format '{{.Id}}' "$redis_image")"
  postgres_platform="$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$postgres_image")"
  redis_platform="$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$redis_image")"
  REPORT_OUT="$report_path" \
  CANDIDATE_SHA="$candidate" \
  PG_IMAGE="$postgres_image" PG_ID="$postgres_id" PG_PLAT="$postgres_platform" PG_VER="$postgres_version_output" \
  REDIS_IMAGE_REF="$redis_image" REDIS_ID="$redis_id" REDIS_PLAT="$redis_platform" REDIS_VER="$redis_version_output" \
  python3 - <<'PY'
import json, os, re, secrets, sys
from datetime import UTC, datetime
from pathlib import Path

pg_ver = os.environ["PG_VER"].strip()
redis_ver = os.environ["REDIS_VER"].strip()
if not re.match(r"^postgres \(PostgreSQL\) 16\.\d+", pg_ver):
    sys.stderr.write(f"unexpected PostgreSQL version output: {pg_ver}\n")
    raise SystemExit(1)
if not re.match(r"^Redis server v=7\.\d+\.\d+", redis_ver):
    sys.stderr.write(f"unexpected Redis version output: {redis_ver}\n")
    raise SystemExit(1)
out = Path(os.environ["REPORT_OUT"])
payload = {
    "schema_version": 1,
    "gate_type": "data_images",
    "candidate_commit": os.environ["CANDIDATE_SHA"],
    "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    "images": {
        "postgres": {
            "ref": os.environ["PG_IMAGE"],
            "image_id": os.environ["PG_ID"],
            "platform": os.environ["PG_PLAT"],
            "version": pg_ver,
        },
        "redis": {
            "ref": os.environ["REDIS_IMAGE_REF"],
            "image_id": os.environ["REDIS_ID"],
            "platform": os.environ["REDIS_PLAT"],
            "version": redis_ver,
        },
    },
    "passed": True,
}
out.parent.mkdir(parents=True, exist_ok=True)
tmp = out.parent / f".tmp-{out.name}-{secrets.token_hex(8)}"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
    fh.write("\n")
os.chmod(tmp, 0o600)
os.replace(tmp, out)
PY
fi

echo "数据镜像验证通过: PostgreSQL 角色/重启持久化, Redis AOF 重启持久化"
