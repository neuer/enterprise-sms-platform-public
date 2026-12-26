"""通知审批场景共享的策略、审批动作和配额查询。"""

from __future__ import annotations

from typing import Literal

from sqlalchemy import text

from app.core.auth.jwt import JwtClaims
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.notify.release import disabled_flags
from app.services.notify import review
from app.services.notify.review import NotifyDecision, NotifyReviewItem
from tests.integration.notify_fixtures import Lab


async def policy(lab: Lab) -> None:
    await lab.write("policy.advance", **lab.proposal(version=2, owner_generation=1, free_limit=0))
    lab.settings.notify_flags = {
        **disabled_flags(),
        "rest_v2": True,
        "approval": True,
        "channel": True,
        "publisher": True,
    }
    lab.settings.is_production = False
    lab.settings.notify_approved_flags = frozenset(
        k for k, v in lab.settings.notify_flags.items() if v
    )


async def act(
    lab: Lab,
    item: NotifyReviewItem,
    user: JwtClaims,
    action: Literal["approve", "reject", "cancel"] = "approve",
) -> NotifyReviewItem:
    assert item.generation is not None
    with audit_principal_scope(), correlation_scope():
        return await review.decide(
            user,
            item.order_no,
            NotifyDecision(
                action=action,
                expected_generation=item.generation,
                expected_plan_digest=item.plan_digest,
            ),
            lab.settings,
        )


async def quota(lab: Lab) -> list[tuple[int, int, int, int]]:
    async with lab.db.connect() as db:
        return [
            tuple(r)
            for r in (
                await db.execute(
                    text("""SELECT active_pending,active_bytes,
            active_recipient_cost,window_created FROM notify_draft_quota
            WHERE scope_kind='global' OR scope_kind='app' AND
               scope_id=lpad(CAST(:aid as text),20,'0')
            OR scope_kind='principal' AND scope_id=:pid ORDER BY scope_kind"""),
                    {"aid": str(lab.aid), "pid": lab.pid},
                )
            ).all()
        ]


async def work(lab: Lab) -> tuple[int, int]:
    async with lab.db.connect() as db:
        r = (
            await db.execute(
                text("""SELECT
           (SELECT count(*) FROM notify_order o JOIN notify_leg l USING(order_id)
               JOIN notify_outbox w ON w.resource_id=l.leg_id WHERE o.app_id=:a),
           (SELECT count(*) FROM notify_order o JOIN audit_log h ON h.object_id=o.order_no
               WHERE o.app_id=:a AND h.action='notify.decide')"""),
                {"a": lab.aid},
            )
        ).one()
        return r[0], r[1]
