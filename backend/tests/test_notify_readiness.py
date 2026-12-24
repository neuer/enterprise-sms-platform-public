"""兼容切流必须识别完整单头，不得只读第一行或把配置字符串当成布尔值。"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.core import health
from app.notify import release
from app.services.runtime_policy import DEFAULTS
from app.settings import Settings
from tests.support.fake_db import FakeConnection, FakeEngine, FakeResult

NOW = datetime(2026, 12, 21, tzinfo=UTC)
STEPS = tuple((n, f"step_{n}", f"{n:064x}") for n in range(1, 52))
DIGEST = "d" * 64


def test_flags_exact_boolean_and_independent_permits() -> None:
    off = release.disabled_flags()
    assert len(off) == 10 and not any(off.values())
    assert release.access_mode(release.OLD, off, frozenset(), False) == "v1_only"
    assert release.access_mode(release.NEW, off, frozenset(), False) == "dark"
    assert (
        release.access_mode(release.NEW, {**off, "rest_v2": True}, frozenset({"rest_v2"}), False)
        == "active"
    )
    for flags in (
        off | {"new_flag": False},
        {"rest_v2": False},
        off | {"mcp": 0},
        off | {"publisher": "false"},
    ):
        with pytest.raises(ValueError):
            release.access_mode(release.NEW, flags, frozenset(), False)
    for rev, enabled, permit, production in [
        (release.OLD, ["rest_v2"], ["rest_v2"], False),
        (release.NEW, ["mcp"], [], False),
        (release.NEW, ["mcp"], ["rest_v2"], False),
        (release.NEW, ["rest_v2"], ["rest_v2"], True),
        (release.NEW, ["paid_fallback"], ["paid_fallback"], False),
        (release.NEW, list(off), list(off), False),
        ("0004", [], [], False),
    ]:
        with pytest.raises(ValueError):
            release.access_mode(
                rev, off | dict.fromkeys(enabled, True), frozenset(permit), production
            )


def test_invalid_flag_settings_stop_startup() -> None:
    opts = dict(environment="test", debug=True, vendor_mock=True, auth_mock=True)
    assert Settings(_env_file=None, **opts).notify_flags == release.disabled_flags()
    for change in ({"rest_v2": True}, {"channel": 0}, {"approval": "false"}, {"invalid": False}):
        with pytest.raises(ValueError):
            Settings(_env_file=None, **opts, notify_flags=release.disabled_flags() | change)
    with pytest.raises(ValueError):
        Settings(_env_file=None, **opts, notify_flags={})


def fixture(monkeypatch, count, head, *, steps=STEPS, catalog=DIGEST, live=False):
    """模拟健康探针的精确 SQL 序列，旧头时额外访问新表会用尽结果。"""
    results = [FakeResult(row={"cnt": count, "rev": head})]
    if head == release.NEW:
        results.append(
            FakeResult(rows=[dict(step_no=n, step_name=s, ddl_sha256=h) for n, s, h in steps])
        )
    results += [
        FakeResult(rows=[dict(key=k, value=v) for k, v in DEFAULTS.items()]),
        FakeResult(
            rows=[dict(relname=n) for n in health.required_partition_names(NOW, future_months=3)]
        ),
    ]
    c = FakeConnection(results, scalar_values=([catalog, NOW] if head == release.NEW else [NOW]))
    monkeypatch.setattr(health, "database_engine", lambda *a, **kw: FakeEngine(c))
    monkeypatch.setattr(release, "load_manifest", lambda: release.Manifest(STEPS, DIGEST))
    opts = SimpleNamespace(
        database_url="test-only",
        readiness_future_months=3,
        notify_flags=release.disabled_flags() | {"rest_v2": live},
        notify_approved_flags=frozenset({"rest_v2"} if live else ()),
        is_production=False,
    )
    return c, health.DatabaseReadinessCheck(opts, migration_head=release.NEW)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "count,head",
    [
        (0, None),
        (2, release.OLD),
        (True, release.OLD),
        ("1", release.NEW),
        (1, None),
        (1, "0003"),
        (1, "0004"),
        (1, "0005_future"),
    ],
)
async def test_ambiguous_or_unrecognized_head_fails_immediately(monkeypatch, count, head) -> None:
    c, probe = fixture(monkeypatch, count, head)
    with pytest.raises(RuntimeError, match="migration"):
        await probe()
    assert c.calls == [(release.HEAD_QUERY, None)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "head,live", [(release.OLD, False), (release.NEW, False), (release.NEW, True)]
)
async def test_version_gates_sql(monkeypatch, head, live) -> None:
    c, probe = fixture(monkeypatch, 1, head, live=live)
    await probe()
    sql = "\n".join(query for query, _ in c.calls)
    assert ("notify_migration_substeps" in sql) == (head == release.NEW)
    assert ("pg_catalog.pg_constraint" in sql) == (head == release.NEW)
    assert "FROM sys_config" in sql and "pg_inherits" in sql
    assert not c.results and not c.scalar_values


@pytest.mark.asyncio
async def test_partial_installation_or_drift_never_routes(monkeypatch) -> None:
    for steps, sha in [
        (STEPS[:-1], DIGEST),
        (STEPS + STEPS[:1], DIGEST),
        (STEPS[1:] + STEPS[:1], DIGEST),
        (STEPS, "0" * 64),
    ]:
        _, probe = fixture(monkeypatch, 1, release.NEW, steps=steps, catalog=sha)
        with pytest.raises(RuntimeError, match="foundation"):
            await probe()
    c, probe = fixture(monkeypatch, 1, release.OLD, live=True)
    with pytest.raises(RuntimeError, match="release"):
        await probe()
    assert len(c.calls) == 1


def test_manifest_missing_corrupt_or_wrong_revision_is_rejected(tmp_path, monkeypatch) -> None:
    import hashlib
    import json

    monkeypatch.setattr(release, "__file__", str(tmp_path / "release.py"))
    expected = {"revision": release.NEW, "steps": STEPS, "catalog": DIGEST}
    path = tmp_path / "foundation.json"
    try:
        for blob in (
            None,
            "{",
            json.dumps(expected | {"revision": release.OLD}),
            json.dumps(expected | {"steps": STEPS[1:]}),
            json.dumps(expected | {"catalog": "wrong"}),
        ):
            release.load_manifest.cache_clear()
            if blob is not None:
                path.write_text(blob)
                monkeypatch.setattr(
                    release, "MANIFEST_SHA", hashlib.sha256(path.read_bytes()).hexdigest()
                )
            with pytest.raises(RuntimeError, match="manifest"):
                release.load_manifest()
        path.write_text(json.dumps(expected))
        with pytest.raises(RuntimeError, match="manifest"):
            release.load_manifest()
        monkeypatch.setattr(release, "MANIFEST_SHA", hashlib.sha256(path.read_bytes()).hexdigest())
        assert release.load_manifest() == release.Manifest(STEPS, DIGEST)
    finally:
        release.load_manifest.cache_clear()
