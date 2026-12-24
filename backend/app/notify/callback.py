"""受限回调的领取、授权和响应确认。只有已提交且未过期的 begin 才能投递。"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from time import monotonic
from typing import Literal
from uuid import UUID

from cryptography.exceptions import InvalidTag
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.channels.reference import Reference
from app.core.runtime_resources import ManagedAsyncEngine
from app.notify.callback_wire import encode, version
from app.services.app_management import ApprovedCallbackTarget, InvalidAppConfig
from app.services.callback import CallbackHttpError, CallbackTransport, OutboundValidator
from app.services.callback_authority import lock_callback_authority
from app.services.crypto import CryptoService, EncryptionContext

type Operation = Literal["ack", "retry", "permanent", "reap"]
type Decision = Literal["ack", "retry", "permanent"]
_CLAIM = text("""
    SELECT notify_callback_step('claim',resource_id) FROM notify_outbox
     WHERE id=:id AND kind='notify_callback' AND status IN ('leased','published')
       AND task_seq=1 AND resource_id=:resource_id AND generation=:generation
""")
_STEP = text("SELECT notify_callback_step(:op,:id,:lid,:epoch)")
_BEGIN = text("""
    SELECT statement_timestamp() AS db_time,
        notify_callback_step('begin',:id,:lid,:epoch,:cv,:kv,:url_hash,:cipher_hash) AS ticket
""")
_APP = text("SELECT name,status,callback_url,callback_secret_enc FROM app WHERE id=:aid")


@dataclass(frozen=True, slots=True)
class Claim:
    task: UUID
    token: UUID
    epoch: int
    app_id: int
    config_version: int
    key_version: int

    def params(self) -> dict[str, object]:
        return {"id": self.task, "lid": self.token, "epoch": self.epoch}


@dataclass(frozen=True, slots=True, repr=False)
class Mandate:
    claim: Claim
    ticket: Mapping[str, object]
    url: str
    sealed: bytes
    app_name: str
    deadline: float


async def take(engine: ManagedAsyncEngine, ref: Reference) -> Claim | None:
    """在回调角色的行级权限内验证完整工作引用，取得不可复用的租约。"""
    async with engine.begin() as db:
        data = await db.scalar(_CLAIM, ref.wire())
        if not isinstance(data, dict) or data.get("decision") != "claimed":
            return None
        return Claim(
            ref.resource_id,
            UUID(data["lease_id"]),
            version(data["lease_epoch"]),
            version(data["app_id"]),
            version(data["config_version"]),
            version(data["callback_key_version"]),
        )


async def begin(engine: ManagedAsyncEngine, claim: Claim) -> Mandate | None:
    """采用既有应用配置互斥锁。只携带相同配置和密文下的本次投递票据。"""
    start = monotonic()
    async with engine.begin() as db:
        await lock_callback_authority(db, claim.app_id)
        target = (await db.execute(_APP, {"aid": claim.app_id})).one()
        url = target.callback_url or ""
        cipher = bytes(target.callback_secret_enc or b"")
        row = (
            await db.execute(
                _BEGIN,
                {
                    **claim.params(),
                    "cv": claim.config_version,
                    "kv": claim.key_version,
                    "url_hash": hashlib.sha256(url.encode()).hexdigest(),
                    "cipher_hash": hashlib.sha256(cipher).hexdigest(),
                },
            )
        ).one()
        ticket = row.ticket
        if ticket.get("decision") != "invoke":
            return None
        if target.status != 1 or ticket["body"]["task_id"] != str(claim.task):
            raise RuntimeError("callback authority unavailable")
        deadline = (
            start + (datetime.fromisoformat(ticket["lease_until"]) - row.db_time).total_seconds()
        )
        mandate = Mandate(claim, ticket, url, cipher, target.name, deadline)
    return mandate


async def apply(
    db: AsyncConnection, operation: Operation, task: UUID, lease: Claim | None = None
) -> str:
    if (operation == "reap") != (lease is None) or (lease and lease.task != task):
        raise ValueError("callback operation mismatch")
    data = await db.scalar(
        _STEP,
        {
            "op": operation,
            "id": task,
            "lid": lease.token if lease else None,
            "epoch": lease.epoch if lease else None,
        },
    )
    return str(data["decision"])


async def attempt(
    m: Mandate,
    crypto: CryptoService,
    validator: OutboundValidator,
    transport: CallbackTransport,
    budget: float,
) -> Decision:
    """沿用内网 CIDR、部署出口、DNS 与 TLS 边界，禁止重定向。"""
    try:
        left = min(budget, m.deadline - monotonic())
        if left <= 0:
            return "retry"
        async with asyncio.timeout(left):
            dest = await validator.validate_for_outbound(m.url)
            if not isinstance(dest, ApprovedCallbackTarget) or not dest.addresses:
                return "permanent"
            secret = crypto.decrypt_bound_packed_text(
                m.sealed,
                EncryptionContext(
                    domain="callback-secret",
                    table="app",
                    column="callback_secret_enc",
                    object_id=m.app_name,
                ),
            )
            raw, headers = encode(m.ticket, secret.encode())
            remaining = min(budget, m.deadline - monotonic())
            if remaining <= 0:
                return "retry"
            status = await transport.post(
                url=dest.url,
                raw_body=raw,
                headers=headers,
                timeout_s=remaining,
                follow_redirects=False,
                approved_ips=dest.addresses,
                original_hostname=dest.hostname,
            )
            return "ack" if 200 <= status < 300 else "retry"
    except (InvalidAppConfig, ValueError, InvalidTag, TypeError):
        return "permanent"
    except (OSError, TimeoutError, CallbackHttpError, RuntimeError):
        return "retry"


async def deliver(
    engine: ManagedAsyncEngine,
    ref: Reference,
    crypto: CryptoService,
    validator: OutboundValidator,
    transport: CallbackTransport,
    budget: float,
) -> str:
    """各阶段事务隔离，提交结果丢失仅由调度回收。"""
    claim = await take(engine, ref)
    if not claim:
        return "skip"
    permit = await begin(engine, claim)
    if not permit:
        return "stopped"
    outcome = await attempt(permit, crypto, validator, transport, budget)
    async with engine.begin() as db:
        return await apply(db, outcome, claim.task, claim)
