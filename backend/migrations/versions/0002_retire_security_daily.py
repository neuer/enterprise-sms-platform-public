"""下线主机安全日报和邮件，隔离历史数据并关闭旧调度。"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path

from alembic import op

revision: str = "0002_retire_security_daily"
down_revision: str = "0001_schema_v16"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """使用冻结 SQL 在同一迁移事务中收回授权，原样归档配置。"""

    baseline = import_module("migrations.versions.0001_schema_v16")
    sql = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
    for statement in baseline.split_sql_statements(sql):
        op.execute(baseline.RawSchemaDDL(statement))


def downgrade() -> None:
    """禁止自动重新开放已退役的投递权限和历史凭据。"""

    raise RuntimeError("baseline downgrade is intentionally disabled after daily retirement")
