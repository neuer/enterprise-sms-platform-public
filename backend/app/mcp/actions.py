"""意图控制行按 PG 时钟裁定本次动作。序列化不参与裁决。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil

from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.audit import AuditEvent, audited, insert_audit
from app.core.auth.host import resolve
from app.core.auth.notify import Subject, lock_subject, notify_pool
from app.core.errors import ApiError
from app.mcp.catalog import Page, shrink
from app.mcp.wire import CHECKS, DIAGNOSE, SEND, Answer, failure, valid
from app.notify.plan import digest
from app.services.notify.contracts import NotifyReceipt, NotifySend, invalid
from app.services.notify.orders import conflict, local_time, unavailable

_TERMINAL = {
    "delivered",
    "accepted_by_provider",
    "partial_delivered",
    "failed",
    "rejected",
    "cancelled",
    "expired",
}
_GUARD = text("""
    SELECT g.intent_id,g.acceptance_state,g.lookup_attempts_used,g.retry_same_used,
           g.fix_attempts_used,
           CASE WHEN g.lookup_attempts_used=0 THEN greatest(g.next_lookup_at,
                o.created_at+interval '5 s') ELSE g.next_lookup_at END AS next_lookup_at,
           least(g.deadline_at,g.expires_at) AS deadline_at,
           g.page_count,g.order_id,o.order_no,o.overall_status,o.state_version
    FROM notify_intent_guard g
    JOIN notify_intent_biz_map b USING(app_id,principal_id,intent_id)
    LEFT JOIN notify_order o ON (g.order_id,g.app_id,g.principal_id)=
                           (o.order_id,o.app_id,o.principal_id)
    WHERE g.app_id=:a AND g.principal_id=:p
      AND (CAST(:biz AS varchar) IS NULL OR b.biz_id=:biz)
      AND (CAST(:number AS varchar) IS NULL OR
           (o.order_no=:number AND g.intent_id=o.intent_id))
    FOR UPDATE OF g
""")
_DIAGNOSIS = text("""
    SELECT l.leg_ordinal,l.channel,l.status,
        (SELECT reason_code FROM notify_leg_attempt a WHERE a.leg_id=l.leg_id
         ORDER BY a.lease_epoch DESC LIMIT 1) AS reason_code
    FROM notify_leg l JOIN notify_order o USING(order_id)
    WHERE l.order_id=:oid AND o.state_version=:version
    ORDER BY l.leg_ordinal LIMIT 61
""")
# 诊断原因只取协议封闭枚举。上游任意文本不能进入工具输出。
_SCHEMA = CHECKS[DIAGNOSE, "output"].schema
if isinstance(_SCHEMA, bool):
    raise ValueError("missing schema")
_REASONS = frozenset(
    _SCHEMA["oneOf"][0]["properties"]["legs"]["items"]["properties"]["reason_code"]["enum"]
)


def action(
    state: str | None,
    acceptance: str,
    used: int,
    *,
    open_lookup: bool,
    correction: str | None = None,
) -> str:
    """按第一条命中的规则返回，未决结果禁止引导模型重发。"""
    if state in ("completed_unknown", "unknown_terminal") or (
        acceptance == "unknown" and (used >= 3 or not open_lookup)
    ):
        return "STOP_ESCALATE"
    if state in _TERMINAL:
        return "STOP"
    if state == "pending_approval":
        return "WAIT_HUMAN"
    if (state in ("queued", "dispatching") or acceptance == "unknown") and used < 3 and open_lookup:
        return "LOOKUP_ONLY"
    if acceptance == "none" and correction in ("RETRY_SAME", "FIX_INPUT"):
        return correction
    return "STOP"


def _advice(row: RowMapping, now: datetime, correction: str | None = None) -> dict[str, object]:
    due: datetime | None = row["next_lookup_at"]
    deadline: datetime = row["deadline_at"]
    used = int(row["lookup_attempts_used"])
    wait = max(0, ceil((due - now).total_seconds())) if due else 0
    chosen = action(
        row["overall_status"],
        row["acceptance_state"],
        used,
        open_lookup=due is not None and now + timedelta(seconds=wait) < deadline,
        correction=correction,
    )
    retry = None
    tool = None
    remaining = 0
    if chosen == "LOOKUP_ONLY":
        retry = wait
        tool = DIAGNOSE
        remaining = 3 - used
    if chosen in ("FIX_INPUT", "RETRY_SAME"):
        tool = SEND
        retry = 3 if chosen == "RETRY_SAME" else 0
        remaining = 1
    return dict(
        allowed_action=chosen,
        retry_after_s=retry,
        deadline_at=local_time(deadline),
        remaining_attempts=remaining,
        next_tool=tool,
    )


def _sent(
    row: RowMapping, now: datetime, *, error: str | None = None, correct: str | None = None
) -> Answer:
    known = row["order_no"] is not None
    return Answer(
        dict(
            accepted=known,
            acceptance_state=row["acceptance_state"],
            order_no=row["order_no"],
            overall_status=row["overall_status"],
            state_version=row["state_version"] or 0,
            error_code=None if known else error,
            **_advice(row, now, correct),
        ),
        not known,
    )


async def _now(db: AsyncConnection) -> datetime:
    now: datetime = (await db.execute(text("SELECT clock_timestamp()"))).scalar_one()
    return now


def _keys(actor: Subject, biz: object, number: object = None) -> dict[str, object]:
    return dict(a=actor.app.app_id, p=actor.principal_id, biz=biz, number=number)


@dataclass
class Capture:
    actor: Subject
    biz_id: str
    accepted: Answer | None = None

    async def record(self, db: AsyncConnection, receipt: NotifyReceipt) -> None:
        """受理和幂等读取共用原事务，不为生成动作另开一次数据库连接。"""
        row = (await db.execute(_GUARD, _keys(self.actor, self.biz_id))).mappings().one()
        if row["order_no"] != receipt.order_no:
            raise conflict()
        candidate = _sent(row, await _now(db))
        if not valid(SEND, "output", candidate.values):
            raise RuntimeError("invalid response before commit")
        self.accepted = candidate


async def _audit(db: AsyncConnection, actor: Subject, code: str) -> None:
    await insert_audit(
        db,
        AuditEvent(actor.identity, code, "notify_app", str(actor.app.app_id), after={"count": 1}),
    )


@audited("notify.intent")
async def refused(actor: Subject, data: NotifySend, err: ApiError) -> Answer:
    """已验证签发方的可修错误仅发一次指令。未知提交仅可转入查询。"""
    unknown = err.code == "ACCEPTANCE_UNKNOWN"
    transient = err.code in ("NOTIFY_BACKPRESSURE", "DRAFT_LIMIT", "BUSY")
    repairable = err.code == "VALIDATION_ERROR"
    if not (unknown or transient or repairable):
        return failure("UNAVAILABLE" if err.status_code >= 500 else "POLICY_DENIED")
    auth = resolve(actor, data)
    if auth.signature is None and not unknown:
        return failure("UNAVAILABLE" if transient else "INVALID_INPUT")
    async with notify_pool("accept").begin() as db:
        await lock_subject(db, actor, "send", initiator=auth.initiator)
        now = await _now(db)
        ends = min(datetime.fromisoformat(data.expires_at), now + timedelta(minutes=15))
        if auth.signature:
            auth.signature.validate_time(now)
            ends = auth.signature.deadline(ends)
        if ends <= now and not unknown:
            return failure("INVALID_INPUT")
        args = _keys(actor, data.biz_id)
        args.update(
            i=auth.intent_id,
            state="unknown" if unknown else "none",
            deadline=ends,
            retain=now + timedelta(days=180),
        )
        await db.execute(
            text("""
            INSERT INTO notify_intent_guard(app_id,principal_id,intent_id,acceptance_state,
                    next_lookup_at,deadline_at,expires_at)
            VALUES(:a,:p,:i,:state,clock_timestamp()+interval '5 s',:deadline,:retain)
            ON CONFLICT DO NOTHING
        """),
            args,
        )
        guard = (
            await db.execute(
                text("""
            SELECT acceptance_state FROM notify_intent_guard
              WHERE app_id=:a AND principal_id=:p AND intent_id=:i FOR UPDATE
        """),
                args,
            )
        ).scalar_one()
        if await db.scalar(
            text("""
            SELECT EXISTS(SELECT FROM notify_intent_biz_map WHERE app_id=:a AND
                  principal_id=:p AND intent_id=:i AND biz_id<>:biz)
        """),
            args,
        ):
            raise conflict()
        await db.execute(
            text("""
            INSERT INTO notify_intent_biz_map(app_id,biz_id,principal_id,intent_id)
            VALUES(:a,:biz,:p,:i) ON CONFLICT DO NOTHING
        """),
            args,
        )
        row = (await db.execute(_GUARD, args)).mappings().one_or_none()
        if not row or row["intent_id"] != auth.intent_id:
            raise conflict()
        if guard == "persisted":
            # 并发另一请求已受理，不能把它当成本请求的成功，或继续发修正指令。
            raise conflict()
        if unknown and guard == "none":
            await db.execute(
                text("""
                UPDATE notify_intent_guard SET acceptance_state='unknown',
                   updated_at=clock_timestamp()
                 WHERE app_id=:a AND principal_id=:p AND intent_id=:i
            """),
                args,
            )
            row = (await db.execute(_GUARD, args)).mappings().one()
        now = await _now(db)
        correction = None
        if (
            not unknown
            and guard == "none"
            and now + timedelta(seconds=3 if transient else 0) < min(ends, row["deadline_at"])
        ):
            column = "retry_same_used" if transient else "fix_attempts_used"
            updated = await db.scalar(
                text(f"""
                UPDATE notify_intent_guard SET {column}=1,updated_at=clock_timestamp()
                 WHERE app_id=:a AND principal_id=:p AND intent_id=:i AND {column}=0
                    AND acceptance_state='none' AND order_id IS NULL RETURNING 1
            """),
                args,
            )
            if updated:
                correction = "RETRY_SAME" if transient else "FIX_INPUT"
        await _audit(db, actor, "notify.intent")
        return _sent(row, now, error=err.code, correct=correction)


async def _diagnostic_legs(
    db: AsyncConnection, row: RowMapping, page: Page
) -> list[tuple[str, dict[str, object]]]:
    """一次读出授权订单的可见状态。父单版本不变时，分腿的进展也会让旧游标失效。"""
    rows = (
        await db.execute(_DIAGNOSIS, {"oid": row["order_id"], "version": row["state_version"]})
    ).all()
    # 最多 20 人各 3 个通道。读取间父单版本变化或投影异常时回滚本次查询扣次。
    if not 1 <= len(rows) <= 60:
        raise unavailable()
    view: dict[str, dict[str, object]] = {
        str(leg.leg_ordinal): {
            "channel": leg.channel,
            "status": leg.status,
            "reason_code": leg.reason_code if leg.reason_code in _REASONS else None,
        }
        for leg in rows
    }
    snapshot = digest(view)
    after, _, previous = page.after.partition(":")
    if page.after and (previous != snapshot or after not in view):
        raise invalid()
    return [(f"{i}:{snapshot}", leg) for i, leg in view.items() if int(i) > int(after or 0)]


@audited("notify.lookup")
async def diagnose(rid: str | int, actor: Subject, args: dict[str, object]) -> Answer:
    """锁定当前主体的意图，先裁定查询预算，再读取同订单允许展示的腿。"""
    keys = _keys(actor, args.get("biz_id"), args.get("order_no"))
    if (keys["biz"] is None) == (keys["number"] is None):
        raise invalid()
    async with notify_pool("accept").begin() as db:
        await lock_subject(db, actor, "query")
        row = (await db.execute(_GUARD, keys)).mappings().one_or_none()
        now = await _now(db)
        if row is None or row["acceptance_state"] == "none":
            # 无记录只适用于首页。带游标改查另一个业务号时不能伪装成一次有效的查无结果。
            if args.get("cursor") is not None:
                raise invalid()
            return Answer(
                dict(
                    order_no=None,
                    query_outcome="NOT_FOUND_NEVER_SEEN",
                    overall_status=None,
                    state_version=None,
                    legs=[],
                    allowed_action="STOP",
                    retry_after_s=None,
                    deadline_at=local_time(now),
                    remaining_attempts=0,
                    next_tool=None,
                    truncated=False,
                    next_cursor=None,
                )
            )
        keys["i"] = row["intent_id"]
        active = (
            row["overall_status"] in ("queued", "dispatching")
            or row["acceptance_state"] == "unknown"
        )
        reveal = not active or args.get("cursor") is not None
        if not reveal and row["next_lookup_at"] and now >= row["next_lookup_at"]:
            used = await db.scalar(text("SELECT notify_lookup(:a,:p,:i)"), keys)
            reveal = used is not None
            if reveal:
                row = (await db.execute(_GUARD, keys)).mappings().one()
                now = await _now(db)
                await _audit(db, actor, "notify.lookup")
        # 扣次后父单可能已推进，首页仅按重读的版本签发游标。续页先验签再取明细。
        page = Page.read(actor, DIAGNOSE, args, now, version=row["state_version"] or 0)
        found = row["acceptance_state"] == "persisted"
        # 在途父单的版本不能代表分腿已无变化，扣次成功后仍须给出通道明细。
        same = (
            found
            and args.get("known_state_version") == row["state_version"]
            and not (active and reveal)
        )
        advice = _advice(row, now)
        terminal_unknown = advice["allowed_action"] == "STOP_ESCALATE"
        outcome = (
            "TERMINAL_UNKNOWN"
            if terminal_unknown
            else "IN_FLIGHT_GUARD_UNKNOWN"
            if not found
            else "UNCHANGED_STATE_VERSION"
            if same
            else "FOUND"
        )
        base: dict[str, object] = dict(
            order_no=row["order_no"],
            query_outcome=outcome,
            overall_status=row["overall_status"],
            state_version=row["state_version"],
            **advice,
        )
        legs = await _diagnostic_legs(db, row, page) if found and reveal and not same else []
        answer = shrink(rid, DIAGNOSE, page, base, "legs", legs, 10)
        if reveal and not answer.error and page.number > row["page_count"]:
            await db.execute(
                text("""
                UPDATE notify_intent_guard SET page_count=:n,updated_at=clock_timestamp()
                 WHERE app_id=:a AND principal_id=:p AND intent_id=:i AND page_count<:n
            """),
                dict(keys, n=page.number),
            )
            await _audit(db, actor, "notify.page")
        return answer
