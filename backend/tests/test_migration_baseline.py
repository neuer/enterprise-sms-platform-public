from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy.schema import ExecutableDDLElement

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"


def load_baseline() -> ModuleType:
    path = BACKEND / "migrations/versions/0001_schema_v16.py"
    spec = importlib.util.spec_from_file_location("baseline_revision", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_frozen_baseline_revision_preserves_original_schema() -> None:
    module = load_baseline()

    snapshot = BACKEND / "migrations/versions/0001_schema_v16.sql"
    assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == (
        "df2476a2c780c364092999cb723d694ca501759ca810415442829e48147c29a1"
    )
    assert module.revision == "0001_schema_v16"
    assert module.down_revision is None
    assert module.branch_labels is None
    assert module.depends_on is None


def test_first_migration_executes_lossless_schema_slices(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_baseline()
    executed: list[object] = []
    monkeypatch.setattr(module.op, "execute", executed.append)

    module.upgrade()

    assert len(executed) > 1
    assert all(isinstance(statement, ExecutableDDLElement) for statement in executed)
    assert "".join(str(statement) for statement in executed) == (
        BACKEND / "migrations/versions/0001_schema_v16.sql"
    ).read_text(encoding="utf-8")
    assert module.down_revision is None


def test_baseline_prefers_frozen_snapshot_and_blocks_unfrozen_post_baseline_revision(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    module = load_baseline()
    fake_versions = tmp_path / "backend" / "migrations" / "versions"
    fake_versions.mkdir(parents=True)
    fake_rev = fake_versions / "0001_schema_v16.py"
    fake_rev.write_text("# stub\n", encoding="utf-8")
    (tmp_path / "schema.sql").write_text("SELECT 1;\n", encoding="utf-8")
    monkeypatch.setattr(module, "__file__", str(fake_rev))

    assert module._read_schema() == "SELECT 1;\n"

    # Adding 0002 without freezing 0001_schema_v16.sql fails closed immediately.
    (fake_versions / "0002_next.py").write_text("# next\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="frozen 0001_schema_v16.sql snapshot is required"):
        module._read_schema()

    # Once 0001_schema_v16.sql is frozen, 0001 reads the frozen baseline instead of live schema.sql.
    (fake_versions / "0001_schema_v16.sql").write_text("SELECT 'frozen';\n", encoding="utf-8")
    assert module._read_schema() == "SELECT 'frozen';\n"


def test_schema_splitter_ignores_semicolons_in_literals_and_comments() -> None:
    module = load_baseline()
    sql = (
        "SELECT ';'; -- keep ;\n"
        '/* block /* nested ; */ ; */ SELECT ";";\n'
        "DO $guard$ BEGIN PERFORM 1; END $guard$;\n"
    )

    statements = module.split_sql_statements(sql)

    assert len(statements) == 3
    assert "".join(statements) == sql


def test_schema_splitter_rejects_unterminated_constructs() -> None:
    module = load_baseline()

    with pytest.raises(RuntimeError, match="unterminated SQL construct"):
        module.split_sql_statements("SELECT 'unterminated;")


def test_baseline_downgrade_refuses_destructive_rollback() -> None:
    module = load_baseline()

    with pytest.raises(RuntimeError, match="baseline downgrade is intentionally disabled"):
        module.downgrade()


def test_container_includes_alembic_assets_and_canonical_schema() -> None:
    dockerfile = (BACKEND / "Dockerfile").read_text(encoding="utf-8")

    assert "COPY backend/alembic.ini" in dockerfile
    assert "COPY backend/migrations" in dockerfile
    assert "COPY schema.sql" in dockerfile


def test_migration_checker_explicitly_uses_mock_vendor_mode() -> None:
    checker = (BACKEND / "scripts_support/check_migration.py").read_text(encoding="utf-8")

    assert '"DEBUG": "1"' in checker
    assert '"AUTH_MOCK": "1"' in checker
    assert '"VENDOR_MOCK": "1"' in checker
    assert '"DATA_AES_KEY_FILE": str(DATA_AES_SECRET)' in checker
    assert '"DATA_HMAC_KEY_FILE": str(DATA_HMAC_SECRET)' in checker
