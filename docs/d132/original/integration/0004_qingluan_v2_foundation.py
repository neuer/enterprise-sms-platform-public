"""Alembic 0004 finalizer verifying all 51 completed substeps, 25 FKs, and golden catalog digest."""
from alembic import op
from sqlalchemy import text

revision = "0004_qingluan_v2_foundation"
down_revision = "0003_retire_import_test_market"
branch_labels = None
depends_on = None

def upgrade() -> None:
    c = op.get_bind()
    config = op.get_context().config
    m = config.attributes["verified_d132_manifest"]
    c.execute(text("SET LOCAL lock_timeout='200ms'"))
    c.execute(text("SET LOCAL statement_timeout='3s'"))
    c.execute(text("SELECT pg_advisory_xact_lock(132, 4)"))
    if c.execute(text("SELECT version_num FROM public.alembic_version FOR UPDATE")).scalars().all() != [down_revision]:
        raise RuntimeError("legacy version mismatch")
    actual = [
        tuple(x)
        for x in c.execute(
            text("SELECT step_no, step_name, ddl_sha256 FROM public.notify_migration_substeps WHERE migration_rev=:r ORDER BY step_no FOR SHARE"),
            {"r": revision},
        )
    ]
    if len(actual) != 51 or actual != m["steps"]:
        raise RuntimeError("step drift")
    links = [
        tuple(v)
        for v in c.execute(text("""
          SELECT t.relname, f.conname, a.attname, p.relname, b.attname,
                 f.confdeltype::text, f.confupdtype::text, f.convalidated, f.condeferrable, f.confmatchtype::text
          FROM pg_catalog.pg_constraint f
          JOIN pg_catalog.pg_class t ON t.oid = f.conrelid
          JOIN pg_catalog.pg_class p ON p.oid = f.confrelid
          LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = t.oid AND ARRAY[a.attnum] = f.conkey
          LEFT JOIN pg_catalog.pg_attribute b ON b.attrelid = p.oid AND ARRAY[b.attnum] = f.confkey
          WHERE f.contype = 'f' AND t.relnamespace = 'public'::regnamespace
            AND t.relname LIKE 'notify!_%' ESCAPE '!'
            AND p.relname NOT LIKE 'notify!_%' ESCAPE '!'
            AND p.relnamespace = 'public'::regnamespace
        """))
    ]
    if len(links) != 25 or set(links) != m["fks"]:
        raise RuntimeError("foreign key drift")
    if config.attributes["catalog_check"](c) != m["catalog"]:
        raise RuntimeError("catalog drift")

def downgrade() -> None:
    raise RuntimeError("downgrade forbidden; disable v2 flags and keep compatible image")
