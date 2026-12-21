"""同一套检查必须同时覆盖新旧域，并对确定的反例失败。"""

from __future__ import annotations

import importlib
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))


def test_v2_route_cannot_disappear_or_drift() -> None:
    checker = importlib.import_module("check_contract")
    path = "/api/v2/notify/messages"
    expected = {"paths": {path: {"post": {"security": [{"V2Key": []}]}}}}
    empty = {"paths": {}}
    assert checker.compare_documents(expected, empty)[0] == [(path, "post")]
    assert checker.compare_documents(empty, expected)[1] == [(path, "post")]
    assert checker.compare_documents(expected, {"paths": {path: {"post": {}}}})[2]
    assert checker.operations({"paths": {"/api/v20/unused": {"get": {}}}}) == {}


@pytest.mark.parametrize("prefix", ["", "public.", '"public".'])
def test_phone_columns_with_schema_prefix(prefix: str) -> None:
    domains = importlib.import_module("check_invariants_domains")
    ddl = f"CREATE TABLE {prefix}notify_sms_slot (phone_enc INT, phone_hmac INT, key_version INT);"
    assert domains.phone_table_errors(ddl)
    assert not domains.phone_table_errors(
        ddl.replace("key_version", "phone_mask TEXT, key_version")
    )
    assert not domains.phone_table_errors("CREATE TABLE public.notify_other (enc_key_version INT);")


def test_transport_exceptions_and_change_classification() -> None:
    domains = importlib.import_module("check_invariants_domains")
    classifier = importlib.import_module("classify_ci_changes")
    for p in ["backend/app/notify/handler.py", "backend/app/channels/transport.py"]:
        c = classifier.classify_paths([p])
        assert c.backend and c.g2 and c.security
    for stmt in ["import httpx", "from httpx import AsyncClient", "import sys, httpx as client"]:
        assert domains.invalid_http_import(Path("backend/app/notify/notifier.py"), stmt)
        assert not domains.invalid_http_import(Path("backend/app/channels/transport.py"), stmt)
    assert domains.invalid_http_import(
        Path("backend/app/channels/other.py"), "import urllib.request"
    )


def test_contract_check_rejects_missing_yaml() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-IS",
            str(ROOT / "scripts/check_contract.py"),
            str(ROOT / "openapi.yaml"),
        ],
        capture_output=True,
        check=False,
    )
    assert proc.returncode != 0 and b"yaml" in proc.stderr


def test_vendor_form_cannot_be_persisted_as_platform_template() -> None:
    from app.services.template import TemplateParamMismatch, VarSpec, to_vendor_template

    with pytest.raises(TemplateParamMismatch):
        to_vendor_template("notice {s12}", [VarSpec(pos=1, max_len=12)])


def test_g2_scope_rejects_live_flags_and_existing_volume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    g2 = importlib.import_module("g2_scope")
    run = "isolated-fixture"
    env = dict(
        COMPOSE_PROJECT_NAME="test-scope",
        G2_DISPOSABLE_RUN=run,
        ENVIRONMENT="development",
        AUTH_MOCK="1",
        DEBUG="1",
        VENDOR_MOCK="1",
        CHANNEL_MOCK="1",
        SMS_DEV_ISOLATE="true",
        WEB_BIND_IP="127.0.0.1",
        SMS_INGRESS_SUBNET="172.27.3.0/24",
        SMS_WEB_INGRESS_IPV4="172.27.3.2",
        SMS_API_INGRESS_IPV4="172.27.3.3",
        API_PORT="12801",
        WEB_PORT="12802",
        MOCK_VENDOR_PORT="12803",
        SMS_RUNTIME_ROOT=str(tmp_path / run / "runtime"),
    )
    for k in ("api", "web", "postgres", "redis"):
        env[f"SMS_{k.upper()}_IMAGE"] = f"test-scope-{k}:local"
    assert g2.check_environment(env) == ("test-scope", run)
    for change in [
        {"CHANNEL_MOCK": "0"},
        {"WEB_PORT": "12801"},
        {"SMS_RUNTIME_ROOT": "/tmp"},
        {"SMS_API_IMAGE": "shared"},
        {"SMS_WEB_INGRESS_IPV4": "172.27.7.1"},
    ]:
        with pytest.raises(ValueError):
            g2.check_environment({**env, **change})

    def docker(args: list[str], text: bool) -> str:
        assert text
        if args[2] == "inspect":
            return "not-this-run"
        return "test_volume" if args[1] == "volume" else ""

    monkeypatch.setattr(subprocess, "check_output", docker)
    with pytest.raises(ValueError, match="existing volume"):
        g2.verify("before", env)
    with pytest.raises(ValueError, match="unowned volume"):
        g2.verify("after", env)
