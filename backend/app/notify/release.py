"""兼容滚动发布。旧头不访问任何增量对象；新头先验目录再承认运行模式。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

OLD = "0003_retire_import_test_market"
NEW = "0004_qingluan_v2_foundation"
MANIFEST_SHA = "5924cba6073b57436776d4f887ae9c28d84cfd14dc1ca9af91cb4304c2a79c9b"
HEAD_QUERY = "SELECT count(*) AS cnt, max(version_num) AS rev FROM public.alembic_version"
FLAGS = (
    "rest_v2",
    "mcp",
    "publisher",
    "channel",
    "callback_v2",
    "sms_bridge",
    "approval",
    "inline",
    "parallel",
    "paid_fallback",
)
STEPS_QUERY = """
SELECT step_no, step_name, ddl_sha256 FROM public.notify_migration_substeps
WHERE migration_rev=:rev ORDER BY step_no
"""
ReleaseMode = Literal["v1_only", "dark", "active"]


def disabled_flags() -> dict[str, bool]:
    """每次构造独立开关集，禁止共享字典被测试或运行任务污染。"""
    return dict.fromkeys(FLAGS, False)


def unique_revision(count: object, revision: object) -> str:
    """多头、无头、短名、类型混淆均失败关闭。"""
    if (
        type(count) is not int
        or count != 1
        or not isinstance(revision, str)
        or revision not in (OLD, NEW)
    ):
        raise RuntimeError("database migration is not ready")
    return revision


def access_mode(
    revision: str, flags: Mapping[str, bool], approved: frozenset[str], production: bool
) -> ReleaseMode:
    """审批集必须精确匹配当前隔离演练。正式环境保留暗态，现场授权另验。"""
    if (
        revision not in (OLD, NEW)
        or set(flags) != set(FLAGS)
        or any(type(v) is not bool for v in flags.values())
    ):
        raise ValueError("invalid notification release configuration")
    enabled = frozenset(k for k, v in flags.items() if v)
    if enabled != approved or (enabled and (production or revision == OLD)):
        raise ValueError("notification release mismatch")
    if not enabled:
        return "v1_only" if revision == OLD else "dark"
    if "paid_fallback" in enabled and (
        not {"sms_bridge", "channel", "publisher", "approval"} <= enabled
        or enabled.intersection({"inline", "parallel"})
    ):
        raise ValueError("invalid paid fallback exercise")
    return "active"


@dataclass(frozen=True, slots=True)
class Manifest:
    steps: tuple[tuple[int, str, str], ...]
    catalog: str


@lru_cache
def load_manifest() -> Manifest:
    """只读镜像中随迁移发布的独立基准，不从被检查的数据库学习。"""
    try:
        data = Path(__file__).with_name("foundation.json").read_bytes()
        if hashlib.sha256(data).hexdigest() != MANIFEST_SHA:
            raise ValueError("foundation signature")
        raw = json.loads(data)
        entries = tuple((n, s, h) for n, s, h in raw["steps"])
        catalog = raw["catalog"]
        if (
            raw["revision"] != NEW
            or len(entries) != 51
            or any(
                type(n) is not int or n != index or not s or not re.fullmatch("[0-9a-f]{64}", h)
                for index, (n, s, h) in enumerate(entries, 1)
            )
            or not re.fullmatch("[0-9a-f]{64}", catalog)
        ):
            raise ValueError("manifest")
        return Manifest(entries, catalog)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("notification foundation manifest unavailable") from exc


# 比对可跨库复现的结构，剔除 OID、物理文件、运行统计、序列当前值等实例属性。
# 见迁移终检。所有者、行安全、列权、触发器及函数定义均参与指纹。
CATALOG_SQL = """
WITH objects AS (
    SELECT * FROM pg_catalog.pg_class
    WHERE relnamespace='public'::regnamespace AND relkind IN ('r','v','p','S','m','f')
    AND (relname LIKE 'notify!_%' ESCAPE '!' OR relname='v_bridged_sms_batches')
), legacy AS (
    SELECT oid,relname,relacl FROM pg_catalog.pg_class
    WHERE relnamespace='public'::regnamespace AND relkind IN ('r','p','v','S')
    AND oid NOT IN (SELECT oid FROM objects)
), old_grants AS (
    SELECT l.relname,NULL::name AS col,x.* FROM legacy l, LATERAL aclexplode(l.relacl) x
    UNION ALL
    SELECT l.relname,a.attname,x.* FROM legacy l JOIN pg_catalog.pg_attribute a ON a.attrelid=l.oid,
        LATERAL aclexplode(a.attacl) x WHERE a.attnum>0 AND NOT a.attisdropped
), components(value) AS (
    SELECT jsonb_build_array('old-grant',g.relname,g.col,pg_get_userbyid(g.grantor),
        r.rolname,g.privilege_type,g.is_grantable) FROM old_grants g
        JOIN pg_catalog.pg_roles r ON r.oid=g.grantee
        WHERE r.rolname IN ('sms_notify_writer','sms_channel','sms_channel_definer',
                            'sms_channel_auth_verifier')
           OR (g.relname='alembic_version' AND r.rolname IN
                ('sms_send','sms_callback','sms_export','sms_scheduler'))
    UNION ALL
    SELECT jsonb_build_array('rel',o.relname,o.relkind,pg_get_userbyid(o.relowner),
        o.relrowsecurity,o.relforcerowsecurity,o.reloptions,
        ARRAY(SELECT acl::text FROM unnest(o.relacl) acl ORDER BY acl::text COLLATE "C"),
        CASE WHEN o.relkind='v' THEN pg_get_viewdef(o.oid) END)
    FROM objects o
    UNION ALL
    SELECT jsonb_build_array('att',o.relname,a.attnum,a.attname,format_type(a.atttypid,a.atttypmod),
        a.attnotnull,a.attidentity,a.attgenerated,
        ARRAY(SELECT acl::text FROM unnest(a.attacl) acl ORDER BY acl::text COLLATE "C"),
        pg_get_expr(d.adbin,d.adrelid))
    FROM objects o JOIN pg_catalog.pg_attribute a ON a.attrelid=o.oid
    LEFT JOIN pg_catalog.pg_attrdef d ON (d.adrelid,d.adnum)=(o.oid,a.attnum)
    WHERE a.attnum>0 AND NOT a.attisdropped
    UNION ALL
    SELECT jsonb_build_array('con',o.relname,k.conname,k.contype,k.convalidated,
        k.condeferrable,k.condeferred,k.confmatchtype,k.confupdtype,k.confdeltype,
        pg_get_constraintdef(k.oid))
    FROM objects o JOIN pg_catalog.pg_constraint k ON k.conrelid=o.oid
    UNION ALL
    SELECT jsonb_build_array('index',o.relname,i.indisvalid,i.indisready,
        pg_get_indexdef(i.indexrelid))
    FROM objects o JOIN pg_catalog.pg_index i ON i.indrelid=o.oid
    UNION ALL
    SELECT jsonb_build_array('trigger',o.relname,t.tgenabled,pg_get_triggerdef(t.oid))
    FROM objects o JOIN pg_catalog.pg_trigger t ON t.tgrelid=o.oid
    WHERE NOT t.tgisinternal
    UNION ALL
    SELECT jsonb_build_array('trigger','app',t.tgenabled,pg_get_triggerdef(t.oid))
    FROM pg_catalog.pg_trigger t WHERE t.tgrelid='public.app'::regclass
       AND t.tgname='notify_invalidate_app' AND NOT t.tgisinternal
    UNION ALL
    SELECT jsonb_build_array('policy',o.relname,x.polname,x.polcmd,x.polpermissive,
        ARRAY(SELECT CASE WHEN id=0 THEN 'PUBLIC' ELSE pg_get_userbyid(id) END
              FROM unnest(x.polroles) id ORDER BY 1),
        pg_get_expr(x.polqual,x.polrelid),pg_get_expr(x.polwithcheck,x.polrelid))
    FROM objects o JOIN pg_catalog.pg_policy x ON x.polrelid=o.oid
    UNION ALL
    SELECT jsonb_build_array('func',p.proname,pg_get_userbyid(p.proowner),
        ARRAY(SELECT acl::text FROM unnest(p.proacl) acl ORDER BY acl::text COLLATE "C"),
        p.prosecdef,p.proconfig,pg_get_functiondef(p.oid))
    FROM pg_catalog.pg_proc p WHERE p.pronamespace='public'::regnamespace
    AND p.prokind='f' AND (p.proname LIKE 'notify!_%' ESCAPE '!' OR p.proname IN
        ('lock_notify_authority','verify_channel_leg_live_auth','claim_channel_task',
         'renew_channel_lease','begin_channel_invoke','finish_channel_attempt',
         'reap_channel_attempt'))
)
SELECT encode(sha256(convert_to(string_agg(value::text,chr(10)
    ORDER BY value::text COLLATE "C"),'UTF8')),'hex') FROM components
"""


async def verify_foundation(connection: AsyncConnection) -> None:
    """先查完整的 51 行进度，再对比目录指纹，缺少任一证据都拒绝。"""
    manifest = load_manifest()
    rows = (await connection.execute(text(STEPS_QUERY), {"rev": NEW})).mappings()
    steps = tuple((r["step_no"], r["step_name"], r["ddl_sha256"]) for r in rows)
    if len(steps) != 51 or steps != manifest.steps:
        raise RuntimeError("notification foundation steps differ")
    if await connection.scalar(text(CATALOG_SQL)) != manifest.catalog:
        raise RuntimeError("notification foundation catalog differs")
