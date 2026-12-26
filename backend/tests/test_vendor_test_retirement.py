"""真实联调退役后的 schema 与 VENDOR_MOCK 运行边界合同。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from app.settings import Settings

ROOT = Path(__file__).resolve().parents[2]


def test_canonical_schema_contains_no_vendor_test_relations() -> None:
    schema = (ROOT / "schema.sql").read_text(encoding="utf-8")

    assert re.search(r"\bvendor_test_\w+", schema, flags=re.IGNORECASE) is None


@pytest.mark.parametrize("environment", ["development", "test"])
def test_retired_live_test_cannot_enable_real_vendor(environment: str) -> None:
    """即使提供合法 HTTPS 地址，非生产环境仍不得使用真实厂商。"""
    options: dict[str, Any] = {
        "_env_file": None,
        "environment": environment,
        "debug": True,
        "auth_mock": True,
        "channel_mock": True,
        "vendor_base_url": "https://vendor.example.invalid",
    }
    settings = Settings(**options, vendor_mock=True)
    assert settings.vendor_mock is True
    assert not hasattr(settings, "vendor_live_test")

    with pytest.raises(ValueError, match="requires VENDOR_MOCK=1"):
        Settings(**options, vendor_mock=False)
