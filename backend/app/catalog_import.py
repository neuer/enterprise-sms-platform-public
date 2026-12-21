"""仅在新基线空目录中恢复已核准的签名、模板及首个业务应用策略。"""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.catalog_bundle import Catalog, Policy, high_watermarks, read_catalog, unseal
from app.core.audit import AuditEvent, audited, insert_audit
from app.core.auth.admin_authorization import AdminAuthorization, hold_admin_authorization
from app.core.auth.jwt import JwtClaims
from app.first_app_cli import CONSOLE_IP
from app.notify import release
from app.services.admin_step_up import AdminIntent, admin_intent
from app.services.app_management import AppManagementService, AppUpdate
from app.services.catalog_source import CONFIG_KEY, SOURCE_ACCESS_SQL, SOURCE_NOTE
from app.services.crypto import CryptoService, EncryptionContext
from app.settings import get_settings


@dataclass(frozen=True, repr=False, slots=True)
class Transfer:
    """冻结密文和独立接收材料。进入写事务时再次验签并重建载荷。"""

    blob: bytes
    target_key: bytes
    batch: bytes
    expected: bytes

    def decode(self) -> Catalog:
        return unseal(
            self.blob, target_key=self.target_key, batch=self.batch, expected=self.expected,
        )

    def parameters(self) -> dict[str, str]:
        return {"sha256": hashlib.sha256(self.blob).hexdigest()}

    def intent(self) -> AdminIntent:
        return admin_intent("catalog_import", "first-app", self.parameters())


async def _target_policy(
    db: AsyncConnection, policy: Policy, service: AppManagementService,
) -> Policy:
    """核对已登记原 Key 的唯一应用。仅允许给原空白名单补充明确来源。"""
    row = (await db.execute(text("""
        SELECT id,name,dept,allowed_categories,daily_quota,allowed_ips,status,admission_exempt_note,
               api_key_hash_algorithm,api_key_hash_version,api_key_prev_hash IS NOT NULL AS grace,
               callback_url IS NOT NULL OR callback_secret_enc IS NOT NULL
                 OR callback_report_enabled AS callback,
               ip_allowlist_exempt_until IS NOT NULL OR unlimited_quota_exempt_until IS NOT NULL
                 OR allow_market_api_bulk AS expanded
        FROM app WHERE usage_subject_kind='api_app' FOR UPDATE
    """))).mappings().one()
    enrolled = await db.scalar(text("""
        SELECT EXISTS(SELECT 1 FROM audit_log WHERE action='app_create' AND object_type='app'
            AND object_id=:app AND after_val->>'key_source'='existing')
        AND NOT EXISTS(SELECT 1 FROM audit_log WHERE object_type='app' AND object_id=:app
            AND action IN ('app_rotate_key','app_disable','app_update'))
    """), {"app": str(row["id"])})
    categories = frozenset(policy.allowed_categories.split(","))
    addresses = tuple(row["allowed_ips"])
    if (
        not enrolled or row["status"] != 1 or row["api_key_hash_algorithm"] != "api_pepper"
        or row["api_key_hash_version"] is None or row["grace"] or row["callback"] or row["expanded"]
        or row["name"] != policy.name or row["dept"] != policy.dept
        or row["daily_quota"] != policy.daily_quota
        or row["allowed_categories"] != ",".join(sorted(categories))
        or (not addresses and row["admission_exempt_note"] != SOURCE_NOTE)
        or (policy.allowed_ips and service._normalize_allowed_ips(policy.allowed_ips) != addresses)
    ):
        raise ValueError("unexpected enrolled application")
    config = AppUpdate(
        dept=policy.dept, allowed_categories=categories, daily_quota=policy.daily_quota,
        admission_exempt_note=row["admission_exempt_note"],
        allowed_ips=addresses, rate_limit_per_min=policy.rate_limit_per_min,
        default_sign=policy.default_sign, blacklist_check=policy.blacklist_check,
        freq_override=policy.freq_override,
    )
    values = await service._config_values(config, catalog_source=not addresses)
    if tuple(values["allowed_ips"]) != addresses:
        raise ValueError("noncanonical allowlist")
    return policy.model_copy(update={
        "allowed_ips": list(addresses), "allowed_categories": values["allowed_categories"],
    })


async def _write_entries(db: AsyncConnection, catalog: Catalog, crypto: CryptoService) -> None:
    """在原 ID 下重新加密。直接恢复厂商映射，不走会创建绑定任务的新建流程。"""
    await db.execute(text("""
        INSERT INTO sms_sign(id,name,vendor_sign_id,vendor_state,vendor_reject_reason,
                             created_by,created_at)
        VALUES (:id,:name,:vendor_sign_id,:vendor_state,:vendor_reject_reason,
                :created_by,:created_at)
    """), [row.model_dump() for row in catalog.signs])
    for template in catalog.templates:
        params = template.model_dump(exclude={"name", "content"})
        params["var_specs"] = (
            None if template.var_specs is None else json.dumps(template.var_specs)
        )
        for field, value in (("name", template.name), ("content", template.content)):
            column = field + "_enc"
            params[column] = crypto.encrypt_bound_packed_text(value, EncryptionContext(
                domain="sms-template-" + field, table="sms_template", column=column,
                object_id=str(template.id),
            ))
        await db.execute(text("""
            INSERT INTO sms_template(id,name_enc,content_enc,var_specs,dept,vendor_template_id,
                                     vendor_state,vendor_reject_reason,created_by,
                                     created_at,updated_at)
            VALUES (:id,:name_enc,:content_enc,CAST(:var_specs AS jsonb),:dept,:vendor_template_id,
                    :vendor_state,:vendor_reject_reason,:created_by,:created_at,:updated_at)
        """), params)
    policy = catalog.policy
    await db.execute(text("""
        UPDATE app SET default_sign=:default_sign,rate_limit_per_min=:rate,
               blacklist_check=:check, freq_override=CAST(:freq AS jsonb),updated_at=now()
        WHERE name=:name AND usage_subject_kind='api_app'
    """), {
        "name": policy.name, "default_sign": policy.default_sign, "rate": policy.rate_limit_per_min,
        "check": policy.blacklist_check,
        "freq": json.dumps(policy.freq_override) if policy.freq_override is not None else None,
    })


async def _protect_requests(db: AsyncConnection, catalog: Catalog) -> None:
    """用目标应用 ID 保留旧键至源端原到期时间，无本地批次，不生成 Outbox。"""
    if not catalog.protected:
        return
    await db.execute(text("""
        INSERT INTO idempotency_claim(
            scope_kind,scope_id,biz_id,token,fingerprint,fingerprint_format_version,
            generation,expires_at,state,result_expires_at
        ) SELECT 'app',a.id::text,:biz_id,:token,'',1,1,:expires,'active',:expires
          FROM app a WHERE a.name=:name AND a.usage_subject_kind='api_app'
    """), [{
        "name": catalog.policy.name, "biz_id": request.biz_id, "expires": request.expires_at,
        "token": secrets.token_hex(16),
    } for request in catalog.protected])


async def _advance(db: AsyncConnection, catalog: Catalog) -> None:
    """仅使用业务角色已有的 nextval 权限。失败重试允许出现序列空洞，禁止回拨。"""
    sign, template = await high_watermarks(db)
    if sign < catalog.sign_high:
        await db.execute(text("""
            SELECT max(nextval('sms_sign_id_seq')) FROM generate_series(1, CAST(:n AS int))
        """), {"n": catalog.sign_high - sign})
    if template < catalog.template_high:
        await db.execute(text("""
            SELECT max(nextval('sms_template_id_seq')) FROM generate_series(1, CAST(:n AS int))
        """), {"n": catalog.template_high - template})


async def _verify(
    db: AsyncConnection, catalog: Catalog, crypto: CryptoService, policy: Policy,
) -> None:
    """以实际持久化结果反向解密核对，包括高位、厂商映射与全部元数据。"""
    actual = await read_catalog(db, crypto, policy.name)
    unrestricted = await db.scalar(text(
        f"SELECT {SOURCE_ACCESS_SQL} FROM app WHERE name=:name"
    ), {"name": policy.name})
    expected_access = not policy.allowed_ips
    if unrestricted is not expected_access:
        raise ValueError("catalog source verification failed")
    claims = (await db.execute(text("""
        SELECT q.biz_id,q.expires_at FROM idempotency_claim q
        JOIN app a ON q.scope_kind='app' AND q.scope_id=a.id::text
        WHERE a.name=:name AND q.state='active' AND q.expires_at=q.result_expires_at
          AND q.batch_id IS NULL AND q.fingerprint='' AND q.generation=1
    """), {"name": policy.name})).all()
    if {row.biz_id: row.expires_at for row in claims} != {
        r.biz_id: r.expires_at for r in catalog.protected
    }:
        raise ValueError("request protection mismatch")
    if (
        actual.policy != policy or actual.signs != catalog.signs
        or actual.templates != catalog.templates or actual.sign_high < catalog.sign_high
        or actual.template_high < catalog.template_high
    ):
        raise ValueError("catalog verification failed")


@audited("catalog_import")
async def restore_catalog(
    transfer: Transfer, actor: JwtClaims, service: AppManagementService,
    authorization: AdminAuthorization,
) -> bool:
    """重认证、目录互斥、审计和业务写入共用事务。相同批次只能复核。"""
    if authorization != AdminAuthorization.from_claims(actor, transfer.intent()):
        raise ValueError("authorization mismatch")
    async with hold_admin_authorization(
        get_settings(), authorization, operation="catalog_import", target="first-app",
        parameters=transfer.parameters(),
    ) as db:
        catalog = transfer.decode()
        await db.execute(text("SET LOCAL lock_timeout='5s'"))
        await db.execute(text("SET LOCAL statement_timeout='30s'"))
        head = (await db.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
        if head not in (release.OLD, release.NEW):
            raise ValueError("unexpected target")
        if head == release.NEW:
            await release.verify_foundation(db)
        await db.execute(text(
            "SELECT pg_advisory_xact_lock(hashtext('sms-platform:first-api-app'))"
        ))
        await db.execute(text(
            "LOCK TABLE app,sms_sign,sms_template,sms_batch,outbox_event,idempotency_claim "
            "IN SHARE ROW EXCLUSIVE MODE"
        ))
        policy = await _target_policy(db, catalog.policy, service)
        if await db.scalar(text("""
            SELECT EXISTS (SELECT 1 FROM sms_batch) OR EXISTS (
                SELECT 1 FROM outbox_event WHERE task_name IN (
                    'app.tasks.bind_sign','app.tasks.bind_template',
                    'app.tasks.adopt_sign','app.tasks.sync_template'))
        """)):
            raise ValueError("target already in use")
        prior = (await db.execute(text("""
            SELECT object_id FROM audit_log WHERE action='catalog_import'
        """))).scalars().all()
        receipt = transfer.expected.hex().translate(str.maketrans("0123456789", "ghijklmnop"))
        if prior:
            if list(prior) != [receipt]:
                raise ValueError("different transfer already applied")
            await _verify(db, catalog, service.crypto, policy)
            return False
        if await db.scalar(text(
            "SELECT EXISTS(SELECT 1 FROM sms_sign) OR EXISTS(SELECT 1 FROM sms_template) "
            "OR EXISTS(SELECT 1 FROM idempotency_claim)"
        )):
            raise ValueError("target catalog is not empty")
        await _write_entries(db, catalog, service.crypto)
        if not policy.allowed_ips:
            # 源名单与经二次认证登记的目标名单均为空。只允许这笔首次导入创建授权。
            await db.execute(text("""
                INSERT INTO sys_config(key,value,value_type,description,updated_by)
                SELECT :key,id::text,'int',:note,:actor FROM app
                WHERE name=:name AND usage_subject_kind='api_app'
            """), {
                "key": CONFIG_KEY, "name": policy.name, "note": SOURCE_NOTE,
                "actor": actor.username,
            })
        await _protect_requests(db, catalog)
        await _advance(db, catalog)
        await _verify(db, catalog, service.crypto, policy)
        await insert_audit(db, AuditEvent(
            principal=actor.principal, role="admin", ip=CONSOLE_IP, action="catalog_import",
            object_type="catalog", object_id=receipt,
            after={
                "sign_count": len(catalog.signs), "template_count": len(catalog.templates),
                "protected_count": len(catalog.protected),
                **({"catalog_unrestricted_source": True} if not policy.allowed_ips else {}),
            },
        ))
        return True
