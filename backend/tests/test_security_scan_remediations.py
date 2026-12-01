from __future__ import annotations

import base64
import importlib.util
import json
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest

import app.core.runtime_resources as runtime_resources
from app.core.apikey import ApiAppContext
from app.core.auth.accounts import ApplicationPrincipal
from app.services.batch_query import BatchAccessScope
from app.services.category import policy_for_category
from app.services.crypto import CryptoService, EncryptionContext
from app.services.export_file import ExportFileCodec
from app.services.housekeeping import LifecyclePolicy
from app.services.housekeeping_repository import SqlHousekeepingRepository
from app.services.idempotency import IdempotencyScope
from app.services.idempotency_lifecycle import IDEMPOTENCY_LIVE_SQL
from app.services.pipeline import PipelineConfig, SendPipeline, SendRequest
from app.services.pipeline_repository import SqlTemplateRenderer
from app.services.resend import (
    EncryptedFailedPhone,
    ResendRepository,
    ResendService,
    ResendSource,
)
from app.services.scheduling_repository import SqlSchedulingRepository
from app.settings import Settings
from tests.support.fake_db import FakeConnection, FakeEngine, FakeResult
from tests.test_send_pipeline import FakeUsageLedger

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = ROOT / "schema.sql"
MAILER = ROOT / "deploy" / "scripts" / "send_security_daily_report_resend.py"
LEASE_ID = UUID("20000000-0000-4000-8000-000000000099")


def _crypto(byte: bytes = b"k") -> CryptoService:
    encoded = base64.b64encode(byte * 32).decode()
    return CryptoService.from_secret_values(encoded, encoded)


def _mailer_module() -> ModuleType:
    scripts = str(MAILER.parent)
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    spec = importlib.util.spec_from_file_location("security_scan_mailer", MAILER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _fingerprint_pipeline(crypto: CryptoService) -> SendPipeline:
    return SendPipeline(
        usage_ledger=FakeUsageLedger(),
        store=object(),  # type: ignore[arg-type]
        idempotency=object(),  # type: ignore[arg-type]
        crypto=crypto,
        publisher=object(),  # type: ignore[arg-type]
        config=PipelineConfig(),
    )


def test_idempotency_fingerprint_is_versioned_and_keyed() -> None:
    service = _crypto()
    canonical = b'{"content":"OTP 123456","mobiles":["13800138000"]}'

    digest = service.idempotency_fingerprint(canonical, key_version=1)

    assert digest != __import__("hashlib").sha256(canonical).hexdigest()
    assert len(digest) == 64
    with pytest.raises(ValueError, match="unknown key version"):
        service.idempotency_fingerprint(canonical, key_version=2)


def test_idempotency_fingerprint_survives_rotation_and_distinguishes_equal_masks() -> None:
    first = base64.b64encode(b"1" * 32).decode()
    second = base64.b64encode(b"2" * 32).decode()
    ring = json.dumps(
        {"active_version": 2, "keys": {"1": first, "2": second}}
    )
    crypto = CryptoService.from_secret_values(ring, ring)
    pipeline = _fingerprint_pipeline(crypto)
    app = ApiAppContext(7, "app", "平台部", frozenset({"notice"}))
    policy = policy_for_category("notice", app.allowed_categories)
    # 两个号码脱敏后同为 138****8000，指纹仍须区分。
    first_request = SendRequest("notice", ("13800008000",), content="通知")
    second_request = SendRequest("notice", ("13811118000",), content="通知")

    first_digest = pipeline._request_hash(
        first_request, app, policy, key_version=1
    )
    assert first_digest == pipeline._request_hash(
        first_request, app, policy, key_version=1
    )
    assert first_digest != pipeline._request_hash(
        second_request, app, policy, key_version=1
    )


@pytest.mark.asyncio
async def test_template_renderer_keeps_compatible_signature_but_uses_global_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    crypto = _crypto(b"t")
    content_enc = crypto.encrypt_bound_packed_text(
        "尊敬的{1}，通知已送达",
        EncryptionContext(
            domain="sms-template-content",
            table="sms_template",
            column="content_enc",
            object_id="42",
        ),
    )
    row = {"content_enc": content_enc, "var_specs": [{"pos": 1, "max_len": 10}]}

    mock_conn = FakeConnection([FakeResult(row=row)])
    mock_renderer = SqlTemplateRenderer(
        settings=cast(Settings, SimpleNamespace(vendor_mock=True)),
        crypto=crypto,
    )
    monkeypatch.setattr(mock_renderer, "_engine", lambda: FakeEngine(mock_conn))
    rendered_mock = await mock_renderer.render(42, ["张三"], dept="市场部")
    assert rendered_mock == "尊敬的张三，通知已送达"
    mock_sql, mock_params = mock_conn.calls[0]
    assert mock_params == {"template_id": 42}
    assert "dept" not in mock_sql
    assert "vendor_state='approved'" in mock_sql
    assert "vendor_template_id ~" not in mock_sql

    prod_conn = FakeConnection([FakeResult(row=row)])
    prod_renderer = SqlTemplateRenderer(
        settings=cast(Settings, SimpleNamespace(vendor_mock=False)),
        crypto=crypto,
    )
    monkeypatch.setattr(prod_renderer, "_engine", lambda: FakeEngine(prod_conn))
    rendered_prod = await prod_renderer.render(42, ["李四"], dept="技术部")
    assert rendered_prod == "尊敬的李四，通知已送达"
    prod_sql, prod_params = prod_conn.calls[0]
    assert prod_params == {"template_id": 42}
    assert "dept" not in prod_sql
    assert "vendor_template_id ~ '^[1-9][0-9]{0,9}$'" in prod_sql
    assert "2147483647" in prod_sql


@pytest.mark.asyncio
async def test_resend_uses_stable_cross_actor_action_scope() -> None:
    crypto = _crypto(b"r")
    protected = crypto.protect_phone("13800138000")
    content = crypto.encrypt_bound_packed_text(
        "通知",
        EncryptionContext(
            domain="sms-content",
            table="sms_batch",
            column="send_content_enc",
            object_id="original-1",
        ),
    )

    class Repository:
        async def load(self, batch_no: str, _scope: BatchAccessScope) -> ResendSource:
            assert batch_no == "original-1"
            return ResendSource(
                batch_no="original-1",
                dept="平台部",
                category="notice",
                channel="api",
                send_content_enc=content,
                sign_name=None,
                consent_confirmed=False,
                is_test=False,
                failed_phones=(
                    EncryptedFailedPhone(
                        protected.phone_enc,
                        protected.phone_hmac,
                        protected.key_version,
                    ),
                ),
            )

    request = await ResendService(
        cast(ResendRepository, Repository()), crypto
    ).build_request(
        "original-1", BatchAccessScope(app_id=7), actor=ApplicationPrincipal(7, "app", "平台部")
    )

    assert request.biz_id == "failed-recipients-v1"
    assert IdempotencyScope("resend", "original-1").key == "resend:original-1"
    pipeline = _fingerprint_pipeline(crypto)
    app = ApiAppContext(7, "app", "平台部", frozenset({"notice"}))
    assert pipeline._idempotency_scope(request, app) == IdempotencyScope(
        "resend", "original-1"
    )
    schema = SCHEMA.read_text(encoding="utf-8")
    assert "CREATE TABLE sms_resend_action" in schema
    assert "source_batch_id BIGINT PRIMARY KEY" in schema


@pytest.mark.asyncio
async def test_live_sms_keeps_idempotency_fact_past_nominal_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 真状态矩阵由临时 PostgreSQL 回归验证；仅显式安全终态可以退役。
    assert "b.status NOT IN ('completed','rejected','expired','cancelled')" in IDEMPOTENCY_LIVE_SQL

    cutoff = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
    housekeeping_conn = FakeConnection(
        [
            FakeResult(),
            FakeResult(),
            FakeResult(rows=[{"id": 12}, {"id": 15}]),
            FakeResult(),
            FakeResult(rows=[{"id": 12}, {"id": 15}]),
        ]
    )
    housekeeping_repo = SqlHousekeepingRepository(settings=cast(Settings, SimpleNamespace()))
    monkeypatch.setattr(housekeeping_repo, "_engine", lambda: FakeEngine(housekeeping_conn))
    page = await housekeeping_repo.cleanup_page(
        "idempotency",
        LifecyclePolicy(90, 90, 30, 90, 30),
        cutoff=cutoff,
        cursor=(10,),
        limit=50,
    )
    assert page.affected == 2
    assert page.cursor == (15,)
    assert page.counts.idempotency == 2
    select_sql, select_params = housekeeping_conn.calls[2]
    assert IDEMPOTENCY_LIVE_SQL in select_sql
    assert "FOR UPDATE OF b SKIP LOCKED" in select_sql
    assert "i.expires_at<=CAST(:cutoff AS timestamptz)" in select_sql
    assert select_params == {"cutoff": cutoff, "after_id": 10, "limit": 50}
    claim_sql, claim_params = housekeeping_conn.calls[3]
    assert "UPDATE idempotency_claim" in claim_sql
    assert claim_params == {"ids": [12, 15]}
    delete_sql, delete_params = housekeeping_conn.calls[4]
    assert IDEMPOTENCY_LIVE_SQL in delete_sql
    assert "i.expires_at<=CAST(:cutoff AS timestamptz)" in delete_sql
    assert delete_params == {"ids": [12, 15], "cutoff": cutoff}

    scheduled_at = datetime.now(UTC) + timedelta(days=2)
    sched_conn = FakeConnection(
        [
            FakeResult(
                row={
                    "id": 88,
                    "channel": "api",
                    "category": "notice",
                    "had_approval": False,
                }
            ),
            FakeResult(),
            FakeResult(),
            FakeResult(),
        ]
    )
    sched_repo = SqlSchedulingRepository(settings=cast(Settings, SimpleNamespace()))
    monkeypatch.setattr(sched_repo, "_engine", lambda: FakeEngine(sched_conn))
    rescheduled = await sched_repo.reschedule(
        "batch-001",
        BatchAccessScope(app_id=7),
        scheduled_at,
        approval_expire_hours=24,
    )
    assert rescheduled is True
    idem_sql, idem_params = sched_conn.calls[2]
    assert "UPDATE idempotency_record" in idem_sql
    assert "GREATEST" in idem_sql
    assert "CAST(:scheduled_at AS timestamptz) + interval '7 days'" in idem_sql
    assert idem_params == {"id": 88, "scheduled_at": scheduled_at}


def test_callback_role_cannot_read_encrypted_sms_body() -> None:
    schema = SCHEMA.read_text(encoding="utf-8")
    callback_grants = schema.split(
        "-- 回调 worker 的横向影响限制", maxsplit=1
    )[1].split("-- 导出 API/worker", maxsplit=1)[0]

    assert "GRANT SELECT (" in callback_grants
    assert "ON sms_batch TO sms_callback" in callback_grants
    assert "send_content_enc" not in callback_grants


@pytest.mark.asyncio
async def test_runtime_sqlalchemy_engine_hides_bound_parameters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[tuple[object, dict[str, Any]]] = []
    probe_url = "postgresql+asyncpg://probe.invalid/sms_param_redaction"

    def fake_create_async_engine(url: object, **kwargs: Any) -> FakeEngine:
        captured.append((url, kwargs))
        return FakeEngine()

    monkeypatch.setattr(runtime_resources, "create_async_engine", fake_create_async_engine)
    managed: runtime_resources.ManagedAsyncEngine | None = None
    try:
        managed = runtime_resources.database_engine(probe_url, component="api")
        reused = runtime_resources.database_engine(probe_url, component="api")
        assert reused is managed
    finally:
        with runtime_resources._RESOURCE_LOCK:
            runtime_resources._DATABASE_ENGINES.pop(("api", probe_url), None)
        if managed is not None:
            await managed.close()

    assert len(captured) == 1
    created_url, kwargs = captured[0]
    budget = runtime_resources._BUDGETS["api"]
    assert created_url == probe_url
    assert kwargs["hide_parameters"] is True
    assert kwargs["pool_pre_ping"] is True
    assert kwargs["pool_timeout"] == budget.pool_timeout_seconds
    assert kwargs["connect_args"] == {
        "timeout": budget.connect_timeout_seconds,
        "server_settings": {
            "application_name": "sms-api",
            "statement_timeout": str(budget.statement_timeout_ms),
            "search_path": "pg_catalog,public",
        },
    }


def test_mailer_rejects_request_bound_to_stale_configuration(tmp_path: Path) -> None:
    module = _mailer_module()
    config_file = tmp_path / "resend.json"
    config_file.write_text(
        json.dumps(
            {
                "api_key": "re_test_value",
                "recipients": ["security@example.com"],
                "config_version": 2,
            }
        ),
        encoding="utf-8",
    )
    configuration = module.read_mailer_configuration(config_file)

    assert configuration.config_version == 2
    assert "config_version" in module.ControlRequest.__dataclass_fields__

    control_dir = tmp_path / "control"
    request_dir = control_dir / "requests"
    request_dir.mkdir(parents=True)
    payload = json.loads(
        (ROOT / "deploy/templates/security_daily_report.sample.json").read_text(
            encoding="utf-8"
        )
    )
    request_path = request_dir / "request.json"
    request_path.write_text(
        json.dumps(
            {
                "request_id": "20000000-0000-4000-8000-000000000001",
                "report_date": payload["report_date"],
                "action": "send",
                "config_version": 1,
                "payload": payload,
            }
        ),
        encoding="utf-8",
    )

    class NoNetwork:
        calls = 0

        def post(self, **_values: object) -> tuple[int, bytes]:
            self.calls += 1
            return 200, b'{"id":"unexpected"}'

    transport = NoNetwork()
    state = module.process_control_request(
        request_path,
        control_dir=control_dir,
        config_file=config_file,
        transport=transport,
    )

    assert state == "failed"
    assert transport.calls == 0


@pytest.mark.asyncio
async def test_export_verifies_terminal_frame_before_first_plaintext(
    tmp_path: Path,
) -> None:
    codec = ExportFileCodec(_crypto(b"e"), tmp_path, frame_size=32)

    async def rows() -> AsyncIterator[tuple[str, ...]]:
        yield ("13800138000", "通知")
        yield ("13900139000", "第二条通知")

    path = await codec.write_csv(9, LEASE_ID, ("phone", "content"), rows())
    path.write_bytes(path.read_bytes()[:-3])

    stream = codec.iter_decrypted(path)
    with pytest.raises(ValueError, match="truncated"):
        next(stream)
