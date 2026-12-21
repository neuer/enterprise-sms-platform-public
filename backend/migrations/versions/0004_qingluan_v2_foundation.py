"""青鸾 51 个独立子事务，最终版本号只由当前 Alembic 事务推进。"""

from __future__ import annotations

from importlib import import_module

from alembic import op

from migrations.d132.plan import verified
from migrations.d132.sql import DEADLINES, ENTER, LEAVE, checked_sql, transaction
from migrations.d132.steps import run

revision: str = "0004_qingluan_v2_foundation"
down_revision: str = "0003_retire_import_test_market"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """先提交旧头，按同一独立基准核验断点，再在版本更新事务里锁表终检。"""
    ctx = op.get_context()
    plan = verified()
    with ctx.autocommit_block():
        if ctx.as_sql:
            ctx.impl.static_output(ENTER + ";")
            for step in plan.steps:
                ctx.impl.static_output(";\n".join(transaction(plan, step)) + ";")
            ctx.impl.static_output(LEAVE + ";")
        else:
            run(op.get_bind())
    baseline = import_module("migrations.versions.0001_schema_v16")
    for statement in (*DEADLINES, checked_sql(plan, None)):
        op.execute(baseline.RawSchemaDDL(statement))


def downgrade() -> None:
    """已记录的新来源、预算和去重事实不得被降级抹除。"""
    raise RuntimeError("D132 downgrade forbidden; disable v2 flags and keep compatible image")
