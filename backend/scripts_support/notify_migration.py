"""隔离迁移检查。使用生产迁移入口，附加 0003 存量、离线产物与真实登录验收。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from app.notify.release import CATALOG_SQL, NEW, OLD, load_manifest

__all__ = ["NEW", "OLD", "verify", "scenario", "check_scenarios", "offline_guard"]

ROOT = Path(__file__).resolve().parents[1]
type Scalar = Callable[[str], str]

ROLE_CHECK = """
SELECT count(*)=11 AND bool_and(
  NOT (rolsuper OR rolinherit OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)
  AND rolcanlogin=(rolname NOT IN
    ('sms_notify_writer','sms_channel_definer','sms_channel_auth_verifier'))
  AND NOT EXISTS(SELECT FROM pg_auth_members m WHERE m.member=r.oid OR m.roleid=r.oid)
  AND NOT has_schema_privilege(r.oid,'public','CREATE')
  AND NOT has_database_privilege(r.oid,current_database(),'CREATE'))
FROM pg_catalog.pg_roles r WHERE rolname IN
 ('sms_auth','sms_accept','sms_send','sms_callback','sms_export','sms_scheduler','sms_metrics',
  'sms_channel','sms_channel_definer','sms_channel_auth_verifier','sms_notify_writer')
"""
FOREIGN_KEYS = """
SELECT count(*) FROM pg_catalog.pg_constraint f
JOIN pg_catalog.pg_class n ON f.conrelid=n.oid
JOIN pg_catalog.pg_class p ON f.confrelid=p.oid
WHERE f.contype='f' AND n.relname LIKE 'notify!_%' ESCAPE '!'
  AND p.relname NOT LIKE 'notify!_%' ESCAPE '!'
  AND p.relnamespace='public'::regnamespace AND n.relnamespace='public'::regnamespace
  AND f.convalidated AND NOT f.condeferrable
  AND f.confdeltype='r' AND f.confupdtype='a' AND f.confmatchtype='s'
"""


def verify(query: Scalar, *, direct: bool = False) -> tuple[str, ...]:
    """同时核版本、原始收据、对象、ACL 以及可比较的完成时间。"""
    manifest = load_manifest()
    if query("SELECT version_num FROM public.alembic_version") != ("" if direct else NEW):
        raise RuntimeError("unverified migration head")
    if query(ROLE_CHECK) != "t" or query(FOREIGN_KEYS) != "25":
        raise RuntimeError("unexpected runtime roles or FKs")
    catalog = query(CATALOG_SQL)
    if catalog != manifest.catalog:
        raise RuntimeError("unexpected D132 catalog")
    rows = query(f"""
        SELECT step_no,step_name,ddl_sha256,finished_at FROM public.notify_migration_substeps
        WHERE migration_rev='{NEW}' ORDER BY step_no
    """).splitlines()
    expected = [f"{n}|{name}|{digest}" for n, name, digest in manifest.steps]
    if len(rows) != 51 or [s.rsplit("|", 1)[0] for s in rows] != expected:
        raise RuntimeError("unexpected D132 substeps")
    return (catalog, *rows)


def scenario(container: str) -> tuple[list[str], str]:
    """调用方只传入全新隔离库。密码文件位于容器 tmpfs，退出时清理。"""
    directory = ROOT / "tests/fixtures/d132"
    statements = "\n".join((directory / f).read_text() for f in ("contract.sql", "privileges.sql"))
    shell = r"""
set -eu
umask 077
pgpass="$(mktemp /tmp/login.XXXXXXXX)"
trap 'rm -f "$pgpass"' EXIT
for role in owner auth accept send callback export scheduler metrics channel; do
  file="/run/secrets/db_${role}_password"
  printf '127.0.0.1:5432:d132_contract:sms_%s:%s\n' "$role" "$(cat "$file")" >>"$pgpass"
done
export PGPASSFILE="$pgpass"
psql -XqAt -h 127.0.0.1 -U sms_owner -d d132_contract -v ON_ERROR_STOP=1 -v db=d132_contract
"""
    return (
        ["docker", "exec", "-i", "-u", "postgres", container, "/bin/sh", "-ec", shell],
        statements,
    )


def check_scenarios(output: str) -> None:
    seen = [s.strip() for s in output.splitlines() if s.endswith("_ok")]
    expected = [
        "retention_clock_and_global_off_ok",
        "four_channel_functions_ok",
        "post_check_aggregate_ok",
        "callback_lease_and_fence_ok",
        "quota_and_extension_ok",
        "audited_configuration_ok",
        "reservation_prepare_finish_and_origin_ok",
        "rotate_and_revoke_ok",
        "owner_function_acl_matrix_ok",
        "all_28_execute_denied_ok",
        "trigger_fences_ok",
    ]
    if seen != expected:
        raise RuntimeError("D132 real-login checks incomplete")


def offline_guard(artifact: str) -> None:
    """逐字比对 51 个事务、终检和唯一的版本写入，不能只数 DDL 次数。"""
    from migrations.d132.plan import verified
    from migrations.d132.sql import DEADLINES, ENTER, LEAVE, checked_sql, transaction

    plan = verified()
    transactions = [";\n".join(transaction(plan, step)) + ";" for step in plan.steps]
    expected = "\n\n".join(
        [
            "BEGIN;",
            "SET LOCAL lock_timeout='5s';",
            "SET LOCAL statement_timeout='30s';",
            f"-- Running upgrade {OLD} -> {NEW}",
            "COMMIT;",
            ENTER + ";",
            *transactions,
            LEAVE + ";",
            "BEGIN;",
            *(deadline + ";" for deadline in DEADLINES),
            checked_sql(plan, None).strip() + ";",
            f"UPDATE alembic_version SET version_num='{NEW}' "
            f"WHERE alembic_version.version_num = '{OLD}';",
            "COMMIT;",
        ]
    )
    if (
        artifact.rstrip() != expected
        or artifact.count("SET LOCAL lock_timeout='200ms'") != 52
        or artifact.count("SET LOCAL statement_timeout='3s'") != 52
        or artifact.count("UPDATE alembic_version SET") != 1
        or artifact.count("BEGIN;") != 53
        or artifact.count("COMMIT;") != 53
        or "foreign key drift" not in artifact
    ):
        raise RuntimeError("invalid offline migration")
