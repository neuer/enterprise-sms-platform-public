"""51 步原子边界、受信基准、驱动重试分类与离线产物门禁。"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import replace
from importlib import import_module
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import DBAPIError

from app import settings
from app.notify.release import NEW, OLD, load_manifest
from migrations.d132 import plan, sql, steps

BACKEND = Path(__file__).resolve().parents[1]


def test_schema_is_independent_canonical_representation() -> None:
    p = plan.verified()
    assert [s.number for s in p.steps] == list(range(1, 52))
    assert Counter(link.parent for link in p.links) == {
        "app": 13,
        "user_account": 10,
        "sms_sign": 1,
        "sms_batch": 1,
    }
    schema = (BACKEND.parent / "schema.sql").read_text()
    assert schema.count(plan.BOUNDARY) == 1
    assert schema.endswith(p.schema())
    assert load_manifest().catalog == p.steps[-1].catalog
    assert len(set(s.catalog for s in p.steps)) == 51


@pytest.mark.parametrize("number", range(1, 52))
def test_checked_transaction(number: int) -> None:
    p = plan.verified()
    s = p.steps[number - 1]
    start, lock, statement, body, end = sql.transaction(p, s)
    assert start == "BEGIN" and end == "COMMIT"
    assert (lock, statement) == (
        "SET LOCAL lock_timeout='200ms'",
        "SET LOCAL statement_timeout='3s'",
    )
    assert body.index("pg_advisory_xact_lock") < body.index("to_regclass")
    assert (
        body.index("substep drift") < body.index("catalog drift at") < body.index("IF progress>=")
    )
    assert body.index("IF progress>=") < body.index("EXECUTE $d132_ddl$") < body.index(s.receipt)
    assert s.catalog in body and "alembic_version SET" not in body
    with pytest.raises(RuntimeError, match="untrusted"):
        sql.checked_sql(p, replace(s, ddl="SELECT 1"))


def test_no_empty_or_forged_baseline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    copy = tmp_path / "forged.json"
    payload = json.loads(plan.BASELINE.read_bytes())
    payload["catalog"] = "0" * 64
    copy.write_text(json.dumps(payload))
    monkeypatch.setattr(plan, "BASELINE", copy)
    with pytest.raises(RuntimeError, match="untrusted"):
        plan.verified()


@pytest.mark.parametrize("which", ["ddl", "fk", "step", "order"])
def test_modified_plan_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, which: str
) -> None:
    for source in plan.ROOT.glob("0?_*.sql"):
        (tmp_path / source.name).write_bytes(source.read_bytes())
    items = json.loads((plan.ROOT / "fk_plan.json").read_bytes())
    if which == "ddl":
        with (tmp_path / "01_tables.sql").open("a") as f:
            f.write("SELECT 1;")
    elif which == "fk":
        items[0]["sql"] = items[0]["sql"].replace("RESTRICT", "CASCADE")
    elif which == "step":
        items[0]["step"] = 5
    else:
        items[25]["column"] = "unknown"
    (tmp_path / "fk_plan.json").write_text(json.dumps(items))
    monkeypatch.setattr(plan, "ROOT", tmp_path)
    with pytest.raises(RuntimeError):
        plan.verified()


@pytest.mark.parametrize(
    "code,disconnected,count",
    [
        ("55P03", False, 5),
        ("55P03", True, 1),
        ("57014", False, 1),
        ("23514", False, 1),
        ("40001", False, 1),
        ("08006", True, 1),
        ("P1324", False, 1),
        ("42P07", False, 1),
    ],
)
def test_retry_only_proven_lock_failure(code: str, disconnected: bool, count: int) -> None:
    p = plan.verified()
    commands = []
    delays = []

    class Cause(Exception):
        sqlstate = code

    def execute(statement: str) -> None:
        commands.append(statement)
        if "$d132_control$" in statement:
            raise DBAPIError("step", {}, Cause(), connection_invalidated=disconnected)

    with pytest.raises(DBAPIError):
        steps.apply(execute, p, p.steps[1], delays.append)
    assert commands.count("BEGIN") == count and "COMMIT" not in commands
    assert commands.count("ROLLBACK") == (0 if disconnected else count)
    assert len(delays) == count - 1
    for delay, base in zip(delays, (250, 500, 1000, 2000), strict=False):
        assert base / 1000 <= delay <= (base + 100) / 1000


def test_offline_finalizer_is_alembic_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings,
        "get_settings",
        lambda: SimpleNamespace(database_owner_url="postgresql+asyncpg://owner@localhost/test"),
    )
    output = StringIO()
    cfg = Config(output_buffer=output)
    cfg.set_main_option("script_location", str(BACKEND / "migrations"))
    command.upgrade(cfg, OLD + ":head", sql=True)
    body = output.getvalue()
    assert body.count("BEGIN;") == body.count("COMMIT;") == 53
    assert body.count("SET LOCAL lock_timeout='5s';") == 1
    assert body.count("SET LOCAL statement_timeout='30s';") == 1
    assert body.count("SET LOCAL lock_timeout='200ms';") == 52
    assert body.count("SET LOCAL statement_timeout='3s';") == 52
    assert body.count("EXECUTE $d132_ddl$") == 51
    assert body.count("UPDATE alembic_version SET") == 1
    assert body.index("foreign key drift") < body.index("UPDATE alembic_version SET")
    revision = import_module("migrations.versions." + NEW)
    assert revision.down_revision == OLD and revision.revision == NEW
    with pytest.raises(RuntimeError, match="D132 downgrade forbidden"):
        revision.downgrade()
