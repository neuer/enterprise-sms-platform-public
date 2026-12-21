#!/usr/bin/env bash
set -euo pipefail

ROOT="$(git rev-parse --show-toplevel)"
if [[ "${SMS_DOCKER_PUBLIC_SESSION:-0}" != "1" ]]; then
  exec "$ROOT/scripts/docker_public.sh" run -- bash "$0" "$@"
fi
cd "$ROOT"

image="${REDIS_IMAGE:-sms-platform-redis:local}"
docker image inspect "$image" >/dev/null

suffix="$(python3 -c 'import secrets; print(secrets.token_hex(12))')"
umask 077
scratch="$(mktemp -d)"
owner="org.sms.redis.probe=$suffix"

owns() {
  docker "$1" inspect "$2" --format "$3" 2>/dev/null | grep -qxF "$suffix"
}

owns_container() {
  owns container "$1" '{{index .Config.Labels "org.sms.redis.probe"}}'
}

owns_volume() {
  owns volume "$1" '{{index .Labels "org.sms.redis.probe"}}'
}
domains=(broker auth control)
containers=()
volumes=()

cleanup() {
  local status=$?
  trap - EXIT
  set +e
  local resource
  for resource in "${containers[@]}"; do
    if owns_container "$resource"; then
      docker rm -f "$resource" >/dev/null || status=1
    else
      status=1
    fi
  done
  for resource in "${volumes[@]}"; do
    if owns_volume "$resource"; then
      docker volume rm "$resource" >/dev/null || status=1
    else
      status=1
    fi
  done
  rm -rf "$scratch"
  exit "$status"
}
trap cleanup EXIT

password_for() {
  cat "$scratch/redis_${1}_password"
}

client_password_for() {
  if [[ "$1" == broker ]]; then
    password_for broker | python3 -c '
import sys
sys.path.insert(0, sys.argv[1])
from prepare_runtime_secrets import broker_runtime_material
sys.stdout.buffer.write(broker_runtime_material(sys.stdin.buffer.read())["redis_broker_callback_password"])
' "$ROOT/deploy/scripts"
  else
    password_for "$1"
  fi
}

username_for() {
  if [[ "$1" == broker ]]; then
    printf sms_broker_callback
  else
    printf 'sms_%s' "$1"
  fi
}

container_for() {
  printf 'sms-redis-domain-%s-%s' "$1" "$suffix"
}

allowed_key_for() {
  case "$1" in
    broker) printf 'result:callback:probe' ;;
    auth) printf 'auth:probe' ;;
    control) printf 'quota:probe' ;;
  esac
}

forbidden_key_for() {
  case "$1" in
    broker) printf 'auth:jwt:revoked:probe' ;;
    auth) printf 'queue:paused:realtime' ;;
    control) printf 'auth:jwt:revoked:probe' ;;
  esac
}

python3 -B scripts/verify_channel_redis.py prepare "$scratch" "$suffix"
for domain in "${domains[@]}"; do
  container="$(container_for "$domain")"
  secret_volume="${container}-secrets"
  data_volume="${container}-data"
  ! docker container inspect "$container" >/dev/null 2>&1 || exit 1
  for volume in "$secret_volume" "$data_volume"; do
    ! docker volume inspect "$volume" >/dev/null 2>&1 || exit 1
    docker volume create --label "$owner" "$volume" >/dev/null
    owns_volume "$volume"
    volumes+=("$volume")
  done
  names=("redis_${domain}_password" "redis_${domain}_reload.acl")
  if [[ "$domain" == broker ]]; then
    names+=(redis_broker_users.acl)
  elif [[ "$domain" == control ]]; then
    names+=(redis_control_channel.acl)
  fi
  for name in "${names[@]}"; do
    target="$name"
    if [[ "$name" == *_reload.acl ]]; then target=redis_reload.acl; fi
    docker run --pull=never --rm -i --network none --label "$owner" --user 0:0 --entrypoint sh \
      --mount "type=volume,source=${secret_volume},target=/run/secrets" \
      "$image" -ec '
        umask 077
        cat > "/run/secrets/$1"
        chown 999:1000 "/run/secrets/$1"
        chmod 0400 "/run/secrets/$1"
      ' -- "$target" <"$scratch/$name"
  done
  docker run --pull=never --network none --label "$owner" -d \
    --name "$container" \
    --mount "type=volume,source=${secret_volume},target=/run/secrets,readonly" \
    --mount "type=volume,source=${data_volume},target=/data" \
    --tmpfs /run/redis:rw,noexec,nosuid,nodev,size=1m,uid=999,gid=1000,mode=0700 \
    "$image" "$domain" >/dev/null
  owns_container "$container"
  containers+=("$container")
done

for domain in "${domains[@]}"; do
  container="$(container_for "$domain")"
  for _ in $(seq 1 30); do
    if docker exec "$container" redis-domain-healthcheck "$domain"; then
      break
    fi
    sleep 1
  done
  docker exec "$container" redis-domain-healthcheck "$domain"
  docker exec "$container" sh -ec \
    "! grep -Eq '(^| )~\\*( |$)' /run/redis/users.acl"
  docker exec "$container" sh -ec \
    "! grep -Eq '(^| )\\+@all( |$)' /run/redis/users.acl"

  if docker exec "$container" redis-cli -e ping >/dev/null 2>&1; then
    echo "Redis default user unexpectedly accepted a command" >&2
    exit 1
  fi

  password="$(client_password_for "$domain")"
  username="$(username_for "$domain")"
  marker="isolated-${domain}"
  allowed_key="$(allowed_key_for "$domain")"
  forbidden_key="$(forbidden_key_for "$domain")"
  printf '%s\n' "$password" | docker exec -i "$container" \
    redis-cli --user "$username" --askpass -e SET "$allowed_key" "$marker" \
    >/dev/null
  # Lua 多写在 AOF 中编码为事务；同时覆盖绝对过期命令，不能只测单个 SET。
  printf '%s\n' "$password" | docker exec -i "$container" \
    redis-cli --user "$username" --askpass -e EVAL \
    "redis.call('SET',KEYS[1],'replay-one'); redis.call('SET',KEYS[2],'replay-two'); redis.call('PEXPIRE',KEYS[2],600000); return 1" \
    2 "${allowed_key}:transaction" "${allowed_key}:expiry" >/dev/null
  if printf '%s\n' "$password" | docker exec -i "$container" \
    redis-cli --user "$username" --askpass -e ACL SETUSER default on \
    >/dev/null 2>&1; then
    echo "Redis runtime account unexpectedly changed an ACL" >&2
    exit 1
  fi
  observed="$(
    printf '%s\n' "$password" | docker exec -i "$container" \
      redis-cli --user "$username" --askpass --raw -e GET "$allowed_key"
  )"
  if [[ "$observed" != "$marker" ]]; then
    echo "Redis domain returned an unexpected isolation marker" >&2
    exit 1
  fi
  if [[ "$domain" == broker ]]; then
    for forbidden in realtime realtime-report bulk unacked:realtime; do
      if printf '%s\n' "$password" | docker exec -i "$container" \
        redis-cli --user "$username" --askpass -e LPUSH "$forbidden" denied \
        >/dev/null 2>&1; then
        echo "broker consumer escaped its queue capability" >&2
        exit 1
      fi
    done
    if printf '%s\n' "$password" | docker exec -i "$container" \
      redis-cli --user "$username" --askpass -e PUBLISH celery.pidbox denied \
      >/dev/null 2>&1; then
      echo "broker remote control unexpectedly enabled" >&2
      exit 1
    fi
  fi
  if printf '%s\n' "$password" | docker exec -i "$container" \
    redis-cli --user "$username" --askpass -e SET "$forbidden_key" denied \
    >/dev/null 2>&1; then
    echo "Redis ACL unexpectedly allowed a cross-domain key" >&2
    exit 1
  fi
  if printf '%s\n' "$password" | docker exec -i "$container" \
    redis-cli --user "$username" --askpass -e KEYS '*' >/dev/null 2>&1; then
    echo "Redis ACL unexpectedly allowed key enumeration" >&2
    exit 1
  fi
  if printf '%s\n' "$password" | docker exec -i "$container" \
    redis-cli --user "$username" --askpass -e FLUSHALL >/dev/null 2>&1; then
    echo "Redis ACL unexpectedly allowed a dangerous command" >&2
    exit 1
  fi
  for dangerous_client_subcommand in PAUSE KILL UNBLOCK; do
    if printf '%s\n' "$password" | docker exec -i "$container" \
      redis-cli --user "$username" --askpass -e CLIENT \
      "$dangerous_client_subcommand" 1 >/dev/null 2>&1; then
      echo "Redis ACL unexpectedly allowed a dangerous CLIENT subcommand" >&2
      exit 1
    fi
  done
  if docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$container" |
    grep -Fq "$password"; then
    echo "Redis password leaked into container environment" >&2
    exit 1
  fi
done

python3 -B scripts/verify_channel_redis.py before "$scratch" "$suffix"
for domain in "${domains[@]}"; do
  container="$(container_for "$domain")"
  password="$(client_password_for "$domain")"
  username="$(username_for "$domain")"
  allowed_key="$(allowed_key_for "$domain")"
  marker="isolated-${domain}"
  owns_container "$container"
  docker restart "$container" >/dev/null
  for _ in $(seq 1 30); do
    if docker exec "$container" redis-domain-healthcheck "$domain"; then
      break
    fi
    sleep 1
  done
  observed="$(
    printf '%s\n' "$password" | docker exec -i "$container" \
      redis-cli --user "$username" --askpass --raw -e GET "$allowed_key"
  )"
  if [[ "$observed" != "$marker" ]]; then
    echo "Redis AOF restart did not preserve the domain marker" >&2
    exit 1
  fi
  for probe in transaction expiry; do
    expected=replay-one
    [[ "$probe" != expiry ]] || expected=replay-two
    observed="$(
      printf '%s\n' "$password" | docker exec -i "$container" \
        redis-cli --user "$username" --askpass --raw -e GET "${allowed_key}:${probe}"
    )"
    if [[ "$observed" != "$expected" ]]; then
      echo "Redis AOF restart did not preserve transaction writes" >&2
      exit 1
    fi
  done
  if docker logs "$container" 2>&1 | grep -Fq 'AOF-loading-client'; then
    echo "Redis reported an AOF replay error" >&2
    exit 1
  fi
  for default_password in '' "$password"; do
    if printf '%s\n' "$default_password" | docker exec -i "$container" \
      redis-cli --user default --askpass -e PING >/dev/null 2>&1; then
      echo "Redis disabled default user unexpectedly authenticated" >&2
      exit 1
    fi
  done
done

python3 -B scripts/verify_channel_redis.py after "$scratch" "$suffix"
for source_domain in "${domains[@]}"; do
  password="$(client_password_for "$source_domain")"
  for target_domain in "${domains[@]}"; do
    [[ "$source_domain" == "$target_domain" ]] && continue
    target_container="$(container_for "$target_domain")"
    if printf '%s\n' "$password" | docker exec -i "$target_container" \
      redis-cli --user "$(username_for "$target_domain")" --askpass -e PING >/dev/null 2>&1; then
      echo "Redis ACL unexpectedly accepted a credential from another domain" >&2
      exit 1
    fi
  done
done

echo "Redis 故障域验证通过: 独立最小 ACL、跨域拒绝、AOF 重启恢复、密码不入环境"
