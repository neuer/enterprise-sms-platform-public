"""D132 的兼容性哨兵。以 0003 的受保护操作、组件和对象名称为基准。"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import yaml
from check_contract import HTTP_METHODS, normalize

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "backend/tests/baselines/notify_v1.json"
LEGACY_MODULES = (
    "route_auth_contract",
    "broker_authorization",
    "outbox",
    "billing",
    "category",
    "pipeline_rules",
    "pipeline_claim_cleanup",
    "outbox_dispatch_capacity",
)


def signature(value: Any) -> str:
    """比较展开共享组件后的请求、鉴权与响应。"""
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def surface(spec: dict[str, Any]) -> dict[str, str]:
    return {
        f"{method.upper()} {path}": signature(normalize(operation, spec))
        for path, item in spec["paths"].items()
        if path.startswith("/api/v1/")
        or path in ("/livez", "/readyz", "/healthz", "/metrics")
        for method, operation in item.items()
        if method in HTTP_METHODS
    }


def snapshot(root: Path = ROOT) -> dict[str, Any]:
    """只读取契约与代码，不读取运行时配置。"""
    spec = yaml.safe_load((root / "openapi.yaml").read_text())
    sql = (root / "schema.sql").read_text()
    tables = {
        name: signature(body)
        for name, body in re.findall(
            r"^CREATE TABLE(?: IF NOT EXISTS)? (\w+)\s*(\(.*?^\)[^;]*;)",
            sql,
            re.M | re.S,
        )
        if name != "alembic_version" and not name.startswith("notify_")
    }
    services = re.findall(
        r"^  ([a-z][\w-]+):",
        (root / "deploy/docker-compose.yml")
        .read_text()
        .split("\nservices:\n", 1)[1]
        .split("\nvolumes:", 1)[0],
        re.M,
    )
    return {
        "operations": surface(spec),
        "auth": {
            k: signature(normalize(v, spec))
            for k, v in spec["components"]["securitySchemes"].items()
        },
        "tables": tables,
        "services": sorted(set(services)),
        "legacy_tests": {
            name: hashlib.sha256(
                (root / f"backend/tests/test_{name}.py").read_bytes()
            ).hexdigest()
            for name in LEGACY_MODULES
        },
    }


def verify(expected: dict[str, Any], current: dict[str, Any]) -> None:
    """新增 v2 或新服务可独立演进，旧合同任何偏移均须显式处理。"""
    for section in ("operations", "tables", "legacy_tests"):
        if expected[section] != current[section]:
            keys = expected[section].keys() | current[section].keys()
            drift = [
                k for k in keys if expected[section].get(k) != current[section].get(k)
            ]
            raise ValueError(f"v1 drift {section} {sorted(drift)}")
    if not set(expected["services"]) <= set(current["services"]):
        raise ValueError("v1 drift services")
    if not expected["auth"].items() <= current["auth"].items():
        raise ValueError("v1 drift auth")


if __name__ == "__main__":
    verify(json.loads(SNAPSHOT.read_text()), snapshot())
    print("D132 PASS legacy operations, auth, tables, services and tests")
