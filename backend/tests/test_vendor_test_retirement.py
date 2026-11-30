"""真实联调退役后的 schema 与 VENDOR_MOCK 运行边界合同。"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.settings import Settings

ROOT = Path(__file__).resolve().parents[2]


def test_canonical_schema_contains_no_vendor_test_relations() -> None:
    schema = (ROOT / "schema.sql").read_text(encoding="utf-8")

    assert re.search(r"\bvendor_test_\w+", schema, flags=re.IGNORECASE) is None


@pytest.mark.parametrize("environment", ["development", "test"])
def test_non_production_requires_vendor_mock(environment: str) -> None:
    with pytest.raises(ValueError, match="VENDOR_MOCK=1"):
        Settings(
            _env_file=None,
            environment=environment,  # type: ignore[arg-type]
            debug=True,
            auth_mock=True,
            vendor_mock=False,
        )


def test_production_forbids_vendor_mock() -> None:
    with pytest.raises(ValueError, match="VENDOR_MOCK=0"):
        Settings(
            _env_file=None,
            environment="production",
            debug=False,
            auth_mock=False,
            vendor_mock=True,
        )
