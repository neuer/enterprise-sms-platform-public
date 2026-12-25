"""二次认证、认证源管理与系统参数路由的 OpenAPI 契约一致性测试。"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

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
        channel_mock=True,
        auth_mock=True,
    )
    return create_app(settings)


def test_openapi_spec_has_zero_diff_with_fastapi_runtime() -> None:
    env = {
        **os.environ,
        "ENVIRONMENT": "development",
        "DEBUG": "1",
        "VENDOR_MOCK": "1",
        "CHANNEL_MOCK": "1",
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


ResponseCodes = Mapping[tuple[str, str], frozenset[str]]


_DEFAULT_VALIDATION_ERROR = {
    "description": "Validation Error",
    "content": {
        "application/json": {"schema": {"$ref": "#/components/schemas/HTTPValidationError"}}
    },
}


def _response_codes(document: dict[str, Any], *, runtime: bool) -> ResponseCodes:
    """只保留只读状态码。框架自动生成的校验响应不能替代显式的业务 422。"""
    index: dict[tuple[str, str], frozenset[str]] = {}
    for path, methods in document["paths"].items():
        for method, operation in methods.items():
            if not isinstance(operation, dict) or "responses" not in operation:
                continue
            responses = operation["responses"]
            codes = frozenset(responses)
            if runtime and responses.get("422") == _DEFAULT_VALIDATION_ERROR:
                codes = codes.difference({"422"})
            index[path, method] = codes
    return MappingProxyType(index)


@pytest.fixture(scope="module")
def declared_codes() -> ResponseCodes:
    document = yaml.safe_load(SPEC_PATH.read_text(encoding="utf-8"))
    return _response_codes(document, runtime=False)


@pytest.fixture(scope="module")
def runtime_codes() -> ResponseCodes:
    return _response_codes(_dev_app().openapi(), runtime=True)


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
    declared_codes: ResponseCodes,
    runtime_codes: ResponseCodes,
) -> None:
    assert declared_codes[path, method] == expected_statuses
    assert runtime_codes[path, method] == expected_statuses
