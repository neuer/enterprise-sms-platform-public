"""签名目录迁移的来源策略。授权绑定唯一业务应用 ID，普通配置接口不能写入。"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

CONFIG_KEY = "__catalog_unrestricted_source_app_id"
SOURCE_NOTE = "迁移时保留原应用的空白名单，所有来源仍需有效 API Key"

# 下列投影用于 API Key 认证与管理员应用查询。缺项、异常类型、不同应用和已撤销策略均不放行。
SOURCE_ACCESS_SQL = f"""
    EXISTS (
        SELECT 1 FROM sys_config AS permission
        WHERE permission.key='{CONFIG_KEY}' AND permission.value_type='int'
          AND permission.value=app.id::text AND app.usage_subject_kind='api_app'
          AND app.status=1 AND app.daily_quota>0 AND app.api_key_hash_algorithm='api_pepper'
          AND cardinality(app.allowed_ips)=0 AND app.ip_allowlist_exempt_until IS NULL
          AND nullif(trim(app.admission_exempt_note),'') IS NOT NULL
    ) AS catalog_unrestricted_source
"""


async def revoke_catalog_source(db: AsyncConnection, app_id: int) -> bool:
    """与应用变更及其审计同事务撤销。恢复空数组不能复活已撤销的来源策略。"""
    removed = await db.scalar(text(
        "DELETE FROM sys_config WHERE key=:key AND value=:value RETURNING true"
    ), {"key": CONFIG_KEY, "value": str(app_id)})
    return removed is True
