"""关闭号码包导入、试发和营销发送，保留历史查询及消费绑定。"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path

from alembic import op

revision: str = "0003_retire_import_test_market"
down_revision: str = "0002_retire_security_daily"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """使用冻结 SQL 在同一迁移事务中收回授权，原样归档配置。"""

    baseline = import_module("migrations.versions.0001_schema_v16")
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
    for statement in baseline.split_sql_statements(sql):
        op.execute(baseline.RawSchemaDDL(statement))


def downgrade() -> None:
    """禁止自动重新开放已退役的发送和导入权限。"""

    raise RuntimeError("baseline downgrade is intentionally disabled after send retirement")
