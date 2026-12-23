"""生成线上、离线共用的检查事务。目录或回执不一致时立即失败。"""

from __future__ import annotations

from importlib import import_module
from itertools import batched

from app.notify.release import CATALOG_SQL, NEW, OLD

from .plan import Plan, Step

_FOUNDATION_BATCH = 6
DEADLINES = ("SET LOCAL lock_timeout='200ms'", "SET LOCAL statement_timeout='3s'")
ENTER = """
DO $d132_lock$
BEGIN
  IF session_user <> 'sms_owner' OR current_user <> session_user THEN
    RAISE insufficient_privilege;
  END IF;
  IF NOT pg_try_advisory_lock(132,40) THEN
    RAISE EXCEPTION 'another D132 executor' USING ERRCODE='P1324';
  END IF;
END $d132_lock$
"""
LEAVE = "SELECT pg_advisory_unlock(132,40)"
VERSION = f"""
  IF session_user <> 'sms_owner' OR current_user <> session_user THEN
    RAISE insufficient_privilege;
  END IF;
  PERFORM pg_advisory_xact_lock(132,4);
  LOCK TABLE public.alembic_version IN SHARE ROW EXCLUSIVE MODE;
  PERFORM 1 FROM public.alembic_version FOR UPDATE;
  IF (SELECT array_agg(version_num::text) FROM public.alembic_version)
      IS DISTINCT FROM ARRAY['{OLD}'] THEN
    RAISE EXCEPTION 'legacy version mismatch';
  END IF;
"""
NO_RESIDUE = """
  IF EXISTS (SELECT FROM pg_catalog.pg_class
      WHERE relnamespace='public'::regnamespace
        AND (relname LIKE 'notify!_%' ESCAPE '!' OR relname='v_bridged_sms_batches'))
     OR EXISTS (SELECT FROM pg_catalog.pg_proc WHERE pronamespace='public'::regnamespace
        AND (proname LIKE 'notify!_%' ESCAPE '!' OR proname IN
          ('lock_notify_authority','verify_channel_leg_live_auth','claim_channel_task',
           'renew_channel_lease','begin_channel_invoke','finish_channel_attempt',
           'reap_channel_attempt'))) THEN
    RAISE EXCEPTION 'unowned foundation objects';
  END IF;
"""


def _prefix(plan: Plan) -> str:
    entries = ",\n".join(f"({s.number},'{s.name}','{s.digest}','{s.catalog}')" for s in plan.steps)
    return f"""
    LOCK TABLE public.notify_migration_substeps IN SHARE ROW EXCLUSIVE MODE;
    SELECT count(*) INTO progress FROM public.notify_migration_substeps;
    IF progress NOT BETWEEN 1 AND 51 THEN RAISE EXCEPTION 'invalid progress'; END IF;
    WITH target(n, label, signature, catalog) AS (VALUES {entries})
    SELECT max(t.catalog) FILTER (WHERE n=progress),
        count(*) FILTER (WHERE (s.migration_rev,s.step_name,s.ddl_sha256)
                      IS DISTINCT FROM ('{NEW}',t.label,t.signature))
      INTO expected, mismatches FROM target t
      LEFT JOIN public.notify_migration_substeps s ON s.step_no=t.n WHERE t.n<=progress;
    IF mismatches<>0 OR expected IS NULL THEN RAISE EXCEPTION 'substep drift'; END IF;
    IF ({CATALOG_SQL}) IS DISTINCT FROM expected THEN
      RAISE EXCEPTION 'catalog drift at %', progress;
    END IF;
"""


def _links(plan: Plan) -> str:
    # 字段、列顺序、父表、动作与验证位均独立于目标库。
    pairs = ",\n".join(link.values for link in plan.links)
    return f"""
    IF EXISTS (
      WITH trusted(child, label, field, parent) AS (VALUES {pairs}),
      actual AS (
        SELECT t.relname::text child, f.conname::text label,
               a.attname::text field, p.relname::text parent
          FROM pg_catalog.pg_constraint f
          JOIN pg_catalog.pg_class t ON t.oid=f.conrelid
          JOIN pg_catalog.pg_class p ON p.oid=f.confrelid
          JOIN pg_catalog.pg_attribute a ON a.attrelid=t.oid
               AND ARRAY[a.attnum]=f.conkey AND NOT a.attisdropped
          JOIN pg_catalog.pg_attribute b ON b.attrelid=p.oid
               AND ARRAY[b.attnum]=f.confkey AND NOT b.attisdropped
         WHERE f.contype='f' AND t.relnamespace='public'::regnamespace
           AND p.relnamespace='public'::regnamespace AND b.attname='id'
           AND t.relname LIKE 'notify!_%' ESCAPE '!' AND p.relname NOT LIKE 'notify!_%' ESCAPE '!'
           AND f.confdeltype='r' AND f.confupdtype='a' AND f.confmatchtype='s'
           AND f.convalidated AND NOT f.condeferrable AND NOT f.condeferred
      )
      (SELECT * FROM trusted EXCEPT ALL SELECT * FROM actual)
      UNION ALL (SELECT * FROM actual EXCEPT ALL SELECT * FROM trusted)
    ) THEN RAISE EXCEPTION 'foreign key drift'; END IF;
"""


def _record(step: Step) -> str:
    return f"""
    IF ({CATALOG_SQL}) IS DISTINCT FROM '{step.catalog}' THEN
      RAISE EXCEPTION 'catalog drift after {step.number}';
    END IF;
    {step.receipt}
"""


def checked_sql(plan: Plan, step: Step | None) -> str:
    """首步先锁定并核实完整前缀。外键步骤在同一条语句执行，终检由 Alembic 独占。"""
    if step is None:
        action = f"""
    IF progress<>51 THEN RAISE EXCEPTION 'incomplete foundation'; END IF;
    {_links(plan)}
"""
    elif not 1 <= step.number <= len(plan.steps) or step != plan.steps[step.number - 1]:
        raise RuntimeError("untrusted step")
    elif step.number == 1:
        action = ""
    else:
        action = f"""
    IF progress>={step.number} THEN RETURN; END IF;
    IF progress<>{step.number - 1} THEN RAISE EXCEPTION 'substep gap'; END IF;
    EXECUTE $d132_ddl${step.ddl}$d132_ddl$;
    {_record(step)}
"""
    return f"""
DO $d132_control$
DECLARE progress integer:=0; expected text; mismatches integer;
BEGIN
    {VERSION}
    IF to_regclass('public.notify_migration_substeps') IS NOT NULL THEN
      {_prefix(plan)}
    ELSE
      {NO_RESIDUE}
    END IF;
    {action}
END $d132_control$
"""


def _on_fresh_install(action: str) -> str:
    """前缀检查已锁住非空进度表。表不存在或为空仅可能是本事务正在首次建库。"""
    return f"""
DO $d132_control$
BEGIN
    IF to_regclass('public.notify_migration_substeps') IS NOT NULL THEN
      IF EXISTS (SELECT FROM public.notify_migration_substeps) THEN RETURN; END IF;
    END IF;
    {action}
END $d132_control$
"""


def transaction(plan: Plan, step: Step) -> tuple[str, ...]:
    """一条回执对应一个事务。首步按顶层语句分组限时，任一组失败都回滚至首步开始。"""
    start = ("BEGIN", *DEADLINES, checked_sql(plan, step))
    if step.number != 1:
        return (*start, "COMMIT")
    baseline = import_module("migrations.versions.0001_schema_v16")
    statements: tuple[str, ...] = baseline.split_sql_statements(step.ddl)
    if not statements or "".join(statements) != step.ddl:
        raise RuntimeError("foundation statement drift")
    groups = (
        _on_fresh_install(f"EXECUTE $d132_ddl${''.join(batch)}$d132_ddl$;")
        for batch in batched(statements, _FOUNDATION_BATCH)
    )
    return (*start, *groups, _on_fresh_install(_record(step)), "COMMIT")
