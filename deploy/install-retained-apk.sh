#!/bin/sh
# 仅按组件清单安装当前架构已签名、已固定哈希的共享池软件包；任何缺失或异常均失败关闭。
set -eu
component="${1:-}"
case "$component" in
  api|postgres|web|redis) ;;
  *) echo 'unsupported retained APK component' >&2; exit 1 ;;
esac
arch="$(apk --print-arch)"
case "$arch" in
  x86_64|aarch64) ;;
  *) echo 'unsupported retained APK architecture' >&2; exit 1 ;;
esac
manifest="/apks/$component/$arch/SHA256SUMS"
test -s "$manifest"
cd "/apks/pool/$arch"
sha256sum -c "$manifest"
# 严格从组件 SHA256SUMS 提取包名列表，避免共享池中其他组件的包被选中。
pkgs="$(awk '{
  if (NF != 2 || $2 ~ /\// || $2 !~ /\.apk$/) exit 2
  print $2
}' "$manifest")"
set -- $pkgs
test "$#" -gt 0
test -f "$1"
test "$(wc -l < "$manifest" | tr -d ' ')" -eq "$#"
test "$(sha256sum "$@" | sort)" = "$(sort "$manifest")"
apk verify "$@"
apk --repositories-file /dev/null add --no-cache --no-network "$@"
# APK 安装日志含构建时钟；包数据库与签名证据仍保留，运行层不带构建日志。
rm -f /var/log/apk.log
