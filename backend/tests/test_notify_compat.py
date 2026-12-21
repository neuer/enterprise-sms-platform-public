"""冻结首次接入前可验证的 v1 表面，禁止以修改预期绕过旧合同。"""

import copy
import json
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "deploy/scripts"))

import qingluan_baseline as baseline  # noqa: E402
from secret_primitives import CANONICAL_SLOTS  # noqa: E402


def test_v1_compatibility_and_referenced_types() -> None:
    expected = json.loads(baseline.SNAPSHOT.read_text())
    current = baseline.snapshot()
    baseline.verify(expected, current)
    assert len(expected["slots"]) == 26
    assert set(expected["slots"]) <= CANONICAL_SLOTS
    assert len(current["tables"]) == 74
    assert len(expected["services"]) == 15
    ops = current["operations"]
    api = [op.split(" ")[1] for op in ops if " /api/v1/" in op]
    assert len(api) == 98 and len(set(api)) == 85
    assert sum(p.startswith("/api/v1/messages/") for p in api) == 8
    assert len(ops) - len(api) == 4
    spec = yaml.safe_load((ROOT / "openapi.yaml").read_text())
    removed = copy.deepcopy(current)
    removed["operations"].pop(next(op for op in ops if op.startswith("GET /api/v1/")))
    with pytest.raises(ValueError, match="operations"):
        baseline.verify(expected, removed)
    spec["components"]["schemas"]["Error"]["properties"]["added"] = {"type": "boolean"}
    with pytest.raises(ValueError, match="operations"):
        baseline.verify(expected, {**current, "operations": baseline.surface(spec)})


@pytest.mark.parametrize(
    "route",
    [
        "/api/v1/messages/uat-send",
        "/api/v1/web/imports",
        "/api/v1/web/admin/security-daily",
        "/api/v1/web/messages/marketing",
    ],
)
def test_retired_operation_must_not_return(route: str) -> None:
    expected = json.loads(baseline.SNAPSHOT.read_text())
    changed = copy.deepcopy(expected)
    changed["operations"]["POST " + route] = "unexpected"
    with pytest.raises(ValueError, match="operations"):
        baseline.verify(expected, changed)
