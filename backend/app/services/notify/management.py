"""实名、单操作、单事务的配置服务。只有已提交的新凭据可返回终端。"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import cast

from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.audit import AuditEvent, audited, insert_audit
from app.core.auth.admin_authorization import (
    AdminAuthorization,
    hold_admin_authorization,
    lock_admin_authorization,
)
from app.core.auth.jwt import JwtClaims
from app.core.auth.notify import denied, issue_key, key_digest, notify_pool
from app.core.auth.principal_context import audit_principal_scope
from app.core.errors import ApiError
from app.core.sensitive_text import PHONE_IN_TEXT
from app.notify.material import template_context
from app.notify.plan import digest, encode
from app.services.app_management import CallbackUrlValidator, InvalidAppConfig
from app.services.content_protection import decrypt_template_content
from app.services.crypto import KEY_VERSION_BYTES, get_crypto_service
from app.services.notify.config import (
    AdvancePolicy,
    Callback,
    Command,
    Credential,
    DisableTemplate,
    Handover,
    Policy,
    Revoke,
    Rotate,
    Template,
)
from app.services.template import VarSpec, render_template
from app.settings import get_settings


@contextmanager
def _translate_conflict() -> Iterator[None]:
    """拒绝过时代次及重复版本。其余故障仍抛给事务外层，不重试写入。"""
    try:
        yield
    except DBAPIError as exc:
        code = getattr(exc.orig, "sqlstate", None)
        if code in ("P0002", "40001", "23505"):
            raise ApiError(409, "STATE_CONFLICT", "配置版本或授权状态已变化", None) from None
        if code == "42501":
            raise denied() from None
        raise


def parameters(change: Command) -> dict[str, object]:
    """将二次认证绑定到全部输入，审计及令牌不含明文配置。"""
    return {"sha256": digest(change.model_dump(mode="json"))}


async def _seal_template(db: AsyncConnection, change: Template, dept: str) -> dict[str, object]:
    crypto = get_crypto_service()
    source = change.source
    variables = [v.model_dump(mode="json") for v in change.variables]
    specs = [VarSpec(v.pos, v.max_len) for v in change.variables]
    if change.channel == "sms":
        approved = (
            (
                await db.execute(
                    text("""
            SELECT t.content_enc,t.var_specs FROM sms_template t JOIN sms_sign s ON s.id=:sid
            WHERE t.id=:tid AND t.dept=:dept AND t.vendor_state='approved'
              AND s.vendor_state='approved' FOR SHARE OF t,s
        """),
                    {"tid": change.template_id, "sid": change.sign_id, "dept": dept},
                )
            )
            .mappings()
            .one_or_none()
        )
        if approved is None or (approved["var_specs"] or []) != [
            {"pos": v.pos, "max_len": v.max_len} for v in change.variables
        ]:
            raise denied()
        source = decrypt_template_content(crypto, approved["content_enc"], change.template_id)
    if source is None or PHONE_IN_TEXT.search(source):
        raise denied()
    render_template(source, specs, ["x" * v.max_len for v in change.variables])
    schema: dict[str, object] = {"variables": variables}
    if change.aliases:
        # 配置入口始终锁同一应用，历史同代别名不能改绑到底层新账号。
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k,0))"),
            {"k": f"notify.alias.{change.app_id}"},
        )
        aliases = [a.model_dump(mode="json") for a in change.aliases]
        if await db.scalar(
            text("""
            SELECT EXISTS (
                SELECT FROM notify_app_template_grant g
                CROSS JOIN LATERAL jsonb_array_elements(g.variable_schema->'aliases') x
                JOIN jsonb_array_elements(CAST(:aliases AS jsonb)) y
                ON x->>'alias_id'=y->>'alias_id' AND x->>'alias_version'=y->>'alias_version'
                WHERE g.app_id=:a AND g.channel=:channel AND x<>y
            )
        """),
            {"a": change.app_id, "channel": change.channel, "aliases": encode(aliases).decode()},
        ):
            raise denied()
        schema["aliases"] = aliases
    fingerprint = digest({"source": source, "schema": schema, "sign_id": change.sign_id})
    context = template_context(
        change.app_id,
        change.kind,
        change.template_id,
        change.version,
        change.channel,
        change.category,
        fingerprint,
    )
    packed = crypto.encrypt_bound_packed_text(source, context)
    return {
        "kind": change.kind,
        "schema": schema,
        "digest": fingerprint,
        "sealed": packed.hex(),
        "source_version": int.from_bytes(packed[:KEY_VERSION_BYTES], "big"),
    }


async def _callback(db: AsyncConnection, change: Callback) -> dict[str, object]:
    """仅引用既有应用配置的摘要。关闭回调时允许原 URL 或密文已被清除。"""
    row = (
        (
            await db.execute(
                text("""
        SELECT callback_url,callback_secret_enc FROM app WHERE id=:aid
    """),
                {"aid": change.app_id},
            )
        )
        .mappings()
        .one()
    )
    url = row["callback_url"]
    cipher = row["callback_secret_enc"]
    if change.enabled:
        # v2 启用时重读当前运行策略。密钥的解密及实际长度检查仍限定在投递时。
        if not url or not cipher:
            raise denied()
        allow = await db.scalar(
            text("SELECT value FROM sys_config WHERE key='callback_allow_cidrs'")
        )
        if not allow:
            raise denied()
        settings = get_settings()
        try:
            validator = CallbackUrlValidator(
                str(allow),
                deployment_allow_cidrs=settings.callback_egress_networks,
                deployment_allow_ports=settings.callback_egress_port_set,
                allow_http=settings.environment != "production",
            )
            await validator.validate_for_save(url)
        except InvalidAppConfig:
            raise denied() from None
    return {
        "url_digest": hashlib.sha256((url or "").encode()).hexdigest(),
        "cipher_digest": hashlib.sha256(cipher or b"").hexdigest(),
    }


async def _configure(db: AsyncConnection, actor: JwtClaims, change: Command) -> SecretStr | None:
    """同一连接上的签名人、请求摘要、事务号与受限函数互相校验。"""
    aid = change.app_id
    app = (
        (
            await db.execute(
                text("""
      SELECT dept,allowed_categories FROM app WHERE id=:aid AND status=1 FOR SHARE
    """),
                {"aid": aid},
            )
        )
        .mappings()
        .one_or_none()
    )
    if app is None:
        raise denied()
    spec = change.model_dump(
        mode="json", exclude={"op", "app_id", "source", "variables", "aliases", "ttl_seconds"}
    )
    spec["security_version"] = actor.security_version
    result = None
    if isinstance(change, Policy) and not set(change.categories) <= set(
        app["allowed_categories"].split(",")
    ):
        raise denied()
    if isinstance(change, (AdvancePolicy, Credential)):
        kind = await db.scalar(
            text("""
          SELECT kind FROM notify_principal WHERE app_id=:aid AND principal_id=:pid
            AND is_active AND owner_auth_generation=:gen
        """),
            {"aid": aid, "pid": change.principal_id, "gen": change.owner_generation},
        )
        if kind not in ("standard_service", "ai_agent"):
            raise denied()
        if isinstance(change, AdvancePolicy):
            if kind == "ai_agent" and (change.auto_sms or any(change.inline.values())):
                raise denied()
        else:
            key = issue_key(kind)
            result = SecretStr(key)
            now = cast(datetime, await db.scalar(text("SELECT transaction_timestamp()")))
            until = now.astimezone(timezone(timedelta(hours=8))) + timedelta(
                seconds=change.ttl_seconds
            )
            spec.update(prefix=key[:12], digest=key_digest(key), expires_at=until.isoformat())
    elif isinstance(change, Template):
        if change.category not in app["allowed_categories"].split(","):
            raise denied()
        spec.update(await _seal_template(db, change, app["dept"]))
    elif isinstance(change, DisableTemplate):
        spec["kind"] = change.kind
    elif isinstance(change, Callback):
        spec.update(await _callback(db, change))
    args = {"aid": aid, "actor": actor.account_id, "op": change.op, "spec": encode(spec).decode()}
    row = (
        await db.execute(
            text("""
        SELECT translate(pg_current_xact_id()::text,'0123456789','ghijklmnop') AS xid,
               translate(encode(sha256(convert_to(CAST(:spec AS jsonb)::text,'UTF8')),'hex'),
                  '0123456789','ghijklmnop') AS checksum
    """),
            {"spec": args["spec"]},
        )
    ).one()
    await insert_audit(
        db,
        AuditEvent(
            actor.principal,
            "notify.configure",
            "notify_app",
            str(aid),
            actor.role,
            "127.0.0.1",
            after={"op": change.op, "xid": row.xid, "digest": row.checksum},
        ),
    )
    with _translate_conflict():
        await db.execute(
            text("""
          SELECT public.notify_configure(:aid,:actor,:op,CAST(:spec AS jsonb))
        """),
            args,
        )
    return result


async def _credential(
    db: AsyncConnection, actor: JwtClaims, change: Rotate | Revoke
) -> SecretStr | None:
    """凭据摘要和轮换函数仅由鉴权角色访问，版本比较在持有行锁后执行。"""
    cid = change.credential_id
    kind = await db.scalar(
        text("""
      SELECT c.kind FROM notify_credential c JOIN notify_principal p
        ON (p.app_id,p.principal_id)=(c.app_id,c.principal_id) JOIN app a ON a.id=c.app_id
      WHERE c.app_id=:aid AND c.credential_id=:cid
        AND (:revoke OR (a.status=1 AND p.is_active))
    """),
        {"aid": change.app_id, "cid": cid, "revoke": isinstance(change, Revoke)},
    )
    if kind not in ("standard_service", "ai_agent"):
        raise denied()
    await insert_audit(
        db,
        AuditEvent(
            actor.principal,
            "notify." + change.op,
            "notify_credential",
            str(cid),
            actor.role,
            "127.0.0.1",
            after={"app_id": change.app_id},
        ),
    )
    if isinstance(change, Revoke):
        if await db.scalar(text("SELECT public.notify_revoke(:cid)"), {"cid": cid}) is not True:
            raise ApiError(409, "STATE_CONFLICT", "凭据已撤销", None)
        return None
    key = issue_key(kind)
    with _translate_conflict():
        await db.execute(
            text("""
           SELECT public.notify_rotate(:cid,:expected,:prefix,:digest,:version,:grace)
        """),
            {
                "cid": cid,
                "expected": change.expected,
                "prefix": key[:12],
                "digest": key_digest(key),
                "version": change.expected + 1,
                "grace": change.grace,
            },
        )
    return SecretStr(key)


@audited("notify.configure")
async def configure(
    actor: JwtClaims, change: Command, authorization: AdminAuthorization | None
) -> SecretStr | None:
    """交接只接受在职同部门审批人。其他配置需管理员单次强认证。"""
    with audit_principal_scope(actor.principal):
        if isinstance(change, Handover):
            if actor.role != "approver" or authorization is not None:
                raise denied()
            async with notify_pool("accept").begin() as db:
                valid = await db.scalar(
                    text("""
                    SELECT public.lock_business_authorization(
                      :id,:identity,:ver,:provider,'export','approver',:dept,:login)
                """),
                    {
                        "id": actor.account_id,
                        "identity": actor.identity_id,
                        "ver": actor.security_version,
                        "provider": actor.provider_code,
                        "dept": actor.dept,
                        "login": actor.login_name,
                    },
                )
                if valid is not True:
                    raise denied()
                return await _configure(db, actor, change)
        if (
            actor.role != "admin"
            or not authorization
            or not authorization.intent
            or (authorization != AdminAuthorization.from_claims(actor, authorization.intent))
        ):
            raise denied()
        target = str(change.app_id)
        args = parameters(change)
        if isinstance(change, (Rotate, Revoke)):
            async with notify_pool("auth").begin() as db:
                await lock_admin_authorization(
                    db,
                    authorization,
                    operation="notify_configure",
                    target=target,
                    parameters=args,
                    authority_lock="share",
                )
                return await _credential(db, actor, change)
        async with hold_admin_authorization(
            get_settings(),
            authorization,
            operation="notify_configure",
            target=target,
            parameters=args,
            engine=notify_pool("accept"),
        ) as db:
            return await _configure(db, actor, change)
