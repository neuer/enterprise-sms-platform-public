"""独立通知身份。不能从请求体、v1 账号或浏览器会话推导凭据。"""

from __future__ import annotations

import hmac
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request

from app.core.apikey import (
    APP_SEND_POLICY_COLUMNS,
    ApiAppContext,
    _enforce_ip_allowlist,
    app_context_from_send_policy,
    load_app_send_policy,
)
from app.core.auth.accounts import ApplicationPrincipal
from app.core.auth.principal_context import bind_audit_principal
from app.core.errors import ApiError
from app.core.runtime_resources import ManagedAsyncEngine, database_engine
from app.notify.envelope import mounted_key
from app.notify.plan import encode
from app.settings import get_settings

Scope = Literal["discover", "templates", "preview", "send", "query", "capabilities:health"]
Kind = Literal["standard_service", "ai_agent"]
Protocol = Literal["rest", "mcp"]
PREFIXES = {"standard_service": "ql2_svc_", "ai_agent": "ql2_agt_"}
_FORMAT = re.compile(r"ql2_(svc|agt)_[0-9a-f]{64}")
_PEPPER = Path("/run/secrets/notify_credential_pepper")
_COLUMNS = ", ".join("a." + x.strip() for x in APP_SEND_POLICY_COLUMNS.split(","))
_LOOKUP = text(f"""
SELECT {_COLUMNS}, p.principal_id,p.kind,p.owner_account_id,p.owner_auth_generation,
 p.host_issuer,p.require_initiator,c.credential_id,c.policy_id,c.scopes,c.credential_daily_sms_cap,
 c.key_hash,c.cred_hash_version,c.prev_key_hash,c.prev_cred_hash_version,
 c.prev_key_expires_at>clock_timestamp() AS prev_live,
 c.expires_at<=c.created_at+interval '900 seconds' AS short_lived,
 v.version, v.allowed_channels,v.allowed_categories AS policy_categories,v.allowed_lanes,
 v.allowed_email_domains,v.allowed_link_domains,v.allow_service_auto_sms,
 v.auto_approval_free_limit,v.max_recipients_per_order,v.principal_auto_sms_daily_segments,v.allow_inline_map
FROM public.notify_credential c
JOIN public.app a ON a.id=c.app_id
JOIN public.notify_principal p ON (p.app_id,p.principal_id,p.kind,p.active_policy_id)=
  (c.app_id,c.principal_id,c.kind,c.policy_id)
JOIN public.user_account u ON u.id=p.owner_account_id AND u.dept=a.dept
JOIN public.notify_policy_active b ON (b.app_id,b.policy_id)=(a.id,c.policy_id)
JOIN public.notify_credential_policy v
 ON (v.app_id,v.policy_id,v.version)=(a.id,c.policy_id,b.active_version)
WHERE c.key_hash_algorithm='hmac-sha256-v2' AND c.revoked_at IS NULL
 AND c.expires_at>clock_timestamp()
 AND p.is_active AND a.status=1 AND u.status=1 AND u.dept<>''
 AND ((c.key_prefix=:prefix AND c.key_hash=:digest)
      OR (c.prev_key_prefix=:prefix AND c.prev_key_hash=:digest
         AND c.prev_key_expires_at>clock_timestamp()))
LIMIT 2
""")


def notify_pool(role: Literal["accept", "auth"]) -> ManagedAsyncEngine:
    """只选择固定的两个角色，共享进程资源注册、签名上下文和关闭流程。"""
    if role not in ("accept", "auth"):
        raise ValueError("unknown notification role")
    return database_engine(get_settings().database_url_for(role), component=f"notify-{role}")


def denied() -> ApiError:
    return ApiError(403, "FORBIDDEN", "通知权限不足或已变更", None)


def unrecognized() -> ApiError:
    return ApiError(401, "UNAUTHORIZED", "通知凭据无效", None)


def raw_credential(request: Request, protocol: Protocol) -> str:
    """按原始头计数，防止代理折叠、重复或混合认证。"""
    candidates = [
        (name.lower(), value)
        for name, value in request.headers.raw
        if name.lower() in (b"x-api-key", b"authorization")
    ]
    if len(candidates) != 1:
        raise unrecognized()
    name, value = candidates[0]
    if protocol == "mcp" and name == b"authorization" and value[:7].lower() == b"bearer ":
        value = value[7:]
    elif protocol != "rest" or name != b"x-api-key":
        raise unrecognized()
    if len(value) != 72 or not value.isascii() or not _FORMAT.fullmatch(value.decode("ascii")):
        raise unrecognized()
    return value.decode("ascii")


def key_digest(key: str) -> str:
    """固定用途的部署文件与随机凭据生成认证摘要。"""
    return hmac.digest(mounted_key(_PEPPER), b"notify-v2\0" + key.encode("ascii"), "sha256").hex()


def issue_key(kind: Kind) -> str:
    return PREFIXES[kind] + secrets.token_hex(32)


@dataclass(frozen=True, slots=True)
class Subject:
    app: ApiAppContext
    principal_id: UUID
    kind: Kind
    owner: int
    generation: int
    credential_id: UUID
    credential_version: int
    policy_id: UUID
    policy_version: int
    scopes: frozenset[str]
    issuer: str | None
    initiator_required: bool
    channels: frozenset[str]
    categories: frozenset[str]
    lanes: frozenset[str]
    email_domains: frozenset[str]
    link_domains: frozenset[str]
    auto_sms: bool
    free_limit: int
    max_recipients: int
    daily_segments: int
    daily_cap: int | None
    inline: dict[str, object]
    protocol: Protocol = "rest"

    @property
    def identity(self) -> ApplicationPrincipal:
        return ApplicationPrincipal(self.app.app_id, self.app.name, self.app.dept)

    @property
    def host_required(self) -> bool:
        return self.kind == "ai_agent" or self.initiator_required

    def require(self, scope: Scope) -> None:
        if scope not in self.scopes:
            raise denied()


async def authenticate(request: Request, protocol: Protocol, scope: Scope) -> Subject:
    """REST 入口及显式 scope 的协议调用。"""
    actor = await _authenticate(request, protocol)
    actor.require(scope)
    return actor


async def authenticate_bearer(request: Request) -> Subject:
    """顶层协议握手只认证身份。解码工具后逐项授权。"""
    return await _authenticate(request, "mcp")


async def _authenticate(request: Request, protocol: Protocol) -> Subject:
    """只向鉴权角色传入前缀与摘要，要求精确匹配一条有效记录。"""
    key = raw_credential(request, protocol)
    digest = key_digest(key)
    async with notify_pool("auth").connect() as db:
        rows = (await db.execute(_LOOKUP, {"prefix": key[:12], "digest": digest})).mappings().all()
    if len(rows) != 1:
        raise unrecognized()
    row = rows[0]
    if (
        row["kind"] not in PREFIXES
        or not key.startswith(PREFIXES[row["kind"]])
        or (protocol == "mcp" and row["short_lived"] is not True)
    ):
        raise unrecognized()
    if hmac.compare_digest(row["key_hash"], digest):
        version = row["cred_hash_version"]
    elif row["prev_live"] is True and hmac.compare_digest(row["prev_key_hash"] or "", digest):
        version = row["prev_cred_hash_version"]
    else:
        raise unrecognized()
    app = app_context_from_send_policy(load_app_send_policy(row))
    _enforce_ip_allowlist(request, app)
    actor = Subject(
        app,
        row["principal_id"],
        row["kind"],
        row["owner_account_id"],
        row["owner_auth_generation"],
        row["credential_id"],
        version,
        row["policy_id"],
        row["version"],
        frozenset(row["scopes"]),
        row["host_issuer"],
        row["require_initiator"],
        frozenset(row["allowed_channels"]),
        frozenset(row["policy_categories"]) & app.allowed_categories,
        frozenset(row["allowed_lanes"]),
        frozenset(row["allowed_email_domains"]),
        frozenset(row["allowed_link_domains"]),
        row["allow_service_auto_sms"],
        row["auto_approval_free_limit"],
        row["max_recipients_per_order"],
        row["principal_auto_sms_daily_segments"],
        row["credential_daily_sms_cap"],
        row["allow_inline_map"],
        protocol,
    )
    bind_audit_principal(actor.identity)
    return actor


async def lock_subject(
    db: AsyncConnection,
    actor: Subject,
    scope: Scope,
    *,
    paid: bool = False,
    templates: tuple[dict[str, object], ...] = (),
    initiator: int | None = None,
) -> None:
    """在受理事务中按授权顺序复核主体与原始来源约束，持锁到提交。"""
    actor.require(scope)
    try:
        await db.execute(
            text("""
            SELECT public.notify_lock_admission(:aid,:pid,:cid,:gen,:cv,:pol,:pv,:scope,
                :paid,CAST(:templates AS jsonb),:initiator)
            """),
            {
                "aid": actor.app.app_id,
                "pid": actor.principal_id,
                "cid": actor.credential_id,
                "gen": actor.generation,
                "cv": actor.credential_version,
                "pol": actor.policy_id,
                "pv": actor.policy_version,
                "scope": scope,
                "paid": paid,
                "templates": encode(list(templates)).decode(),
                "initiator": initiator,
            },
        )
        row = (
            (
                await db.execute(
                    text(f"SELECT {_COLUMNS} FROM app a WHERE a.id=:aid AND a.status=1 FOR SHARE"),
                    {"aid": actor.app.app_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        if row is None or app_context_from_send_policy(load_app_send_policy(row)) != actor.app:
            raise denied()
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) in ("42501", "P0002"):
            raise denied() from None
        raise
