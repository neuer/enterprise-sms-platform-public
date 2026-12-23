"""真实受理、部门权限、三维配额、审批工作与持久化材料的数据库验证。"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Literal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.audit import AuditEvent
from app.core.auth.jwt import JwtClaims
from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.core.errors import ApiError
from app.core.runtime_resources import close_runtime_resources
from app.notify.release import disabled_flags
from app.services.notify import coordinator, orders, review
from app.services.notify.contracts import NotifySend
from app.services.notify.review import NotifyDecision, NotifyReviewItem
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_fixtures import Lab
from tests.integration.notify_fixtures import lab as lab
from tests.integration.notify_sms_fixtures import sms_lab
from tests.integration.test_notify_orders_postgres import channel_keys as channel_keys
from tests.integration.test_notify_orders_postgres import payload, refresh_leases

pytestmark = [
    SECURITY_SESSION_POSTGRES_MARK,
    pytest.mark.asyncio,
    pytest.mark.usefixtures("channel_keys"),
]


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


async def draft(lab: Lab, ttl: float = 1800) -> NotifyReviewItem:
    with audit_principal_scope(), correlation_scope():
        await refresh_leases(lab)
        body = NotifySend.model_validate(
            payload(expires_at=(datetime.now(UTC) + timedelta(seconds=ttl)).isoformat())
        )
        subject = await lab.auth()
        receipt = await orders.send(subject, body, settings=lab.settings)
        assert (
            receipt.overall_status == "pending_approval"
            and receipt.legs[0].status == "blocked_approval"
        )
        assert await orders.send(subject, body, settings=lab.settings) == receipt
        return (await review.list_orders(lab.people[2], number=receipt.order_no)).items[0]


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


async def test_decision_race_and_authority(lab: Lab) -> None:
    await policy(lab)
    owner, other, first, second, foreign = lab.people
    item = await draft(lab)
    assert item.can_decide and not item.can_cancel and not item.excluded_self
    assert (
        "privatevariable" not in item.model_dump_json()
        and "secretcoord" not in item.model_dump_json()
    )
    own = (await review.list_orders(owner)).items[0]
    assert own.can_cancel and not own.can_decide and own.excluded_self
    assert await work(lab) == (0, 0)
    for user in (other, foreign):
        assert (await review.list_orders(user, "all", item.order_no)).total == 0
        with pytest.raises(ApiError) as info:
            await act(lab, item, user)
        assert info.value.status_code == 404
    for actor, op in [(owner, "approve"), (first, "cancel")]:
        with pytest.raises(ApiError) as info:
            await act(lab, item, actor, op)
        assert info.value.status_code == 403
    for delta in ({"generation": 2}, {"plan_digest": "0" * 64}):
        with pytest.raises(ApiError) as info:
            await act(lab, item.model_copy(update=delta), first)
        assert info.value.status_code == 409
    before = await quota(lab)
    assert len(before) == 3 and all(x > 0 and y > 0 and z > 0 for x, y, z, _ in before)
    await refresh_leases(lab)
    outcomes = await asyncio.gather(
        act(lab, item, first), act(lab, item, second), return_exceptions=True
    )
    assert sorted(x.status_code if isinstance(x, ApiError) else 200 for x in outcomes) == [
        200,
        409,
    ], outcomes
    done = (await review.list_orders(first, "closed", item.order_no)).items[0]
    assert done.approval_status == "approved" and done.legs[0].status == "ready"
    assert await work(lab) == (1, 1)
    for (x, y, z, w), (a, b, c, d) in zip(before, await quota(lab), strict=True):
        assert (x - a, z - c, w - d) == (1, 1, 0) and y > b
    assert (await review.list_orders(owner, "pending", item.order_no)).total == 0


@pytest.mark.parametrize("action", ["reject", "cancel", "expire"])
async def test_return_without_work(lab: Lab, action: Literal["reject", "cancel", "expire"]) -> None:
    await policy(lab)
    item = await draft(lab, 2 if action == "expire" else 1800)
    if action == "expire":
        before = await quota(lab)
        await asyncio.sleep(2.05)
        for op, actor in (("approve", 2), ("reject", 2), ("cancel", 0)):
            with pytest.raises(ApiError) as exc:
                await act(lab, item, lab.people[actor], op)
            assert (exc.value.status_code, exc.value.code) == (409, "STATE_CONFLICT")
        assert await quota(lab) == before and await work(lab) == (0, 0)
        await review.expire(lab.settings)
        assert await review.expire(lab.settings) == 0
    else:
        actor = lab.people[0 if action == "cancel" else 2]
        await act(lab, item, actor, action)
        with pytest.raises(ApiError):
            await act(lab, item, actor, action)
    done = (await review.list_orders(lab.people[2], "closed", item.order_no)).items[0]
    assert (
        done.legs[0].status
        == {"expire": "expired", "reject": "rejected_policy", "cancel": "cancelled"}[action]
    )
    assert await work(lab) == (0, int(action != "expire"))
    assert (await quota(lab))[-1] == (0, 0, 0, 1)


async def test_cancel_crossing_deadline_rolls_back_decision_and_audit(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    """初查时尚有效，写入审计后跨过期限，不能抢先把过期单标成取消。"""
    await policy(lab)
    item = await draft(lab, ttl=5)
    before = await quota(lab)
    deadline = datetime.fromisoformat(item.expires_at)
    insert = review.insert_audit
    crossed = False

    async def wait_after_audit(db: AsyncConnection, event: AuditEvent) -> None:
        nonlocal crossed
        await insert(db, event)
        now = await db.scalar(text("SELECT clock_timestamp()"))
        await asyncio.sleep(max(0.0, (deadline - now).total_seconds()) + 0.05)
        crossed = await db.scalar(text("SELECT clock_timestamp()")) >= deadline

    monkeypatch.setattr(review, "insert_audit", wait_after_audit)
    with pytest.raises(ApiError) as exc:
        await act(lab, item, lab.people[0], "cancel")
    assert crossed and (exc.value.status_code, exc.value.code) == (409, "STATE_CONFLICT")
    assert await quota(lab) == before and await work(lab) == (0, 0)
    pending = (await review.list_orders(lab.people[0], "pending", item.order_no)).items[0]
    assert not pending.can_cancel and pending.legs[0].status == "blocked_approval"
    await review.expire(lab.settings)
    assert await review.expire(lab.settings) == 0
    done = (await review.list_orders(lab.people[0], "closed", item.order_no)).items[0]
    assert done.status == done.approval_status == done.legs[0].status == "expired"
    assert (await quota(lab))[-1] == (0, 0, 0, 1) and await work(lab) == (0, 0)


@pytest.mark.parametrize("change", ["actor", "revoke", "handover", "capacity"])
async def test_approval_revalidates_and_rolls_back(lab: Lab, change: str) -> None:
    await policy(lab)
    item = await draft(lab)
    _, future, one, two, _ = lab.people
    before = await quota(lab)
    with audit_principal_scope(), correlation_scope():
        if change == "handover":
            params = {**lab.bound(), "owner_id": future.account_id}
            await lab.write("handover.request", actor=one, **params)
            await lab.write("handover.confirm", actor=two, **params)
        elif change == "revoke":
            await lab.write("credential.revoke", credential_id=lab.cid)
        elif change == "actor":
            async with lab.db.begin() as db:
                await db.execute(
                    text("UPDATE user_account SET dept='外部' WHERE id=:u"), {"u": one.account_id}
                )
            with pytest.raises(ApiError):
                await review.list_orders(one)
        else:
            lab.settings.notify_flags["publisher"] = False
    with pytest.raises(ApiError) as info:
        await act(lab, item, one)
    assert info.value.status_code in (401, 403, 409)
    assert await work(lab) == (0, 0) and await quota(lab) == before


async def test_quota_minute(lab: Lab) -> None:
    await policy(lab)
    async with lab.db.begin() as db:
        # 先造上一分钟已满，再用真实数据库时间越窗。生产触发器禁止窗口倒退。
        await db.execute(
            text("""INSERT INTO notify_draft_quota
          (scope_kind,scope_id,window_created,window_epoch)
          VALUES('principal',:id,4,floor(extract(epoch FROM clock_timestamp())/60)-1)"""),
            {"id": lab.pid},
        )
        left = await db.scalar(text("SELECT 60-mod(extract(epoch FROM clock_timestamp()),60)"))
    if left < 3:
        await asyncio.sleep(float(left) + 0.05)
    item = await draft(lab)
    x, y, z, w = (await quota(lab))[-1]
    assert (x, z, w) == (1, 1, 1) and y > 0
    await act(lab, item, lab.people[0], "cancel")
    async with lab.db.begin() as db:
        await db.execute(
            text("""UPDATE notify_draft_quota SET window_created=4,
          window_epoch=floor(extract(epoch FROM clock_timestamp())/60)
          WHERE scope_kind='principal' AND scope_id=:id"""),
            {"id": lab.pid},
        )
    with pytest.raises(ApiError) as info:
        await draft(lab)
    assert info.value.status_code == 429 and (await quota(lab))[-1] == (0, 0, 0, 4)


async def test_approved_sms_recovers_after_restart(
    lab: Lab, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = await sms_lab(lab, monkeypatch, category="notice", free=0)
    await refresh_leases(lab)
    with audit_principal_scope(), correlation_scope():
        receipt = await fake.send()
    assert receipt.legs[0].status == "blocked_approval"
    await close_runtime_resources()
    actor = lab.people[2]
    item = (await review.list_orders(actor, number=receipt.order_no)).items[0]
    assert item.sms_segments > 0 and not fake.admission.estimates
    await refresh_leases(lab)
    assert (await act(lab, item, actor)).legs[0].status == "ready"
    await close_runtime_resources()
    with audit_principal_scope(), correlation_scope():
        await refresh_leases(lab)
        assert await coordinator.handoff(lab.settings, item.order_no)
        assert not await coordinator.handoff(lab.settings, item.order_no)
    assert fake.admission.estimates == [item.sms_segments]


@pytest.mark.parametrize("change", ["budget", "department"])
async def test_sms_draft_rechecks_live_terms_before_approval(
    lab: Lab, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """待审期间预算缩减或模板移出本部门，审批不能生成工作或释放草稿配额。"""
    fake = await sms_lab(lab, monkeypatch, category="notice", free=0)
    with audit_principal_scope(), correlation_scope():
        receipt = await fake.send()
    approver = lab.people[2]
    item = (await review.list_orders(approver, number=receipt.order_no)).items[0]
    assert item.sms_segments > 1 and item.can_decide
    before = await quota(lab)
    if change == "budget":
        await lab.write("budget.advance", version=2, daily_segments=item.sms_segments - 1)
    else:
        async with lab.db.begin() as db:
            await db.execute(
                text("UPDATE sms_template SET dept='其他部门' WHERE id=:tid"), {"tid": fake.tid}
            )
    await refresh_leases(lab)
    with pytest.raises(ApiError) as exc:
        await act(lab, item, approver)
    assert exc.value.status_code == 403
    assert ("短信额度不足" in exc.value.message) == (change == "budget")
    assert await quota(lab) == before and await work(lab) == (0, 0)
    pending = (await review.list_orders(approver, number=receipt.order_no)).items[0]
    assert pending.legs[0].status == "blocked_approval"
    assert not await coordinator.handoff(lab.settings, item.order_no)
    assert not fake.admission.estimates
    if change == "budget":
        await lab.write("budget.advance", version=3, daily_segments=item.sms_segments)
        await refresh_leases(lab)
        assert (await act(lab, item, approver)).legs[0].status == "ready"
    else:
        assert (await act(lab, item, approver, "reject")).status == "rejected"
    assert (await quota(lab))[-1][:3] == (0, 0, 0)


@pytest.mark.parametrize("limit", ["app", "principal", "credential"])
async def test_sms_draft_rechecks_spent_segments(
    lab: Lab, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    """两单先后待审，第一单的真实桥接消耗必须计入第二单的可用额度。"""
    fake = await sms_lab(lab, monkeypatch, category="notice", free=0)
    if limit == "app":
        await lab.write("budget.advance", version=2, daily_segments=3)
    elif limit == "principal":
        await lab.write(
            "policy.advance",
            **lab.proposal(
                version=3,
                owner_generation=1,
                channels=["sms"],
                auto_sms=True,
                daily_segments=3,
                free_limit=0,
            ),
        )
    else:
        key = await lab.write(
            "credential.create",
            **lab.bound(),
            credential_id=str(uuid4()),
            scopes=["send", "query"],
            ttl_seconds=900,
            daily_cap=3,
        )
        assert key is not None
        lab.key = key
    with audit_principal_scope(), correlation_scope():
        first, second = await fake.send(), await fake.send()
    approver = lab.people[2]
    a = (await review.list_orders(approver, number=first.order_no)).items[0]
    b = (await review.list_orders(approver, number=second.order_no)).items[0]
    assert a.sms_segments == b.sms_segments == 2
    await refresh_leases(lab)
    await act(lab, a, approver)
    with audit_principal_scope(), correlation_scope():
        assert await coordinator.handoff(lab.settings, a.order_no)
    assert fake.admission.estimates == [2]
    before = await quota(lab)
    await refresh_leases(lab)
    with pytest.raises(ApiError) as exc:
        await act(lab, b, approver)
    assert exc.value.status_code == 403
    assert await quota(lab) == before and await work(lab) == (0, 1)
    assert not await coordinator.handoff(lab.settings, b.order_no)
    assert fake.admission.estimates == [2]
    assert (await act(lab, b, lab.people[0], "cancel")).status == "cancelled"


@pytest.mark.parametrize("rest", [False, True])
async def test_expiry_keeps_running_when_approval_closes(
    lab: Lab, monkeypatch: pytest.MonkeyPatch, rest: bool
) -> None:
    """关闭审批后旧草稿仍按数据库时间结案，不接受决策或新草稿。"""
    await policy(lab)
    item = await draft(lab, ttl=3)
    before = await quota(lab)
    lab.settings.notify_flags = {**disabled_flags(), "rest_v2": rest}
    lab.settings.notify_approved_flags = frozenset({"rest_v2"} if rest else ())
    with pytest.raises(ApiError) as exc:
        await act(lab, item, lab.people[2])
    assert exc.value.status_code == 403
    assert await quota(lab) == before
    await asyncio.sleep(3.05)

    async def stop_after_round(seconds: float) -> None:
        assert seconds == 5
        raise asyncio.CancelledError

    monkeypatch.setattr(review, "asyncio", SimpleNamespace(sleep=stop_after_round))
    for _ in range(2):
        with pytest.raises(asyncio.CancelledError):
            await review.watch(lab.settings)
        assert (await quota(lab))[-1] == (0, 0, 0, 1)
        assert await work(lab) == (0, 0)
    async with lab.db.connect() as db:
        row = (
            await db.execute(
                text("""SELECT o.overall_status,o.terminal_at IS NOT NULL,v.status,
                    v.quota_released,l.status FROM notify_order o
                    JOIN notify_approval v USING(order_id) JOIN notify_leg l USING(order_id)
                    WHERE o.order_no=:number"""),
                {"number": item.order_no},
            )
        ).one()
        assert tuple(row) == ("expired", True, "expired", True, "expired")


@pytest.mark.parametrize("batch_size", [1, 8])
async def test_expiry_continues_past_locked_draft(lab: Lab, batch_size: int, monkeypatch) -> None:
    """首笔审批锁被占用时，其他过期草稿仍能释放占用，稍后再回收首笔。"""
    await policy(lab)
    monkeypatch.setattr(review, "_EXPIRY_BATCH", batch_size)
    cursor = review.ExpiryCursor()
    first, second = await draft(lab, 2), await draft(lab, 3)
    reviewer = lab.people[2]
    async with lab.db.connect() as db:
        wait = await db.scalar(
            text("""SELECT extract(epoch FROM max(expires_at)-clock_timestamp())
                    FROM notify_order WHERE order_no IN (:first,:second)"""),
            {"first": first.order_no, "second": second.order_no},
        )
    await asyncio.sleep(max(0.0, float(wait)) + 0.05)
    async with lab.db.begin() as db:
        await db.execute(
            text("SELECT order_id FROM notify_order WHERE order_no=:n FOR UPDATE"),
            {"n": first.order_no},
        )
        async with asyncio.timeout(3):
            if batch_size == 1:
                assert await review.expire(lab.settings, cursor) == 0
            assert await review.expire(lab.settings, cursor) == 1
        pending = await review.list_orders(reviewer, number=first.order_no)
        assert [r.order_no for r in pending.items] == [first.order_no]
        assert (await quota(lab))[-1][0] == 1
    if batch_size == 1:
        assert await review.expire(lab.settings, cursor) == 0
    assert await review.expire(lab.settings, cursor) == 1
    assert await review.expire(lab.settings, cursor) == 0
    assert (await quota(lab))[-1][:3] == (0, 0, 0)
    assert await work(lab) == (0, 0)
    for draft_item in (first, second):
        closed = await review.list_orders(reviewer, "closed", number=draft_item.order_no)
        assert len(closed.items) == 1
        assert closed.items[0].status == closed.items[0].approval_status == "expired"
