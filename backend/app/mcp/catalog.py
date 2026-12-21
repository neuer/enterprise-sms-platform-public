"""只读授权投影。游标绑定主体、查询条件和最后一条可见记录。"""

from __future__ import annotations

import base64
import hmac
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.auth.notify import Subject, lock_subject, notify_pool
from app.mcp.wire import CAPABILITIES, TEMPLATES, Answer, failure, fits
from app.notify.envelope import mounted_key
from app.notify.plan import decode, encode
from app.notify.pressure import available
from app.services.notify.contracts import invalid
from app.services.notify.planning import allowed_channels
from app.services.notify.sms_material import balance
from app.settings import Settings

_KEY = Path("/run/secrets/notify_cursor_key")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


@dataclass(frozen=True, slots=True)
class Page:
    scope: bytes
    number: int
    until: int
    after: str

    def following(self, position: str) -> str:
        """仅为可继续的页签名，第三页不能创建第四页。"""
        if not position or self.number >= 3:
            raise invalid()
        raw = encode([self.number + 1, self.until, position])
        result = _b64(raw) + "." + _b64(hmac.digest(mounted_key(_KEY), self.scope + raw, "sha256"))
        if len(result) > 256:
            raise invalid()
        return result

    @classmethod
    def read(
        cls, actor: Subject, tool: str, args: dict[str, object], now: datetime, *, version: int = 0
    ) -> Page:
        """禁止换凭据、换过滤条件或在状态变更后复用诊断游标。"""
        scope = encode(
            [
                "notify-page-v1",
                str(actor.app.app_id),
                str(actor.principal_id),
                str(actor.credential_id),
                actor.credential_version,
                actor.generation,
                str(actor.policy_id),
                actor.policy_version,
                tool,
                version,
                {k: v for k, v in args.items() if k != "cursor"},
            ]
        )
        token = args.get("cursor")
        epoch = int(now.timestamp())
        if token is None:
            return cls(scope, 1, epoch + 900, "")
        if (
            not isinstance(token, str)
            or len(token) > 256
            or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]{43}", token)
        ):
            raise invalid()
        left, right = token.split(".")
        raw = base64.urlsafe_b64decode(left + "=" * (-len(left) % 4))
        mac = _b64(hmac.digest(mounted_key(_KEY), scope + raw, "sha256"))
        if _b64(raw) != left or not hmac.compare_digest(mac, right):
            raise invalid()
        values = decode(raw, 160)
        if not isinstance(values, list) or len(values) != 3:
            raise invalid()
        page, until, after = values
        if (
            type(page) is not int
            or page not in (2, 3)
            or type(until) is not int
            or not epoch < until <= epoch + 900
            or not isinstance(after, str)
            or not after
        ):
            raise invalid()
        return cls(scope, page, until, after)


def shrink(
    rid: str | int,
    tool: str,
    page: Page,
    base: dict[str, object],
    key: str,
    rows: list[tuple[str, dict[str, object]]],
    limit: int,
) -> Answer:
    """按含文本副本和请求 ID 的整包重算。缩页只推进到最后实际返回的位置。"""
    width = min(len(rows), limit)
    while width >= int(bool(rows)):
        more = len(rows) > width and page.number < 3
        next_cursor = page.following(rows[width - 1][0]) if more else None
        result = Answer(
            {
                **base,
                key: [r for _, r in rows[:width]],
                "truncated": more,
                "next_cursor": next_cursor,
            }
        )
        if fits(rid, tool, result):
            return result
        width -= 1
    return failure("RESPONSE_BUDGET")


def _describe(row: RowMapping) -> dict[str, object]:
    variables = []
    for v in row["variable_schema"]["variables"]:
        source = v["source"]
        name = v["name"]
        variables.append(
            dict(
                name=name,
                var_type="otp_code"
                if name == "otp_code"
                else {
                    "host_injected": "string",
                    "closed_enum": "enum",
                    "validated_id_regex": "resource_id",
                }[source],
                allowed_source=source,
                max_bytes=min(256, v["max_len"]),
            )
        )
    return dict(
        template_kind=row["template_kind"],
        template_id=row["template_id"],
        version=row["version"],
        category=row["category"],
        channels=[row["channel"]],
        content_digest=row["content_digest"],
        variables=variables,
        synthetic_example={},
    )


_LIST = text("""
    WITH visible AS (
      SELECT template_kind,template_id,version,channel,category,content_digest,variable_schema,
        (template_kind||':'||lpad(template_id::text,20,'0')||':'||
          lpad(version::text,10,'0')||':'||channel) COLLATE "C" AS position
      FROM notify_app_template_grant
      WHERE app_id=:aid AND channel=ANY(CAST(:channels AS text[])) AND is_active
        AND category=ANY(CAST(:categories AS text[]))
        AND NOT EXISTS (SELECT FROM jsonb_array_elements(variable_schema->'variables') s
                        WHERE s->>'source' NOT IN
                         ('closed_enum','host_injected','validated_id_regex'))
        AND (position(:query in template_kind||':'||template_id::text||':'||channel)>0
             OR EXISTS (SELECT FROM jsonb_array_elements(variable_schema->'variables') s
                        WHERE position(:query in lower(s->>'name'))>0))
    ) SELECT * FROM visible WHERE position>:after ORDER BY position LIMIT :n
""")


async def _band(db: AsyncConnection, actor: Subject, channels: list[str]) -> str:
    if "sms" not in channels:
        return "disabled"
    remaining = await balance(db, actor)
    return "exhausted" if not remaining else "low_1_10" if remaining <= 10 else "normal_gt_10"


async def catalog(
    rid: str | int, actor: Subject, tool: str, args: dict[str, object], settings: Settings
) -> Answer:
    """发现只输出档位与已授权的元数据，不查询真实收件人、模板正文或发送历史。"""
    async with notify_pool("accept").begin() as db:
        await lock_subject(db, actor, "discover" if tool == CAPABILITIES else "templates")
        now: datetime = (await db.execute(text("SELECT clock_timestamp()"))).scalar_one()
        page = Page.read(actor, tool, args, now)
        channels = allowed_channels(actor, settings)
        categories = actor.categories & (
            {"notice", "verify"}
            if "sms" in channels and actor.auto_sms and not actor.host_required
            else {"notice"}
        )
        if actor.free_limit < 1 and not settings.notify_flags["approval"]:
            categories = categories - {"notice"}
        limit = args.get("limit", 10 if tool == CAPABILITIES else 5)
        if type(limit) is not int or not 1 <= limit <= 10:
            raise invalid()
        if tool == CAPABILITIES:
            health = None
            if args.get("include_health"):
                actor.require("capabilities:health")
                await lock_subject(db, actor, "capabilities:health")
                good = await available(db, "accept")
                live = await available(db, "publish")
                health = [
                    dict(
                        channel=c,
                        state="normal" if good and live else "degraded" if live else "paused",
                    )
                    for c in channels
                ]
            base: dict[str, object] = dict(
                policy_version=actor.policy_version,
                allowed_channels=channels,
                allowed_categories=sorted(categories) if channels else [],
                allowed_lanes=sorted(actor.lanes) if channels else [],
                auto_sms_budget_band=await _band(db, actor, channels),
                channel_health=health,
            )
            aliases = (
                await db.execute(
                    text("""
                SELECT x->>'alias_id' AS name, (x->>'alias_version')::int AS version,channel,
                    ((x->>'alias_id')||':'||lpad(x->>'alias_version',10,'0')||':'||channel)
                      COLLATE "C" AS position
                FROM notify_app_template_grant g
                CROSS JOIN LATERAL jsonb_array_elements(g.variable_schema->'aliases') x
                WHERE g.app_id=:aid AND g.is_active AND channel=ANY(CAST(:channels AS text[]))
                  AND NOT EXISTS (SELECT FROM jsonb_array_elements(g.variable_schema->'variables') v
                                  WHERE v->>'source'='text')
                  AND ((x->>'alias_id')||':'||lpad(x->>'alias_version',10,'0')||':'||channel)
                         COLLATE "C" > :after
                GROUP BY 1,2,3,4 ORDER BY 4 LIMIT :size
            """),
                    dict(aid=actor.app.app_id, channels=channels, after=page.after, size=limit + 1),
                )
            ).all()
            projected = [
                (
                    r.position,
                    dict(
                        alias_id=r.name,
                        alias_version=r.version,
                        channels=[r.channel],
                        untrusted_label=r.name,
                    ),
                )
                for r in aliases
            ]
            return shrink(rid, tool, page, base, "target_aliases", projected, limit)
        if tool != TEMPLATES:
            raise invalid()
        rows = (
            (
                await db.execute(
                    _LIST,
                    dict(
                        aid=actor.app.app_id,
                        channels=[c for c in channels if args.get("channel") in (None, c)],
                        categories=[c for c in categories if args.get("category") in (None, c)],
                        query=str(args.get("query", "")).lower(),
                        after=page.after,
                        n=limit + 1,
                    ),
                )
            )
            .mappings()
            .all()
        )
        return shrink(
            rid, tool, page, {}, "items", [(r["position"], _describe(r)) for r in rows], limit
        )
