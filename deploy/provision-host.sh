#!/usr/bin/env bash
# 原生声明式宿主基线编排薄壳入口（零第三方依赖，固定委托 Python 3.12 标准库编排器）。
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
exec python3 "${SCRIPT_DIR}/scripts/provision_host_baseline.py" "$@"
