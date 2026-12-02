#!/usr/bin/env bash
# 原生声明式宿主基线编排薄壳入口（零第三方依赖，固定委托 Python 3.12 标准库编排器）。
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
if [[ "$(id -u)" == 0 && -x /usr/bin/python3 ]]; then
  exec /usr/bin/env -u PYTHONHOME -u PYTHONPATH -u PYTHONSTARTUP -u PYTHONUSERBASE PYTHONNOUSERSITE=1 \
    /usr/bin/python3 -I "${SCRIPT_DIR}/scripts/provision_host_baseline.py" "$@"
fi
exec python3 -I "${SCRIPT_DIR}/scripts/provision_host_baseline.py" "$@"
