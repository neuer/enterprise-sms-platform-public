from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).parents[2]


def test_approval_threshold_snapshot_has_canonical_schema_defaults() -> None:
    schema = (ROOT / "schema.sql").read_text(encoding="utf-8")

    assert "trigger_threshold INTEGER" in schema
    assert "trigger_threshold_source" in schema
    assert "DEFAULT 'legacy_unknown'" in schema


def test_openapi_exposes_qingluan_runtime_and_approval_facts() -> None:
    document = yaml.safe_load((ROOT / "openapi.yaml").read_text(encoding="utf-8"))
    schemas = document["components"]["schemas"]

    dashboard = schemas["DashboardModel"]
    assert "ui_policy" not in dashboard["properties"]
    assert dashboard["properties"]["operations"]["anyOf"][0]["$ref"].endswith(
        "/DashboardOperationsModel"
    )
    assert "channel_monitor" in set(
        schemas["DashboardOperationsModel"]["required"]
    )
    approval = schemas["ApprovalListItem"]
    assert {
        "segments",
        "estimated_segments",
        "scheduled_at",
        "trigger_threshold",
        "trigger_threshold_source",
    } <= set(approval["required"])
    threshold_types = approval["properties"]["trigger_threshold"]["anyOf"]
    assert {item["type"] for item in threshold_types} == {"integer", "null"}
