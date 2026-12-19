"""黑名单 PostgreSQL 事实源；审计只记录数量，不记录号码或号码派生列表。"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.audit import AuditEvent, insert_audit
from app.core.auth.accounts import SecurityPrincipal
from app.core.query_bounds import ensure_page_offset
from app.core.runtime_resources import bind_connection_audit_subject
from app.core.sql_repository import SqlRepositoryBase
from app.services.blacklist import BlacklistEntry, BlacklistPage, BlacklistUpsertResult
from app.services.dispatch_blacklist import bump_blacklist_generation, lock_blacklist_subjects


def _escape_like(value: str) -> str:
    """转义 LIKE 通配符，配合 ESCAPE '\\' 使用。"""

    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _entry_columns(entries: list[BlacklistEntry]) -> dict[str, object]:
    """按同一行序构造批量绑定参数。密文仍以 bytea 传递。"""

    return {
        "canonical": [entry.phone_hmac for entry in entries],
        "enc": [entry.phone_enc for entry in entries],
        "mask": [entry.phone_mask for entry in entries],
        "version": [entry.key_version for entry in entries],
        "remark": [entry.remark for entry in entries],
    }


async def upsert_blacklist_entries(
    connection: AsyncConnection,
    entries: list[BlacklistEntry],
    *,
    principal: SecurityPrincipal,
    ip: str,
    source: str,
    audit_action: str = "blacklist_add",
    audit_object_id: str = "batch",
) -> BlacklistUpsertResult:
    """按全版本 HMAC 别名合并逻辑号码，并在同事务写审计。"""

    digests = sorted(
        {
            digest
            for entry in entries
            for _version, digest in (
                entry.hmac_candidates or ((entry.key_version, entry.phone_hmac),)
            )
        }
    )
    await lock_blacklist_subjects(connection, digests)
    await bump_blacklist_generation(connection)
    resolved = await connection.execute(
        text(
            """
            SELECT hmac_digest,blacklist_digest
            FROM blacklist_hmac_alias
            WHERE hmac_digest=ANY(CAST(:digests AS char(64)[]))
            UNION ALL
            SELECT phone_hmac,phone_hmac FROM blacklist
            WHERE phone_hmac=ANY(CAST(:digests AS char(64)[]))
            """
        ),
        {"digests": digests},
    )
    owners_by_digest: dict[str, set[str]] = {}
    for row in resolved.mappings():
        owners_by_digest.setdefault(str(row["hmac_digest"]).strip(), set()).add(
            str(row["blacklist_digest"]).strip()
        )

    existing_rows: list[BlacklistEntry] = []
    current_owners: list[str] = []
    new_rows: list[BlacklistEntry] = []
    alias_owners: list[str] = []
    alias_versions: list[int] = []
    alias_digests: list[str] = []
    duplicate_owners: set[str] = set()
    for entry in entries:
        aliases = entry.hmac_candidates or ((entry.key_version, entry.phone_hmac),)
        owners = {
            owner for _version, digest in aliases for owner in owners_by_digest.get(digest, set())
        }
        if owners:
            current = entry.phone_hmac if entry.phone_hmac in owners else min(owners)
            duplicate_owners.update(owners - {current})
            current_owners.append(current)
            existing_rows.append(entry)
        else:
            new_rows.append(entry)
        for version, digest in aliases:
            alias_owners.append(entry.phone_hmac)
            alias_versions.append(version)
            alias_digests.append(digest)

    if duplicate_owners:
        await connection.execute(
            text("DELETE FROM blacklist WHERE phone_hmac=ANY(CAST(:owners AS char(64)[]))"),
            {"owners": sorted(duplicate_owners)},
        )
    if existing_rows:
        await connection.execute(
            text(
                """
                UPDATE blacklist SET
                  phone_hmac=r.canonical,phone_enc=r.enc,phone_mask=r.mask,
                  key_version=r.version,source=:source,remark=r.remark
                FROM unnest(
                  CAST(:current AS char(64)[]), CAST(:canonical AS char(64)[]),
                  CAST(:enc AS bytea[]), CAST(:mask AS text[]),
                  CAST(:version AS smallint[]), CAST(:remark AS text[])
                ) AS r(owner,canonical,enc,mask,version,remark)
                WHERE blacklist.phone_hmac=r.owner
                """
            ),
            {**_entry_columns(existing_rows), "current": current_owners, "source": source},
        )
    if new_rows:
        await connection.execute(
            text(
                """
                INSERT INTO blacklist(
                  phone_hmac,phone_enc,phone_mask,key_version,source,remark,created_by
                )
                SELECT r.canonical,r.enc,r.mask,r.version,:source,r.remark,:actor
                FROM unnest(
                  CAST(:canonical AS char(64)[]), CAST(:enc AS bytea[]),
                  CAST(:mask AS text[]), CAST(:version AS smallint[]), CAST(:remark AS text[])
                ) AS r(canonical,enc,mask,version,remark)
                """
            ),
            {**_entry_columns(new_rows), "source": source, "actor": principal.login_name},
        )
    alias_columns = {"canonical": alias_owners, "version": alias_versions, "digest": alias_digests}
    if existing_rows:
        # 主键换版已通过外键级联。只移除不再保留的版本或已改变的索引。
        await connection.execute(
            text(
                """
                DELETE FROM blacklist_hmac_alias a
                WHERE a.blacklist_digest=ANY(CAST(:owners AS char(64)[]))
                  AND NOT EXISTS (
                    SELECT 1 FROM unnest(
                      CAST(:canonical AS char(64)[]), CAST(:version AS smallint[]),
                      CAST(:digest AS char(64)[])
                    ) AS kept(owner,version,digest)
                    WHERE kept.owner=a.blacklist_digest AND kept.version=a.hmac_key_version
                      AND kept.digest=a.hmac_digest
                  )
                """
            ),
            {**alias_columns, "owners": [entry.phone_hmac for entry in existing_rows]},
        )
    await connection.execute(
        text(
            """
            INSERT INTO blacklist_hmac_alias(
              blacklist_digest,hmac_key_version,hmac_digest
            )
            SELECT incoming.* FROM unnest(
              CAST(:canonical AS char(64)[]), CAST(:version AS smallint[]),
              CAST(:digest AS char(64)[])
            ) AS incoming(owner,version,digest)
            WHERE NOT EXISTS (
              SELECT 1 FROM blacklist_hmac_alias a
              WHERE a.blacklist_digest=incoming.owner AND a.hmac_key_version=incoming.version
                AND a.hmac_digest=incoming.digest
            )
            ON CONFLICT(hmac_key_version,hmac_digest) DO UPDATE SET
              blacklist_digest=excluded.blacklist_digest
            """
        ),
        alias_columns,
    )
    await bind_connection_audit_subject(
        connection,
        subject_kind="human",
        actor_name=principal.login_name,
        account_id=principal.account_id,
        identity_id=principal.identity_id,
    )
    await insert_audit(
        connection,
        AuditEvent(
            principal=principal,
            role=principal.role,
            ip=ip,
            action=audit_action,
            object_type="blacklist",
            object_id=audit_object_id,
            after={"count": len(entries), "source": source},
        ),
    )
    return BlacklistUpsertResult(added=len(new_rows), updated=len(existing_rows))


class SqlBlacklistRepository(SqlRepositoryBase):
    async def list_page(
        self,
        *,
        source: str | None,
        keyword: str | None,
        page: int,
        size: int,
    ) -> BlacklistPage:
        ensure_page_offset(page, size)
        where = ""
        params: dict[str, object] = {"limit": size, "offset": (page - 1) * size}
        conditions: list[str] = []
        if source is not None:
            conditions.append("source=:source")
            params["source"] = source
        if keyword is not None:
            conditions.append("(phone_mask ILIKE :keyword OR remark ILIKE :keyword)")
            params["keyword"] = f"%{_escape_like(keyword)}%"
        if conditions:
            where = " WHERE " + " AND ".join(conditions)
        engine = self._engine()
        async with engine.connect() as connection:
            total = await connection.scalar(
                text(f"SELECT count(*) FROM blacklist{where}"),  # noqa: S608
                params,
            )
            result = await connection.execute(
                text(
                    f"""
                        SELECT phone_hmac,phone_enc,phone_mask,key_version,source,remark,created_at
                        FROM blacklist{where} ORDER BY created_at DESC,phone_hmac
                        LIMIT :limit OFFSET :offset
                        """  # noqa: S608
                ),
                params,
            )
            return BlacklistPage(
                total=int(total or 0),
                items=[BlacklistEntry(**dict(row)) for row in result.mappings()],
            )

    async def all_hmacs(self) -> set[str]:
        engine = self._engine()
        async with engine.connect() as connection:
            result = await connection.execute(
                text(
                    "SELECT hmac_digest FROM blacklist_hmac_alias "
                    "WHERE hmac_digest<>blacklist_digest "
                    "UNION ALL SELECT phone_hmac FROM blacklist"
                )
            )
            return {str(value).strip() for value in result.scalars()}

    async def upsert_many(
        self,
        entries: list[BlacklistEntry],
        *,
        principal: SecurityPrincipal,
        ip: str,
        source: str,
    ) -> BlacklistUpsertResult:
        engine = self._engine()
        async with engine.begin() as connection:
            return await upsert_blacklist_entries(
                connection,
                entries,
                principal=principal,
                ip=ip,
                source=source,
            )

    async def delete(
        self,
        phone_hmac: str,
        *,
        principal: SecurityPrincipal,
        ip: str,
    ) -> bool:
        engine = self._engine()
        async with engine.begin() as connection:
            await lock_blacklist_subjects(connection, [phone_hmac])
            result = await connection.execute(
                text(
                    """
                        DELETE FROM blacklist
                        WHERE phone_hmac=COALESCE(
                          (
                            SELECT blacklist_digest FROM blacklist_hmac_alias
                            WHERE hmac_digest=:phone_hmac
                          ),
                          CAST(:phone_hmac AS char(64))
                        )
                        RETURNING 1
                        """
                ),
                {"phone_hmac": phone_hmac},
            )
            removed = result.scalar_one_or_none() is not None
            if removed:
                await bump_blacklist_generation(connection)
            if removed:
                await bind_connection_audit_subject(
                    connection,
                    subject_kind="human",
                    actor_name=principal.login_name,
                    account_id=principal.account_id,
                    identity_id=principal.identity_id,
                )
                await insert_audit(
                    connection,
                    AuditEvent(
                        principal=principal,
                        role=principal.role,
                        ip=ip,
                        action="blacklist_delete",
                        object_type="blacklist",
                        object_id="batch",
                        after={"count": 1},
                    ),
                )
            return removed
