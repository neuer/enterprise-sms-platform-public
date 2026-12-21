"""D132 原始附录只能作为可追踪输入，禁止放宽新代码的运行时测试。"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from app.notify.plan import PLAN_FIELDS, decode, encode, plan_digest, require_mode

ROOT = Path(__file__).resolve().parents[2] / "docs/d132/original"


def validate_manifest(files: dict[str, bytes]) -> None:
    hashes = {p: h for h, p in (x.split() for x in (ROOT / "SHA256SUMS").read_text().splitlines())}
    if (
        len(hashes) != 26
        or {p: hashlib.sha256(data).hexdigest() for p, data in files.items()} != hashes
    ):
        raise ValueError("D132 contract drift")


def test_frozen_contracts_and_sql_inventory() -> None:
    files = {
        str(p.relative_to(ROOT)): p.read_bytes()
        for p in ROOT.rglob("*")
        if p.is_file() and p.name != "SHA256SUMS" and "__pycache__" not in p.parts
    }
    validate_manifest(files)
    tools = json.loads(files["mcp/tools.json"])
    assert len(tools) == 5 and all(
        {"inputSchema", "outputSchema"} <= tool.keys() for tool in tools.values()
    )
    sql = "\n".join(f.read_text() for f in sorted((ROOT / "db").glob("*.sql")))
    assert len(re.findall(r"CREATE TABLE public\.", sql)) == 33
    assert len(re.findall(r"CREATE FUNCTION public\.", sql)) == 25
    assert sql.count("SECURITY DEFINER") == 20
    assert "v_bridged_sms_batches" in sql and "security_barrier" in sql
    assert all(k in files for k in ("contracts/dispatch.sql", "contracts/callback_dispatch.sql"))
    fk = json.loads(files["db/fk_plan.json"])
    assert [v["step"] for v in fk] == list(range(2, 52))
    for add, validate in zip(fk[:25], fk[25:], strict=True):
        assert add["name"] == validate["name"]
        assert not add["validate"] and validate["validate"]
    for key in ("mcp/tools.json", "db/fk_plan.json"):
        changed = files.copy()
        changed[key] = changed[key][:-1]
        with pytest.raises(ValueError, match="contract drift"):
            validate_manifest(changed)


@pytest.mark.parametrize(
    "bad",
    [
        b'{"a":1,"a":2}',
        '{"é":1,"e\\u0301":1}'.encode(),
        b"1.0",
        b"1e5",
        b"NaN",
        b'{"key":"\\udc00"}',
        b"9007199254740992",
        b"-9007199254740992",
        36 * b"[" + 36 * b"]",
        b" " * 65537,
    ],
)
def test_reject_ambiguous_plan_material(bad: bytes) -> None:
    with pytest.raises(ValueError):
        decode(bad)


def test_nfc_utf16_canonical_plan_and_authority_boundary() -> None:
    assert encode({"\ue000": 10, "😀": "e\u0301"}) == '{"😀":"é","\ue000":10}'.encode()
    plan = json.loads((ROOT / "contracts/plan.example.json").read_text())
    assert set(plan) == PLAN_FIELDS and len(PLAN_FIELDS) == 25
    assert plan_digest(plan) == plan_digest(dict(reversed(list(plan.items()))))
    assert plan_digest(plan) != plan_digest({**plan, "allow_sms": False})
    for changed in ({**plan, "v": True}, {**plan, "extra": 0}, {**plan, "aud": "v1"}):
        with pytest.raises(ValueError):
            plan_digest(changed)
    for kind, copilot in [("ai_agent", False), ("standard_service", True)]:
        with pytest.raises(ValueError, match="signature"):
            require_mode(kind, copilot, "service_direct")
        require_mode(kind, copilot, "host_intent_token")
    require_mode("standard_service", False, "service_direct")
    with pytest.raises(ValueError):
        require_mode("api_key", False, "host_intent_token")
