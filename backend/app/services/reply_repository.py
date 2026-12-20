"""上行回复 raw、关联与幂等持久化 PostgreSQL 仓储。"""

from __future__ import annotations

from sqlalchemy import text

from app.services.raw_lease import RawProcessingLease
from app.services.raw_parse import mark_error_column_values
from app.services.raw_repository import SqlRawRepository
from app.services.reply_ingest import ProtectedReply


class SqlReplyRepository(SqlRawRepository):
    _source = "reply"

    async def store_reply(self, raw_id: int, reply: ProtectedReply) -> None:
        if raw_id < 1:
            raise ValueError("raw_id must be positive")
        engine = self._engine()
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    """
                        WITH event_insert AS (
                          INSERT INTO reply_event(
                            event_key,event_key_version,raw_id,vendor_task_id,custom_id,
                            phone_enc,phone_hmac,phone_mask,key_version,
                            ext_code,content,content_enc,is_optout,reply_time
                          ) VALUES (
                            CAST(:dedup_hash AS char(64)),
                            CAST(:dedup_key_version AS smallint),:raw_id,
                            CAST(:vendor_task_id AS varchar(64)),
                            CAST(:custom_id AS varchar(64)),
                            CAST(:phone_enc AS bytea),CAST(:phone_hmac AS char(64)),
                            CAST(:phone_mask AS varchar(11)),
                            CAST(:key_version AS smallint),
                            CAST(:ext_code AS varchar(8)),
                            '[encrypted]',CAST(:content_enc AS bytea),
                            CAST(:is_optout AS boolean),
                            CAST(:reply_time AS timestamptz)
                          )
                          ON CONFLICT(event_key) DO NOTHING
                          RETURNING event_key
                        ), matched AS (
                          SELECT c.batch_id FROM sms_chunk c
                          JOIN sms_message m ON m.chunk_id=c.id AND m.batch_id=c.batch_id
                          WHERE (
                            (CAST(:match_custom_id AS varchar(32)) IS NOT NULL
                              AND c.custom_id=CAST(:match_custom_id AS varchar(32)))
                            OR c.vendor_task_id=CAST(:vendor_task_id AS varchar(64))
                          )
                            AND m.phone_hmac=ANY(CAST(:phone_hmacs AS char(64)[]))
                          ORDER BY CASE
                            WHEN c.custom_id=CAST(:match_custom_id AS varchar(32)) THEN 0 ELSE 1
                          END,
                                   c.id DESC
                          LIMIT 1
                        )
                        INSERT INTO sms_reply(
                          event_key,vendor_task_id,batch_id,
                          phone_enc,phone_hmac,phone_mask,key_version,
                          ext_code,content,reply_time
                        )
                        SELECT event_insert.event_key,
                          CAST(:vendor_task_id AS varchar(64)),
                          (SELECT batch_id FROM matched),CAST(:phone_enc AS bytea),
                          CAST(:phone_hmac AS char(64)),CAST(:phone_mask AS varchar(11)),
                          CAST(:key_version AS smallint),CAST(:ext_code AS varchar(8)),
                          '[encrypted]',CAST(:reply_time AS timestamptz)
                        FROM event_insert
                        """
                ),
                {
                    "raw_id": raw_id,
                    "vendor_task_id": reply.vendor_task_id,
                    "custom_id": reply.custom_id,
                    "match_custom_id": reply.match_custom_id,
                    "phone_enc": reply.phone_enc,
                    "phone_hmac": reply.phone_hmac,
                    "phone_hmacs": list(reply.phone_hmacs),
                    "phone_mask": reply.phone_mask,
                    "key_version": reply.key_version,
                    "ext_code": reply.ext_code,
                    "content_enc": reply.content_enc,
                    "is_optout": reply.is_optout,
                    "reply_time": reply.reply_time,
                    "dedup_hash": reply.dedup_hash,
                    "dedup_key_version": reply.dedup_key_version,
                },
            )

    async def mark_error(
        self,
        raw_id: int,
        error: str,
        *,
        lease: RawProcessingLease | None = None,
        exc: BaseException | None = None,
    ) -> None:
        message = error[:256]
        columns = mark_error_column_values(message, exc=exc)
        await self._mark_raw(
            raw_id,
            error=message,
            parse_state=columns["parse_state"],
            replay_eligibility=columns["replay_eligibility"],
            lease=lease,
        )
