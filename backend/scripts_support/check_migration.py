#!/usr/bin/env python3
"""在临时 PostgreSQL 16 中比较 schema.sql 与 Alembic 基线建库结构。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from uuid import uuid4

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
sys.path.insert(0, str(BACKEND))
SECRETS_DIR = Path(
    os.environ.get(
        "SMS_MIGRATION_CHECK_SECRETS_DIR",
        str(ROOT / "deploy/secrets"),
    )
)
OWNER_SECRET = SECRETS_DIR / "db_owner_password"
DATA_AES_SECRET = SECRETS_DIR / "data_aes_key"
DATA_HMAC_SECRET = SECRETS_DIR / "data_hmac_key"
INIT_SCRIPT = ROOT / "deploy/initdb/01-create-app-role.sh"
PROVISION_SCRIPT = ROOT / "deploy/provision-db-roles.sh"
BASELINE_REVISION = "0001_schema_v16"

CATALOG_QUERY = r"""
SELECT row_value FROM (
  SELECT 'T|' || table_name AS row_value
  FROM information_schema.tables
  WHERE table_schema = 'public' AND table_name <> 'alembic_version'

  UNION ALL
  SELECT concat_ws('|', 'C', table_name, column_name,
                   data_type, udt_name, is_nullable, coalesce(column_default, ''))
  FROM information_schema.columns
  WHERE table_schema = 'public' AND table_name <> 'alembic_version'

  UNION ALL
  SELECT concat_ws('|', 'I', tablename, indexname, indexdef)
  FROM pg_indexes
  WHERE schemaname = 'public' AND tablename <> 'alembic_version'

  UNION ALL
  SELECT concat_ws('|', 'K', rel.relname, con.conname, con.contype::text,
                   pg_get_constraintdef(con.oid, true))
  FROM pg_constraint con
  JOIN pg_class rel ON rel.oid = con.conrelid
  JOIN pg_namespace ns ON ns.oid = rel.relnamespace
  WHERE ns.nspname = 'public' AND rel.relname <> 'alembic_version'

  UNION ALL
  SELECT concat_ws('|','P',role.rolname,rel.relname,priv.name)
  FROM pg_roles role CROSS JOIN pg_class rel
  JOIN pg_namespace ns ON ns.oid=rel.relnamespace
  CROSS JOIN (VALUES ('SELECT'),('INSERT'),('UPDATE'),('DELETE'),('TRUNCATE'),
                     ('REFERENCES'),('TRIGGER')) priv(name)
  WHERE ns.nspname='public' AND rel.relkind IN ('r','p','v','m','f')
    AND rel.relname <> 'alembic_version'
    AND role.rolname IN ('sms_auth','sms_accept','sms_send','sms_callback',
                         'sms_export','sms_scheduler','sms_metrics','sms_channel',
                         'sms_channel_definer','sms_channel_auth_verifier','sms_notify_writer')
    AND has_table_privilege(role.oid,rel.oid,priv.name)

  UNION ALL
  SELECT concat_ws('|','PC',role.rolname,rel.relname,col.attname,priv.name)
  FROM pg_roles role CROSS JOIN pg_class rel
  JOIN pg_namespace ns ON ns.oid=rel.relnamespace
  JOIN pg_attribute col ON col.attrelid=rel.oid AND col.attnum>0 AND NOT col.attisdropped
  CROSS JOIN (VALUES ('SELECT'),('INSERT'),('UPDATE'),('REFERENCES')) priv(name)
  WHERE ns.nspname='public' AND rel.relkind IN ('r','p','v','m','f')
    AND rel.relname <> 'alembic_version'
    AND role.rolname IN ('sms_auth','sms_accept','sms_send','sms_callback',
                         'sms_export','sms_scheduler','sms_metrics','sms_channel',
                         'sms_channel_definer','sms_channel_auth_verifier','sms_notify_writer')
    AND has_column_privilege(role.oid,rel.oid,col.attnum,priv.name)

  UNION ALL
  SELECT concat_ws('|','PS',role.rolname,rel.relname,priv.name)
  FROM pg_roles role CROSS JOIN pg_class rel
  JOIN pg_namespace ns ON ns.oid=rel.relnamespace
  CROSS JOIN (VALUES ('USAGE'),('SELECT'),('UPDATE')) priv(name)
  WHERE ns.nspname='public' AND rel.relkind='S'
    AND role.rolname IN ('sms_auth','sms_accept','sms_send','sms_callback',
                         'sms_export','sms_scheduler','sms_metrics','sms_channel',
                         'sms_channel_definer','sms_channel_auth_verifier','sms_notify_writer')
    AND has_sequence_privilege(role.oid,rel.oid,priv.name)

  UNION ALL
  SELECT concat_ws('|','PF',role.rolname,proc.proname,pg_get_function_identity_arguments(proc.oid))
  FROM pg_roles role CROSS JOIN pg_proc proc
  JOIN pg_namespace ns ON ns.oid=proc.pronamespace
  WHERE ns.nspname='public'
    AND role.rolname IN ('sms_auth','sms_accept','sms_send','sms_callback',
                         'sms_export','sms_scheduler','sms_metrics','sms_channel',
                         'sms_channel_definer','sms_channel_auth_verifier','sms_notify_writer')
    AND has_function_privilege(role.oid,proc.oid,'EXECUTE')

  UNION ALL
  SELECT concat_ws('|','F',proc.proname,pg_get_function_identity_arguments(proc.oid),
    pg_get_userbyid(proc.proowner),proc.prosecdef::text,proc.provolatile::text,proc.proconfig::text,
    regexp_replace(pg_get_functiondef(proc.oid), '\s+', ' ', 'g'))
  FROM pg_proc proc JOIN pg_namespace ns ON ns.oid=proc.pronamespace
  WHERE ns.nspname='public' AND proc.prokind IN ('f','p')

  UNION ALL
  SELECT concat_ws('|','TR',rel.relname,trg.tgname,trg.tgenabled::text,
                   pg_get_triggerdef(trg.oid,true))
  FROM pg_trigger trg JOIN pg_class rel ON rel.oid=trg.tgrelid
  JOIN pg_namespace ns ON ns.oid=rel.relnamespace
  WHERE ns.nspname='public' AND NOT trg.tgisinternal

  UNION ALL
  SELECT concat_ws('|','RL',rel.relname,rel.relrowsecurity::text,rel.relforcerowsecurity::text)
  FROM pg_class rel JOIN pg_namespace ns ON ns.oid=rel.relnamespace
  WHERE ns.nspname='public' AND rel.relkind IN ('r','p') AND rel.relname <> 'alembic_version'
    AND (rel.relrowsecurity OR rel.relforcerowsecurity)

  UNION ALL
  SELECT concat_ws('|','POL',schemaname,tablename,policyname,permissive,
                   array_to_string(roles,','),cmd,coalesce(qual,''),coalesce(with_check,''))
  FROM pg_policies
  WHERE schemaname='public'
  UNION ALL
  SELECT concat_ws('|','V',c.relname,pg_get_userbyid(c.relowner),c.reloptions::text,
                   regexp_replace(pg_get_viewdef(c.oid), '\s+', ' ', 'g'))
    FROM pg_class c WHERE c.relnamespace='public'::regnamespace AND c.relkind='v'
  UNION ALL
  SELECT concat_ws('|','PART',c.relname,pg_get_partkeydef(c.oid))
    FROM pg_class c WHERE c.relnamespace='public'::regnamespace AND c.relkind='p'
) catalog
ORDER BY row_value;
"""


def run(
    command: Sequence[str],
    *,
    input_text: str | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """运行无 shell 命令，避免密码插值与命令注入。"""

    return subprocess.run(
        command,
        input=input_text,
        cwd=cwd,
        env=env,
        check=check,
        text=True,
        capture_output=True,
    )


def compare_catalogs(schema_rows: Sequence[str], alembic_rows: Sequence[str]) -> None:
    """比较结构、有效权限、函数及触发器集合并输出双向差异。"""

    schema_set = set(schema_rows)
    alembic_set = set(alembic_rows)
    only_schema = sorted(schema_set - alembic_set)
    only_alembic = sorted(alembic_set - schema_set)
    if not only_schema and not only_alembic:
        return
    details: list[str] = []
    if only_schema:
        details.append("only in schema.sql:\n  " + "\n  ".join(only_schema))
    if only_alembic:
        details.append("only in alembic:\n  " + "\n  ".join(only_alembic))
    raise RuntimeError("migration structure mismatch\n" + "\n".join(details))


def docker_psql(container: str, database: str, sql: str, *, stdin: str | None = None) -> str:
    command = [
        "docker",
        "exec",
        "-i",
        container,
        "psql",
        "-U",
        "sms_owner",
        "-d",
        database,
        "-v",
        "ON_ERROR_STOP=1",
        "-At",
    ]
    if stdin is None:
        command.extend(["-c", sql])
    return run(command, input_text=stdin).stdout


def wait_for_postgres(container: str) -> None:
    """等待 entrypoint 初始化结束后的正式数据库就绪，最多 60 秒。"""

    log_output = ""
    state_output = "unknown"
    for _attempt in range(60):
        logs = run(["docker", "logs", container], check=False)
        log_output = logs.stdout + logs.stderr
        if "PostgreSQL init process complete; ready for start up." not in log_output:
            state = run(
                [
                    "docker",
                    "inspect",
                    "--format",
                    "{{.State.Running}}|{{.State.ExitCode}}",
                    container,
                ],
                check=False,
            )
            state_output = state.stdout.strip() or state_output
            if state.returncode == 0 and state.stdout.strip().startswith("false|"):
                detail = log_output.strip()[-2000:] or "no container logs"
                raise RuntimeError(
                    f"temporary PostgreSQL exited during initialization "
                    f"({state.stdout.strip()}):\n{detail}"
                )
            time.sleep(1)
            continue
        ready = run(
            ["docker", "exec", container, "pg_isready", "-U", "sms_owner", "-d", "postgres"],
            check=False,
        )
        if ready.returncode == 0:
            return
        time.sleep(1)
    detail = log_output.strip()[-2000:] or "no container logs"
    raise RuntimeError(f"temporary PostgreSQL did not become ready ({state_output}):\n{detail}")


def start_postgres(container: str, claim: str) -> int:
    """以 secrets 文件启动隔离 PostgreSQL 并返回随机主机端口。"""

    for required in (OWNER_SECRET, DATA_AES_SECRET, DATA_HMAC_SECRET, INIT_SCRIPT):
        if not required.is_file():
            raise RuntimeError(f"required migration-check asset missing: {required}")
    run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            container,
            "--label",
            "org.sms.test.claim=" + claim,
            "--tmpfs",
            "/var/lib/postgresql/data:rw,nosuid,nodev,size=768m",
            "--tmpfs",
            "/run/secrets:rw,nosuid,nodev,noexec,size=1m",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,noexec,size=16m",
            "-p",
            "127.0.0.1::5432",
            "-e",
            "POSTGRES_DB=postgres",
            "-e",
            "POSTGRES_USER=sms_owner",
            "-e",
            "POSTGRES_PASSWORD_FILE=/run/secrets/db_owner_password",
            "-v",
            f"{OWNER_SECRET}:/run/source-secrets/db_owner_password:ro",
            "-v",
            f"{INIT_SCRIPT}:/docker-entrypoint-initdb.d/01-create-app-role.sh:ro",
            "--entrypoint",
            "/bin/sh",
            "postgres:16",
            "-ec",
            """
mkdir -p /run/secrets
cp /run/source-secrets/db_owner_password /run/secrets/db_owner_password
chown postgres:postgres /run/secrets/db_owner_password
chmod 0400 /run/secrets/db_owner_password
exec /usr/local/bin/docker-entrypoint.sh postgres
""".strip(),
        ]
    )
    wait_for_postgres(container)
    mapping = run(["docker", "port", container, "5432/tcp"]).stdout.strip()
    return int(mapping.rsplit(":", 1)[1])


def provision_db_roles(container: str, database: str) -> None:
    """在目标隔离库执行正式 provision-db-roles.sh，使角色与连接权限完全一致。"""

    if not PROVISION_SCRIPT.is_file():
        raise RuntimeError(f"required migration-check asset missing: {PROVISION_SCRIPT}")
    stage_script = """
set -eu
for role in auth accept send callback export scheduler metrics channel; do
  target="/run/secrets/db_${role}_password"
  if [ ! -f "$target" ]; then
    head -c 32 /dev/urandom | base64 | tr -d '\\r\\n' > "$target"
    chown postgres:postgres "$target"
    chmod 0400 "$target"
  fi
done
""".strip()
    run(["docker", "exec", "-i", container, "/bin/sh"], input_text=stage_script)
    run(
        [
            "docker",
            "exec",
            "-i",
            "-u",
            "postgres",
            "-e",
            "DB_HOST=127.0.0.1",
            "-e",
            "DB_PORT=5432",
            "-e",
            f"DB_NAME={database}",
            container,
            "/bin/sh",
        ],
        input_text=PROVISION_SCRIPT.read_text(encoding="utf-8"),
    )


def catalog(container: str, database: str) -> tuple[str, ...]:
    output = docker_psql(container, database, CATALOG_QUERY)
    return tuple(line for line in output.splitlines() if line)


def expected_head_revision() -> str:
    """从 migrations/versions 解析单一线性 head，兼容未来增量迁移演进。"""

    versions_dir = BACKEND / "migrations" / "versions"
    if not versions_dir.is_dir():
        return BASELINE_REVISION
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        cfg = Config(str(BACKEND / "alembic.ini"))
        cfg.set_main_option("script_location", str(BACKEND / "migrations"))
        heads = ScriptDirectory.from_config(cfg).get_heads()
        if len(heads) != 1:
            raise RuntimeError(f"expected single alembic head, got: {heads}")
        return str(heads[0])
    except ImportError:
        return BASELINE_REVISION


def remove_owned(container: str, claim: str) -> None:
    """仅允许用新建时随机标签核实后的完整容器 ID 退出并清理。"""
    probe = run(
        [
            "docker",
            "inspect",
            "--type",
            "container",
            "--format",
            '{{.Id}} {{index .Config.Labels "org.sms.test.claim"}}',
            container,
        ],
        check=False,
    )
    if probe.returncode:
        if "No such" in probe.stderr:
            return
        raise RuntimeError("cannot establish migration-check container ownership")
    parts = probe.stdout.strip().split()
    if (
        len(parts) != 2
        or parts[1] != claim
        or len(parts[0]) != 64
        or not all(c in "0123456789abcdef" for c in parts[0])
    ):
        raise RuntimeError("migration-check container ownership mismatch")
    run(["docker", "rm", "-fv", parts[0]])


def check_builds(container: str, port: int) -> None:
    """对照规范直建、完整新建、0003 存量升级、离线产物以及拒降级前后对象。"""
    from scripts_support import notify_migration as checks

    expected_head = expected_head_revision()
    if expected_head != checks.NEW:
        raise RuntimeError("unexpected repository head")
    alembic = shutil.which("alembic")
    if alembic is None:
        raise RuntimeError("alembic executable not found; run via uv run")
    base = [alembic, "-c", str(BACKEND / "alembic.ini")]
    migration_env = {
        **os.environ,
        "ENVIRONMENT": "test",
        "DEBUG": "1",
        "AUTH_MOCK": "1",
        "VENDOR_MOCK": "1",
        "CHANNEL_MOCK": "1",
        "DB_HOST": "127.0.0.1",
        "DB_PORT": str(port),
        "DB_OWNER_PASSWORD_FILE": str(OWNER_SECRET),
        "DATA_AES_KEY_FILE": str(DATA_AES_SECRET),
        "DATA_HMAC_KEY_FILE": str(DATA_HMAC_SECRET),
    }

    def query(name: str, statement: str) -> str:
        return docker_psql(container, name, statement).strip()

    def run_migration(name: str, *args: str) -> str:
        return run([*base, *args], cwd=BACKEND, env={**migration_env, "DB_NAME": name}).stdout

    def snapshot(name: str) -> tuple[str, ...]:
        return checks.verify(lambda sql: query(name, sql), direct=name == "schema_build")

    for name in ("schema_build", "alembic_build", "upgrade_build"):
        query("postgres", "CREATE DATABASE " + name)
        provision_db_roles(container, name)
    docker_psql(
        container, "schema_build", "", stdin=(ROOT / "schema.sql").read_text(encoding="utf-8")
    )
    snapshot("schema_build")
    expected = catalog(container, "schema_build")
    run_migration("alembic_build", "upgrade", "head")
    run_migration("upgrade_build", "upgrade", checks.OLD)
    if query("upgrade_build", "SELECT version_num FROM alembic_version") != checks.OLD:
        raise RuntimeError("legacy fixture failed to migrate")
    query("postgres", "CREATE DATABASE offline_build TEMPLATE upgrade_build")
    provision_db_roles(container, "offline_build")
    artifact = run_migration("offline_build", "upgrade", checks.OLD + ":head", "--sql")
    checks.offline_guard(artifact)
    docker_psql(container, "offline_build", "", stdin=artifact)
    run_migration("upgrade_build", "upgrade", "head")
    for name in ("alembic_build", "upgrade_build", "offline_build"):
        before = snapshot(name)
        structural = catalog(container, name)
        compare_catalogs(expected, structural)
        rejected = run(
            [*base, "downgrade", "base"],
            cwd=BACKEND,
            env={**migration_env, "DB_NAME": name},
            check=False,
        )
        if (
            rejected.returncode == 0
            or "D132 downgrade forbidden" not in rejected.stdout + rejected.stderr
        ):
            raise RuntimeError("D132 downgrade was not rejected")
        if snapshot(name) != before or catalog(container, name) != structural:
            raise RuntimeError("downgrade changed the version, objects or substeps")
    query("postgres", "CREATE DATABASE d132_contract TEMPLATE alembic_build")
    provision_db_roles(container, "d132_contract")
    command, scenario = checks.scenario(container)
    result = run(command, input_text=scenario, check=False)
    if result.returncode:
        raise RuntimeError("D132 real-login scenarios failed")
    checks.check_scenarios(result.stdout)


def run_check() -> None:
    """隔离检查器只清理拥有本次随机标签的数据库容器。"""
    container = f"sms-migration-check-{uuid4().hex[:12]}"
    claim = uuid4().hex
    try:
        check_builds(container, start_postgres(container, claim))
    finally:
        remove_owned(container, claim)


def main() -> int:
    try:
        run_check()
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        print(f"迁移一致性检查失败: {detail}", file=sys.stderr)
        return 1
    except RuntimeError as exc:
        print(f"迁移一致性检查失败: {exc}", file=sys.stderr)
        return 1
    print(
        "迁移一致性检查通过: tables/columns/indexes/constraints, 51 steps, 25 FKs, 4 paths"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
