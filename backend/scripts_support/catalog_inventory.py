"""从原系统读取受控配置快照，只输出密封文件和摘要，不触发任何厂商调用。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError
from sqlalchemy import URL, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.catalog_bundle import MAX_ROWS, Catalog, ProtectedRequest, read_catalog, seal, unseal
from app.services.crypto import CryptoService

SOURCE_HEAD = "0084_auth_security_and_ad_freshness"

# 仅返回计数，不查询凭据、手机号、模板正文、白名单或回调地址。
INVENTORY = """
WITH chosen AS (SELECT id, status, default_sign, allowed_ips, daily_quota, callback_url,
                        api_key_prev_expires, freq_override
                FROM app WHERE lower(name)=lower(:name))
SELECT
 (SELECT count(*) FROM chosen) AS matched_apps,
 (SELECT count(*) FROM chosen WHERE status=1) AS active_apps,
 (SELECT count(*) FROM chosen WHERE api_key_prev_expires>now()) AS grace_keys,
 (SELECT count(*) FROM chosen WHERE cardinality(allowed_ips)>0) AS has_allowlist,
 (SELECT count(*) FROM chosen WHERE daily_quota>0) AS has_quota,
 (SELECT count(*) FROM chosen WHERE callback_url IS NOT NULL) AS callbacks,
 (SELECT count(*) FROM chosen WHERE default_sign IS NOT NULL) AS defaults,
 (SELECT count(*) FROM chosen WHERE freq_override IS NOT NULL) AS frequency_overrides,
 (SELECT count(*) FROM app WHERE id IN (SELECT id FROM chosen)
   AND (callback_report_enabled OR callback_secret_enc IS NOT NULL)) AS callback_material,
 (SELECT count(*) FROM sms_sign) AS signs,
 (SELECT count(*) FROM sms_sign WHERE vendor_state='approved') AS approved_signs,
 (SELECT count(*) FROM sms_sign WHERE vendor_state='pending') AS pending_signs,
 (SELECT count(*) FROM sms_sign WHERE vendor_state IN ('approved','pending')
   AND vendor_sign_id IS NULL) AS unmapped_signs,
 (SELECT count(*)-count(DISTINCT vendor_sign_id) FROM sms_sign
   WHERE vendor_sign_id IS NOT NULL) AS duplicate_signs,
 (SELECT count(*) FROM sms_template) AS templates,
 (SELECT count(*) FROM sms_template WHERE vendor_state='approved') AS approved_templates,
 (SELECT count(*) FROM sms_template WHERE vendor_state='pending') AS pending_templates,
 (SELECT count(*) FROM sms_template WHERE vendor_state='draft') AS draft_templates,
 (SELECT count(*) FROM sms_template WHERE vendor_state IN ('approved','pending')
   AND vendor_template_id IS NULL) AS unmapped_templates,
 (SELECT count(*)-count(DISTINCT vendor_template_id) FROM sms_template
   WHERE vendor_template_id IS NOT NULL) AS duplicate_templates,
 (SELECT count(*) FROM outbox_event
   WHERE task_name IN ('app.tasks.bind_sign','app.tasks.bind_template',
                       'app.tasks.adopt_sign','app.tasks.sync_template')
   AND state<>'completed') AS open_bindings,
 (SELECT count(*) FROM blacklist) AS blacklist_rows,
 (SELECT count(*) FROM dept_quota WHERE daily_quota>0) AS department_quotas,
 (SELECT count(*) FROM sensitive_word) AS sensitive_words,
 (SELECT count(*) FROM sms_batch WHERE status IN
   ('pending_approval','scheduled','queued','balance_blocked')) AS live_batches,
 (SELECT count(*) FROM sms_chunk WHERE status IN
   ('pending','submitting','retrying')) AS live_chunks,
 (SELECT count(*) FROM sms_message WHERE status='sent') AS awaiting_receipts,
 (SELECT count(*) FROM raw_vendor_log WHERE NOT processed
   AND replay_eligibility='automatic') AS replayable_reports,
 (SELECT count(*) FROM callback_task WHERE status IN ('pending','retrying')) AS live_callbacks,
 (SELECT count(*) FROM idempotency_record WHERE expires_at>now()) AS protected_requests,
 (SELECT coalesce(ceil(extract(epoch FROM max(expires_at)-now())),0)
   FROM idempotency_record WHERE expires_at>now()) AS protection_seconds,
 (SELECT count(*) FROM usage_reservation WHERE state IN
   ('reserved','uncertain','release_requested')) AS live_reservations,
 (SELECT count(*) FROM usage_quota_entry q JOIN usage_reservation r
   ON r.id=q.reservation_id WHERE q.expires_at>now() AND r.state<>'released'
   AND q.usage_date>=(now() AT TIME ZONE 'Asia/Shanghai')::date
   AND q.amount>0) AS active_quota_entries,
 (SELECT count(*) FROM usage_frequency_entry f JOIN usage_reservation r
   ON r.id=f.reservation_id WHERE f.expires_at>now() AND r.state<>'released'
   AND f.counted) AS active_frequency_entries
"""


async def inventory(connection: AsyncConnection, name: str) -> dict[str, int]:
    """在同一只读快照检查旧版依赖，事务设置须先于任何业务查询。"""
    await connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    await connection.execute(text("SET LOCAL statement_timeout='20s'"))
    await connection.execute(text("SET LOCAL lock_timeout='2s'"))
    head = (await connection.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
    if head != SOURCE_HEAD or not 1 <= len(name) <= 64:
        raise ValueError("unexpected source")
    row = (await connection.execute(text(INVENTORY), {"name": name})).mappings().one()
    return {str(key): int(value) for key, value in row.items()}


def source_url() -> URL:
    """在旧主机的一次性只读容器中使用业务角色，不读取管理员凭据。"""
    return URL.create(
        "postgresql+asyncpg", username="sms_accept", database="sms", host="postgres", port=5432,
        password=Path("/run/secrets/db_accept_password").read_text().rstrip("\r\n"),
    )


async def inspect_source(name: str, url: URL) -> None:
    engine = create_async_engine(
        url, hide_parameters=True,
        connect_args={"server_settings": {"default_transaction_read_only": "on"}},
    )
    try:
        async with engine.begin() as connection:
            print(json.dumps(await inventory(connection, name), sort_keys=True))
    finally:
        await engine.dispose()

# 只读预演可检查存在未决工作的配置。正式封包要求旧端已完成保护期和在途处置。
BLOCKERS = (
    "live_batches", "live_chunks", "awaiting_receipts", "replayable_reports", "live_callbacks",
    "live_reservations", "active_quota_entries", "active_frequency_entries",
    "blacklist_rows", "department_quotas", "sensitive_words", "open_bindings",
    "grace_keys", "callbacks", "callback_material",
)


async def capture(name: str, url: URL, crypto: CryptoService) -> tuple[Catalog, dict[str, int]]:
    """只在只读可重复读快照中组合源清单与准入条件。"""
    engine = create_async_engine(
        url, hide_parameters=True,
        connect_args={"server_settings": {"default_transaction_read_only": "on"}},
    )
    try:
        async with engine.begin() as connection:
            counts = await inventory(connection, name)
            if counts["matched_apps"] != 1 or counts["active_apps"] != 1:
                raise ValueError("ambiguous source")
            catalog = await read_catalog(connection, crypto, name)
            expected = counts["signs"], counts["templates"]
            if (len(catalog.signs), len(catalog.templates)) != expected:
                raise ValueError("incomplete source")
            # 只接管应用当前仍有效的唯一键，不读取批次、明细或旧请求指纹。
            live = (await connection.execute(text("""
                SELECT i.biz_id,i.expires_at FROM idempotency_record i
                JOIN app a ON a.id=i.app_id
                WHERE a.name=:name AND i.scope_kind='app' AND i.scope_id=a.id::text
                  AND i.expires_at>now()
                ORDER BY i.biz_id COLLATE "C" LIMIT :limit
            """), {"name": catalog.policy.name, "limit": MAX_ROWS + 1})).mappings()
            protected = [ProtectedRequest.model_validate(dict(row)) for row in live]
            if len(protected) != counts["protected_requests"]:
                raise ValueError("unaccounted active idempotency")
            return Catalog.model_validate({**catalog.model_dump(), "protected": protected}), counts
    finally:
        await engine.dispose()


def _round_trip(catalog: Catalog, key: bytes, batch: bytes) -> bytes:
    blob = seal(catalog, source_key=key, batch=batch)
    public = Ed25519PrivateKey.from_private_bytes(key[:32]).public_key().public_bytes_raw()
    verified = unseal(
        blob, target_key=public + key[32:], batch=batch, expected=hashlib.sha256(blob).digest(),
    )
    if catalog != verified:
        raise ValueError("catalog mismatch")
    return blob


def main() -> int:
    """预演密钥只在内存生成，正式传输密钥仅来自一次性只读挂载。"""
    if sys.argv[1:] == ["inventory"]:
        asyncio.run(inspect_source(input().strip(), source_url()))
        return 0
    if sys.argv[1:] not in (["preview"], ["seal"]):
        return 2
    preview = sys.argv[1] == "preview"
    secrets = Path("/run/secrets")
    name = input().strip()
    crypto = CryptoService.from_secret_values(
        (secrets / "data_aes_key").read_text().rstrip("\r\n"),
        (secrets / "data_hmac_key").read_text().rstrip("\r\n"),
    )
    catalog, counts = asyncio.run(capture(name, source_url(), crypto))
    blockers = {k: counts[k] for k in BLOCKERS if counts[k]}
    if preview:
        _round_trip(catalog, os.urandom(64), os.urandom(32))
        print(json.dumps({
            "verified_signs": len(catalog.signs), "verified_templates": len(catalog.templates),
            "round_trip": True, "blockers": blockers,
        }))
        return 0
    if blockers:
        print(json.dumps({"blocked": blockers}), file=sys.stderr)
        return 1
    key = (secrets / "catalog_source").read_bytes()
    batch = (secrets / "catalog_batch").read_bytes()
    blob = _round_trip(catalog, key, batch)
    # 再取一次独立快照，配置已漂移或受理恢复时不交付文件。
    fresh, current = asyncio.run(capture(name, source_url(), crypto))
    if fresh != catalog or any(current[k] for k in BLOCKERS):
        raise ValueError("source changed")
    os.umask(0o077)
    with Path("/transfer/catalog.bin").open("xb") as out:
        out.write(blob)
        out.flush()
        os.fsync(out.fileno())
    print(json.dumps({"sha256": hashlib.sha256(blob).hexdigest()}))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValidationError as error:
        # 目录值与校验上下文可能敏感。只允许输出字段位置和错误种类。
        issues = error.errors(include_input=False, include_context=False, include_url=False)
        for issue in issues[:4]:
            location = [v for v in issue["loc"] if v in {
                "id", "name", "dept", "sign_high", "template_high", "var_specs", "pos",
                "created_at", "updated_at", "daily_quota", "allowed_ips", "vendor_state",
            }]
            print("catalog rejected", error.title, location, issue["type"], file=sys.stderr)
        raise SystemExit(1) from None
    except (EOFError, OSError, ValueError, RuntimeError, SQLAlchemyError,
            InvalidTag, InvalidSignature, KeyError, TypeError) as error:
        print("catalog export failed", type(error).__name__, file=sys.stderr)
        raise SystemExit(1) from None
