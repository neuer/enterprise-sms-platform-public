#!/bin/sh
set -eu

domain="${1:-}"
case "$domain" in
  broker | auth | control) ;;
  redis-server)
    exec docker-entrypoint.sh "$@"
    ;;
  *)
    echo "redis domain must be broker, auth or control" >&2
    exit 2
    ;;
esac

secret_file="/run/secrets/redis_${domain}_password"
username="sms_${domain}"
if [ ! -f "$secret_file" ] || [ -L "$secret_file" ]; then
  echo "redis ACL secret is unavailable" >&2
  exit 1
fi
password="$(cat "$secret_file")"
if [ "${#password}" -lt 32 ] || [ "${#password}" -gt 128 ]; then
  echo "redis ACL secret has invalid format" >&2
  exit 1
fi
case "$password" in
  *[!A-Za-z0-9_+/=-]*)
    echo "redis ACL secret has invalid format" >&2
    exit 1
    ;;
esac

case "$domain" in
  broker)
    maxmemory='384mb'
    # Broker users and hashes are generated from the host-only seed.
    # No consumer receives the seed or the ACL file.
    ;;
  auth)
    maxmemory='192mb'
    key_rules='~auth:* ~export:step-up:* ~vendor-test:step-up:*'
    command_rules='+ping +get +set +del +exists +incr +expire +pexpire +ttl +pttl +hget +hset +hsetnx +hdel +hmget +hgetall +type +persist +zadd +zrem +zrange +zrangebyscore +zcard +zscore +scan +time +eval +evalsha'
    ;;
  control)
    maxmemory='192mb'
    replay='(~ch_rl:* +zadd +zremrangebyscore +pexpireat +del) (~ch_tok:* +set +del +pexpireat) (~ch_script:v1 +set)'
    key_rules='~acceptance:* ~admission:* ~alert:* ~anomaly:* ~app:* ~approval:* ~batch:* ~blacklist:* ~callback:* ~dept:* ~freq:* ~idem:* ~lock:* ~queue:paused:* ~quota:* ~ratelimit:* ~scheduled:* ~sms-platform:* ~uat:* ~usage:* ~vuat:*'
    command_rules='+ping +info|memory +get +set +del +mget +exists +incr +incrby +expire +pexpire +pexpireat +ttl +pttl +hget +hset +hincrby +hdel +hgetall +hlen +hmget +type +sadd +srem +smembers +smismember +zadd +zcard +zrange +zrem +zremrangebyscore +time +eval +evalsha +script|load +multi +exec +discard +watch +unwatch +scan'
    ;;
esac

acl_file="/run/redis/users.acl"
umask 077
mkdir -p /run/redis
if [ "$domain" = broker ]; then
  broker_acl='/run/secrets/redis_broker_users.acl'
  if [ ! -f "$broker_acl" ] || [ -L "$broker_acl" ] || [ ! -s "$broker_acl" ]; then
    echo "broker role ACL is unavailable" >&2
    exit 1
  fi
  cat "$broker_acl" >"$acl_file"
else
  {
    # Redis 7 的 AOF 内部客户端使用 default 执行事务回放。保持禁用且无密码，
    # 仅授予本故障域已有权限及 AOF 规范化命令，避免重启静默丢失事务写入。
    printf 'user default reset off %s %s +select +multi +exec +pexpireat %s\n' \
      "$key_rules" "$command_rules" "${replay:-}"
    printf 'user %s reset on #%s %s &* %s\n' \
      "$username" "$(printf '%s' "$password" | sha256sum | cut -d ' ' -f1)" "$key_rules" "$command_rules"
  } >"$acl_file"
fi
unset password key_rules command_rules
append_acl() {
  test -s "$1" && test -f "$1" && test ! -L "$1" || exit 1
  cat "$1" >>"$acl_file"
}
if [ "$domain" = control ]; then
  append_acl /run/secrets/redis_control_channel.acl
fi
append_acl /run/secrets/redis_reload.acl
cp "$acl_file" /run/redis/active.acl
# 回切去掉增量身份和派发权，但保留 default 的 AOF 回放选择器。
sed -e 's/ +info|memory / /g' -e '/^user channel_ctrl /d' -e '/^user channel_loader /d' \
    -e '/^user sms_broker_channel /d' \
    -e '/^user sms_broker_dispatcher /s/ ~channel / /g' \
    -e '/^user sms_broker_dispatcher /s/ ~_kombu\.binding\.channel / /g' \
    /run/redis/active.acl >/run/redis/rollback.acl
case "${REDIS_CHANNEL_ACL_MODE:-active}" in
  active) ;;
  rollback) cp /run/redis/rollback.acl "$acl_file" ;;
  *) exit 2 ;;
esac

set -- \
  --aclfile "$acl_file" \
  --unixsocket /run/redis/admin.sock --unixsocketperm 600 \
  --appendonly yes \
  --appendfsync everysec \
  --maxmemory "$maxmemory" \
  --maxmemory-policy noeviction \
  --protected-mode yes

tls_required="${REDIS_TLS_REQUIRED:-0}"
case "$tls_required" in
  0) ;;
  1)
    tls_key='/run/secrets/redis_tls_server_key'
    tls_cert='/run/redis-tls/server.pem'
    tls_ca='/run/redis-tls/ca.pem'
    for tls_file in "$tls_key" "$tls_cert" "$tls_ca"; do
      if [ ! -f "$tls_file" ] || [ -L "$tls_file" ]; then
        echo "redis TLS material is unavailable" >&2
        exit 1
      fi
    done
    set -- "$@" \
      --port 0 \
      --tls-port 6379 \
      --tls-cert-file "$tls_cert" \
      --tls-key-file "$tls_key" \
      --tls-ca-cert-file "$tls_ca" \
      --tls-auth-clients no
    ;;
  *)
    echo "REDIS_TLS_REQUIRED must be 0 or 1" >&2
    exit 2
    ;;
esac

unset maxmemory tls_required
exec docker-entrypoint.sh redis-server "$@"
