"""二次认证、认证源管理与系统参数路由的 OpenAPI 契约一致性测试。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI

from app.main import create_app
from app.settings import Settings

ROOT = Path(__file__).resolve().parents[2]
SPEC_PATH = ROOT / "openapi.yaml"
CHECKER_PATH = ROOT / "scripts" / "check_contract.py"


def _dev_app() -> FastAPI:
    settings = Settings(
        environment="development",
        debug=True,
        vendor_mock=True,
        auth_mock=True,
    )
    return create_app(settings)


def test_openapi_spec_has_zero_diff_with_fastapi_runtime() -> None:
    env = {
        **os.environ,
        "ENVIRONMENT": "development",
        "DEBUG": "1",
        "VENDOR_MOCK": "1",
        "AUTH_MOCK": "1",
    }
    result = subprocess.run(
        [sys.executable, str(CHECKER_PATH), str(SPEC_PATH)],
        cwd=ROOT / "backend",
        env=env,
        check=False,
        text=True,
        capture_output=True,
    )

    assert result.returncode == 0, result.stderr or result.stdout


@pytest.mark.parametrize(
    ("path", "method", "expected_statuses"),
    [
        (
            "/api/v1/web/reports/export/{public_id}/step-up",
            "post",
            {"200", "400", "401", "403", "404", "423", "429", "503"},
        ),
        (
            "/api/v1/web/admin/step-up",
            "post",
            {"200", "400", "401", "403", "422", "423", "429", "503"},
        ),
        (
            "/api/v1/web/admin/auth-providers/{provider_code}/draft",
            "put",
            {"200", "400", "401", "403", "404", "409", "422", "503"},
        ),
        (
            "/api/v1/web/admin/auth-providers/{provider_code}/activate",
            "post",
            {"200", "400", "401", "403", "404", "409", "503"},
        ),
        (
            "/api/v1/web/admin/auth-providers/{provider_code}/disable",
            "post",
            {"200", "400", "401", "403", "404", "409", "503"},
        ),
        (
            "/api/v1/web/admin/auth-providers/{provider_code}/role-mappings",
            "put",
            {"200", "400", "401", "403", "404", "409", "422", "503"},
        ),
        (
            "/api/v1/web/admin/configs",
            "put",
            {"200", "400", "401", "403", "409", "422", "503"},
        ),
    ],
)
def test_step_up_and_admin_routes_declare_aligned_error_responses(
    path: str,
    method: str,
    expected_statuses: set[str],
) -> None:
    declared = yaml.safe_load(SPEC_PATH.read_text(encoding="utf-8"))
    runtime = _dev_app().openapi()

    declared_responses = set(declared["paths"][path][method]["responses"])
    runtime_responses = {
        code for code in runtime["paths"][path][method]["responses"] if code != "422"
    }
    if "422" in declared_responses:
        runtime_responses.add("422")

    assert declared_responses == expected_statuses
    assert runtime_responses == expected_statuses
