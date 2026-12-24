"""D132 隔离恢复。标准输入只传擦除凭单或随机探针，标准输出不传业务材料。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO, cast
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from app.notify import release
from app.notify.envelope import CHANNEL, Envelope, mounted_key, seal, target_aad, unseal
from app.notify.plan import decode, encode
from app.settings import get_settings

PUBLIC = Path("/run/secrets/channel_endpoint_public_key")
PRIVATE = Path("/run/secrets/channel_endpoint_private_key")
DRILL = re.compile(r"sms_restore_drill_[a-z0-9_]{6,45}")
DIGEST = re.compile(r"[a-f0-9]{64}")
ROLE_SQL = """
SELECT current_database()=:db AND session_user=:actor AND current_user=session_user
   AND (SELECT count(*)=3 AND bool_and(NOT rolcanlogin AND NOT rolbypassrls AND NOT rolsuper
       AND NOT rolcreatedb AND NOT rolcreaterole AND NOT rolreplication AND NOT rolinherit)
       FROM pg_catalog.pg_roles WHERE rolname IN
       ('sms_channel_definer','sms_channel_auth_verifier','sms_notify_writer'))
   AND NOT has_table_privilege('sms_channel','public.audit_log',
         'INSERT,UPDATE,DELETE,TRUNCATE,SELECT')
   AND (SELECT count(*)=8 AND bool_and(rolcanlogin AND NOT rolsuper AND NOT rolbypassrls
        AND NOT rolinherit AND NOT rolcreatedb AND NOT rolcreaterole AND NOT rolreplication)
        FROM pg_catalog.pg_roles WHERE rolname IN ('sms_channel','sms_accept','sms_send',
          'sms_export','sms_auth','sms_callback','sms_metrics','sms_scheduler'))
   AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members m
      JOIN pg_catalog.pg_roles r ON r.oid IN (m.roleid,m.member)
      WHERE r.rolname IN ('sms_channel','sms_channel_definer','sms_channel_auth_verifier',
                          'sms_notify_writer'))
"""


def inventory(stream: BinaryIO, db: str, digest: str) -> Iterator[tuple[UUID, int]]:
    """清单由宿主在源库只读快照内生成。核首尾、绑定、排序、计数及每条策略版本。"""
    if DRILL.fullmatch(db) is None or DIGEST.fullmatch(digest) is None:
        raise ValueError("recovery binding")
    header = stream.readline(256).decode("ascii")
    match = re.fullmatch(f"d132-v1 {db} {digest} (0|[1-9][0-9]{{0,12}})\n", header)
    if match is None:
        raise ValueError("missing erasure inventory")
    count = int(match[1])
    previous = 0
    for _ in range(count):
        line = stream.readline(96).decode("ascii")
        item = re.fullmatch(r"([0-9a-f-]{36}) ([1-9][0-9]{0,18})\n", line)
        if item is None:
            raise ValueError("malformed erasure inventory")
        uid = UUID(item[1])
        if str(uid) != item[1] or uid.int <= previous or int(item[2]) > 2**63 - 1:
            raise ValueError("invalid erasure order")
        previous = uid.int
        yield uid, int(item[2])
    if stream.readline(64) != f"end {count}\n".encode() or stream.read(1):
        raise ValueError("incomplete erasure inventory")


async def replay(c: AsyncConnection, db: str, digest: str, stream: BinaryIO) -> dict[str, object]:
    """单个恢复事务重放，清单不完整、保护令未解除或状态无法证明时整笔回滚。"""
    await release.verify_foundation(c)
    count = 0
    erased = 0
    absent = 0
    for uid, policy in inventory(stream, db, digest):
        count += 1
        params = {"id": uid, "ver": policy}
        lookup = text(
            "SELECT payload_erased_at IS NOT NULL FROM public.notify_order WHERE order_id=:id"
        )
        prior = await c.scalar(lookup, params)
        if prior is None:
            absent += 1
            continue
        if not prior:
            if not await c.scalar(text("SELECT public.notify_erase_payload(:id,:ver)"), params):
                raise ValueError("erasure blocked")
            erased += 1
        if await c.scalar(lookup, params) is not True:
            raise ValueError("erasure receipt missing")
    return dict(database=db, snapshot_sha256=digest, inventory=count, erased=erased, absent=absent)


def _aad(receipt: dict[str, object]) -> bytes:
    context = dict(
        aad_version=1,
        app_id=1,
        order_id=receipt["database"],
        leg_id=receipt["snapshot_sha256"],
        channel="wecom_app",
        provider_bucket_id="restore",
        recipient_ref=hashlib.sha256(encode(receipt)).hexdigest(),
        policy_version=1,
        owner_auth_generation=1,
        enc_key_version=1,
        key_id="probe",
    )
    return target_aad(context)


def challenge(receipt: dict[str, object], public: X25519PublicKey) -> bytes:
    """API 用目标公钥封装随机值，且在同一进程中证明公钥不能解密。"""
    nonce = os.urandom(32)
    aad = _aad(receipt)
    sealed = seal(public, nonce, aad, CHANNEL)
    try:
        unseal(cast(X25519PrivateKey, public), sealed, aad, CHANNEL)
    except TypeError:
        return encode(
            dict(
                receipt=receipt,
                challenge=[v.hex() for v in sealed],
                proof=hashlib.sha256(nonce).hexdigest(),
            )
        )
    raise ValueError("API was able to unseal")


def verify(raw: bytes, db: str, digest: str, private: X25519PrivateKey) -> dict[str, object]:
    """通道进程只返回绑定数据库和快照的探针结果。"""
    doc = decode(raw, 4096)
    if not isinstance(doc, dict) or set(doc) != {"receipt", "challenge", "proof"}:
        raise ValueError("invalid challenge")
    receipt = doc["receipt"]
    if (
        not isinstance(receipt, dict)
        or receipt.get("database") != db
        or receipt.get("snapshot_sha256") != digest
    ):
        raise ValueError("invalid challenge binding")
    envelope = Envelope(*(bytes.fromhex(v) for v in doc["challenge"]))
    nonce = unseal(private, envelope, _aad(receipt), CHANNEL)
    if not hmac.compare_digest(hashlib.sha256(nonce).hexdigest(), doc["proof"]):
        raise ValueError("channel probe mismatch")
    return {**receipt, "roles": 8, "owners": 3, "private_open": True, "public_denied": True}


async def main() -> None:
    """固定的一次性 Compose 入口，不接受主库、外部凭据、动态查询或启用中的业务开关。"""
    mode, digest = sys.argv[1:]
    settings = get_settings()
    db = settings.db_name
    if (
        os.environ.get("DRILL_ENV") != "1"
        or DRILL.fullmatch(db) is None
        or DIGEST.fullmatch(digest) is None
        or any(settings.notify_flags.values())
        or (mode, settings.sms_component, settings.db_runtime_role)
        not in {("seal", "api", "accept"), ("open", "channel", "channel")}
    ):
        raise ValueError("unsafe notification drill")
    role = "sms_accept" if mode == "seal" else "sms_channel"
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        async with engine.begin() as c:
            if await c.scalar(text(ROLE_SQL), {"db": db, "actor": role}) is not True:
                raise ValueError("role mismatch")
            if mode == "seal":
                if await asyncio.to_thread(PRIVATE.exists):
                    raise ValueError("unexpected channel private key")
                row = (await c.execute(text(release.HEAD_QUERY))).mappings().one()
                if release.unique_revision(row["cnt"], row["rev"]) != release.NEW:
                    raise ValueError("unexpected migration")
                receipt = await replay(c, db, digest, sys.stdin.buffer)
                result = challenge(receipt, X25519PublicKey.from_public_bytes(mounted_key(PUBLIC)))
            else:
                if await asyncio.to_thread(PUBLIC.exists):
                    raise ValueError("unexpected API key mount")
                result = encode(
                    verify(
                        sys.stdin.buffer.read(4097),
                        db,
                        digest,
                        X25519PrivateKey.from_private_bytes(mounted_key(PRIVATE)),
                    )
                )
        sys.stdout.buffer.write(result)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        print("isolated notification recovery failed", type(exc).__name__, file=sys.stderr)
        raise SystemExit(1) from None
