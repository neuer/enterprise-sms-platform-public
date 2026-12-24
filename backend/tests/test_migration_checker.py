from __future__ import annotations

import importlib.util
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parents[1]


def load_checker_module() -> ModuleType:
    path = BACKEND / "scripts_support/check_migration.py"
    assert path.is_file(), "迁移一致性检查器尚未实现"
    spec = importlib.util.spec_from_file_location("migration_checker", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_catalog_query_covers_required_structure_sets() -> None:
    module = load_checker_module()
    query = module.CATALOG_QUERY.lower()

    for token in (
        "information_schema.tables",
        "information_schema.columns",
        "pg_indexes",
        "pg_constraint",
        "relrowsecurity",
        "pg_policies",
    ):
        assert token in query
    assert "alembic_version" in query
    assert module.expected_head_revision() == "0004_qingluan_v2_foundation"


def test_compare_catalogs_reports_directional_difference() -> None:
    module = load_checker_module()

    module.compare_catalogs(("T|app", "C|app|id"), ("C|app|id", "T|app"))
    with pytest.raises(RuntimeError, match="only in schema.sql"):
        module.compare_catalogs(("T|app", "I|app|idx"), ("T|app",))


def test_wait_ignores_temporary_init_server_until_entrypoint_is_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_checker_module()
    log_outputs = iter(
        (
            "database system is ready to accept connections",
            "PostgreSQL init process complete; ready for start up.",
        )
    )
    calls: list[list[str]] = []

    def fake_run(command: Sequence[str], **_kwargs: object) -> SimpleNamespace:
        argv = list(command)
        calls.append(argv)
        if argv[1] == "logs":
            return SimpleNamespace(returncode=0, stdout=next(log_outputs), stderr="")
        if argv[1] == "inspect":
            return SimpleNamespace(returncode=0, stdout="true|0\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(module, "run", fake_run)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)

    module.wait_for_postgres("temporary-db")

    assert [call[1] for call in calls] == ["logs", "inspect", "logs", "exec"]


def test_wait_reports_logs_when_postgres_exits_during_initialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_checker_module()
    calls: list[list[str]] = []

    def fake_run(command: Sequence[str], **_kwargs: object) -> SimpleNamespace:
        argv = list(command)
        calls.append(argv)
        if argv[1] == "logs":
            return SimpleNamespace(
                returncode=0,
                stdout="",
                stderr="cat: /run/secrets/db_owner_password: Permission denied",
            )
        if argv[1] == "inspect":
            return SimpleNamespace(returncode=0, stdout="false|1\n", stderr="")
        raise AssertionError(argv)

    monkeypatch.setattr(module, "run", fake_run)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)

    with pytest.raises(RuntimeError, match="db_owner_password: Permission denied"):
        module.wait_for_postgres("temporary-db")

    assert [call[1] for call in calls] == ["logs", "inspect"]


def test_wait_reports_last_logs_when_postgres_never_completes_initialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_checker_module()

    def fake_run(command: Sequence[str], **_kwargs: object) -> SimpleNamespace:
        argv = list(command)
        if argv[1] == "logs":
            return SimpleNamespace(
                returncode=0,
                stdout="database system is ready to accept connections",
                stderr="",
            )
        if argv[1] == "inspect":
            return SimpleNamespace(returncode=0, stdout="true|0\n", stderr="")
        raise AssertionError(argv)

    monkeypatch.setattr(module, "run", fake_run)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)

    with pytest.raises(
        RuntimeError,
        match="database system is ready to accept connections",
    ):
        module.wait_for_postgres("temporary-db")


def test_start_postgres_retains_failed_container_until_final_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    module = load_checker_module()
    owner_secret = tmp_path / "db_owner_password"
    data_aes_secret = tmp_path / "data_aes_key"
    data_hmac_secret = tmp_path / "data_hmac_key"
    init_script = tmp_path / "01-create-app-role.sh"
    for path in (owner_secret, data_aes_secret, data_hmac_secret, init_script):
        path.write_text("test", encoding="utf-8")

    monkeypatch.setattr(module, "OWNER_SECRET", owner_secret)
    monkeypatch.setattr(module, "DATA_AES_SECRET", data_aes_secret)
    monkeypatch.setattr(module, "DATA_HMAC_SECRET", data_hmac_secret)
    monkeypatch.setattr(module, "INIT_SCRIPT", init_script)
    monkeypatch.setattr(module, "wait_for_postgres", lambda _container: None)
    commands: list[list[str]] = []

    def fake_run(command: Sequence[str], **_kwargs: object) -> SimpleNamespace:
        argv = list(command)
        commands.append(argv)
        if argv[1] == "port":
            return SimpleNamespace(returncode=0, stdout="127.0.0.1:54321\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="container-id\n", stderr="")

    monkeypatch.setattr(module, "run", fake_run)

    assert module.start_postgres("temporary-db", "f" * 32) == 54321
    docker_run = commands[0]
    assert docker_run[:3] == ["docker", "run", "-d"]
    assert "--rm" not in docker_run
    assert docker_run[docker_run.index("--entrypoint") : docker_run.index("--entrypoint") + 2] == [
        "--entrypoint",
        "/bin/sh",
    ]
    assert any(
        value.endswith("db_owner_password:/run/source-secrets/db_owner_password:ro")
        for value in docker_run
    )
    assert not any("db_app_password" in value for value in docker_run)
    stage_command = docker_run[-1]
    assert "cp /run/source-secrets/db_owner_password /run/secrets/db_owner_password" in (
        stage_command
    )
    assert "chown postgres:postgres /run/secrets/db_owner_password" in stage_command
    assert "chmod 0400 /run/secrets/db_owner_password" in stage_command
    assert "exec /usr/local/bin/docker-entrypoint.sh postgres" in stage_command


@pytest.mark.parametrize("drift", ["none", "version", "objects", "wrong-error", "mutated-steps"])
def test_run_check_compares_schema_and_alembic_and_rejects_baseline_downgrade(
    monkeypatch: pytest.MonkeyPatch,
    drift: str,
) -> None:
    from scripts_support import notify_migration as checks

    module = load_checker_module()
    provisioned: list[str] = []
    alembic_commands: list[list[str]] = []
    removed = []
    snapshot_count = 0

    def snapshot(query, *, direct=False):
        nonlocal snapshot_count
        snapshot_count += 1
        if snapshot_count == 3 and drift == "version":
            raise RuntimeError("unverified migration head")
        return ("changed" if drift == "mutated-steps" and snapshot_count == 3 else "ok",)

    def fake_run(command: Sequence[str], **_kwargs: object) -> SimpleNamespace:
        argv = list(command)
        if argv[0] == "/usr/bin/alembic":
            alembic_commands.append(argv)
            if "downgrade" in argv:
                return SimpleNamespace(
                    returncode=1,
                    stdout="",
                    stderr="other error"
                    if drift == "wrong-error"
                    else "RuntimeError: D132 downgrade forbidden",
                )
        return SimpleNamespace(returncode=0, stdout="fixture", stderr="")

    monkeypatch.setattr(module, "start_postgres", lambda _container, _claim: 54321)
    monkeypatch.setattr(module, "remove_owned", lambda *args: removed.append(args))
    monkeypatch.setattr(module.shutil, "which", lambda _name: "/usr/bin/alembic")
    monkeypatch.setattr(
        module, "provision_db_roles", lambda _container, database: provisioned.append(database)
    )
    monkeypatch.setattr(module, "docker_psql", lambda *args, **kwargs: checks.OLD)
    monkeypatch.setattr(checks, "verify", snapshot)
    monkeypatch.setattr(checks, "offline_guard", lambda text: None)
    monkeypatch.setattr(checks, "check_scenarios", lambda text: None)
    monkeypatch.setattr(
        module,
        "catalog",
        lambda *args: (
            ("other",) if drift == "objects" and snapshot_count == 3 else ("T|app", "C|app|id")
        ),
    )
    monkeypatch.setattr(module, "run", fake_run)
    if drift != "none":
        with pytest.raises(RuntimeError, match="downgrade|unverified migration"):
            module.run_check()
    else:
        module.run_check()
        assert provisioned == [
            "schema_build",
            "alembic_build",
            "upgrade_build",
            "offline_build",
            "d132_contract",
        ]
        assert [cmd[-2:] for cmd in alembic_commands] == [
            ["upgrade", "head"],
            ["upgrade", checks.OLD],
            [checks.OLD + ":head", "--sql"],
            ["upgrade", "head"],
            *[["downgrade", "base"]] * 3,
        ]
        assert snapshot_count == 7
    assert len(removed) == 1 and len(removed[0][1]) == 32


def test_checker_rejects_incomplete_role_proof_and_offline_sql() -> None:
    from scripts_support import notify_migration as checks

    with pytest.raises(RuntimeError, match="real-login"):
        checks.check_scenarios("owner_function_acl_matrix_ok")
    with pytest.raises(RuntimeError, match="offline"):
        checks.offline_guard("UPDATE alembic_version SET version_num='bogus';")
    with pytest.raises(RuntimeError, match="roles"):
        checks.verify(lambda sql: checks.NEW)
