#!/bin/sh
# 宿主把本代对应域的一次激活凭证通过 stdin 送入，只允许两份入口生成的清单。
set -eu
umask 077
case "${1:-}" in active | rollback) ;; *) exit 2 ;; esac
cd /run/redis
test -S admin.sock && test "$(stat -c %a admin.sock)" = 600 || exit 1
IFS= read -r bootstrap || test -n "$bootstrap"
case "$bootstrap" in '' | *[!a-f0-9]*) exit 1 ;; esac
test "${#bootstrap}" -eq 64
mkdir .acl-lock
apply() {
  printf '%s\n' "$2" | redis-cli -s /run/redis/admin.sock --user "$1" --askpass -e --raw ACL LOAD 2>/dev/null | grep -qx OK
}
install_file() {
  cp "$1" .acl-lock/next
  mv -f .acl-lock/next users.acl
}
restore() {
  status=$?
  trap - EXIT HUP INT TERM
  if [ "$status" -ne 0 ] && [ -f .acl-lock/saved ]; then
    install_file .acl-lock/saved
    if ! apply sms_acl_bootstrap "$bootstrap"; then
      echo "ACL recovery requires operator verification" >&2
      exit 1
    fi
  fi
  rm -f .acl-lock/saved .acl-lock/next
  rmdir .acl-lock
  exit "$status"
}
trap restore EXIT
trap 'exit 1' HUP INT TERM
# 先校验上一份清单可加载，再引入单次身份。换入目标清单后该身份立即消失。
apply sms_acl_bootstrap "$bootstrap"
cp users.acl .acl-lock/saved
one_time="$(head -c 32 /dev/urandom | sha256sum | cut -d ' ' -f1)"
digest="$(printf '%s' "$one_time" | sha256sum | cut -d ' ' -f1)"
{
  cat .acl-lock/saved
  printf 'user sms_acl_maintainer reset on #%s -@all +acl|load\n' "$digest"
} >.acl-lock/next
mv -f .acl-lock/next users.acl
apply sms_acl_bootstrap "$bootstrap"
install_file "$1.acl"
apply sms_acl_maintainer "$one_time"
if apply sms_acl_maintainer "$one_time"; then exit 1; fi
apply sms_acl_bootstrap "$bootstrap"
printf 'ACL LOAD %s OK\n' "$1"
