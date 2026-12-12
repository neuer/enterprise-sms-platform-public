#!/usr/bin/env bash
# 经校验后由 root 将脚本与两个 catalog_*.py 安装在同一独立目录。
set -euo pipefail
[[ $EUID == 0 && $# == 2 && $1 =~ ^sha256:[0-9a-f]{64}$ ]] || exit 2
export LC_ALL=C
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
unset DOCKER_HOST DOCKER_CONTEXT DOCKER_CONFIG DOCKER_TLS_VERIFY DOCKER_CERT_PATH
root="$(dirname "$(realpath -- "$0")")"
[[ "$root" =~ ^/opt/sms-catalog-[a-f0-9-]+$ && "$(stat -c '%u:%a:%F' "$root")" == '0:700:directory' ]]
source_api=sms-platform-api-1
identity='{{.Image}} {{.State.Health.Status}} {{index .Config.Labels "com.docker.compose.project"}} {{index .Config.Labels "com.docker.compose.service"}}'
[[ "$(docker inspect --type container -f "$identity" "$source_api")" == "$1 healthy sms-platform api" ]]
mounts=()
add_module() {
    local file="$root/$1.py" folder=scripts_support
    [[ "$1" == catalog_bundle ]] && folder=app
    [[ "$(stat -c '%u:%a:%h:%F' "$file")" == '0:444:1:regular file' ]]
    mounts+=(--mount "type=bind,src=$file,dst=/app/$folder/$1.py,readonly")
}
add_runtime_secret() {
    local secret="/run/sms-platform/secrets/current/backend/$1" check
    [[ "$(stat -c '%u:%a:%F' "$secret")" == '10001:400:regular file' ]]
    check='{{range .Mounts}}{{if eq .Destination "/run/secrets/'"$1"'"}}{{.Source}} {{.RW}}{{end}}{{end}}'
    [[ "$(docker inspect --type container -f "$check" "$source_api")" == "$secret false" ]]
    mounts+=(--mount "type=bind,src=$secret,dst=/run/secrets/$1,readonly")
}
add_module catalog_inventory
add_module catalog_bundle
add_runtime_secret db_accept_password
case "$2" in
    inventory) command=(-m scripts_support.catalog_inventory inventory) ;;
    preview|seal)
        add_runtime_secret data_aes_key
        add_runtime_secret data_hmac_key
        command=(-m scripts_support.catalog_inventory "$2")
        if [[ "$2" == seal ]]; then
            base=/run/sms-catalog-transfer
            [[ "$(stat -c '%u:%a:%F' "$base")" == '0:700:directory' ]]
            for item in catalog_source catalog_batch; do
                [[ "$(stat -c '%u:%a:%h:%F' "$base/$item")" == '10001:400:1:regular file' ]]
                mounts+=(--mount "type=bind,src=$base/$item,dst=/run/secrets/$item,readonly")
            done
            [[ "$(stat -c '%u:%a:%F' "$base/out")" == '10001:700:directory' ]]
            mounts+=(--mount "type=bind,src=$base/out,dst=/transfer")
        fi ;;
    *) exit 2 ;;
esac
exec docker run --rm -i --pull=never --network=sms-platform_default \
    --read-only --user=10001:10001 --cap-drop=ALL --security-opt=no-new-privileges \
    --memory=256m --cpus=0.5 --pids-limit=32 --log-driver=none --ulimit core=0 \
    "${mounts[@]}" --entrypoint /app/.venv/bin/python "$1" -B "${command[@]}"
