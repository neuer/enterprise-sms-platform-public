"""独立签发端、PG 时钟、追加授权与 Copilot 双回避。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.core.auth.principal_context import audit_principal_scope
from app.core.correlation import correlation_scope
from app.core.errors import ApiError
from app.services.notify import orders, review
from app.services.notify.contracts import NotifySend
from tests.integration.auth_flow_fixtures import SECURITY_SESSION_POSTGRES_MARK
from tests.integration.auth_flow_fixtures import flow_owner as flow_owner
from tests.integration.notify_fixtures import Lab
from tests.integration.notify_fixtures import lab as lab
from tests.integration.test_notify_orders_postgres import channel_keys as channel_keys
from tests.integration.test_notify_orders_postgres import payload, refresh_leases
from tests.integration.test_notify_review_postgres import act, policy
from tests.notify_host_fixture import Host, tag

pytestmark = [
    SECURITY_SESSION_POSTGRES_MARK,
    pytest.mark.asyncio,
    pytest.mark.usefixtures("channel_keys"),
]


async def setup(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, copilot: bool = False
) -> tuple[Host, dict[str, Any], str]:
    await policy(lab)
    lab.pid, lab.policy, lab.cid = (str(uuid4()) for _ in range(3))
    await lab.write(
        "principal.create",
        **lab.proposal(),
        kind="standard_service" if copilot else "ai_agent",
        host_issuer="registered",
        require_initiator=copilot,
        name="copilot" if copilot else "agent",
        owner_id=lab.people[2].account_id,
    )
    key = await lab.write(
        "credential.create",
        **lab.bound(),
        credential_id=lab.cid,
        scopes=["discover", "send", "preview", "query", "templates"],
        ttl_seconds=900,
    )
    assert key
    lab.key = key
    actor = await lab.auth()
    issuer = Host(actor, tmp_path, monkeypatch)
    if copilot:
        issuer.inner["initiator_id"] = str(lab.people[3].account_id)
    await lab.write(
        "template.create",
        template_id=2,
        version=1,
        channel="wecom_app",
        category="notice",
        source="工单 {1} 通知 {2}",
        variables=[
            dict(name="code", pos=1, max_len=20, source="validated_id_regex"),
            dict(name="who", pos=2, max_len=40, source="host_injected"),
        ],
    )
    async with lab.db.begin() as db:
        now, checksum = (
            await db.execute(
                text("""
            SELECT floor(extract(epoch FROM clock_timestamp()))::bigint,content_digest
            FROM notify_app_template_grant WHERE app_id=:a AND template_id=2
        """),
                {"a": lab.aid},
            )
        ).one()
    issuer.fields.update(iat=now - 10, exp=now + 180)
    data = payload()
    data["content_spec"].update(template_id=2, variables={"code": "incident-x"})
    issuer.bind(data, checksum)
    data["auth_envelope"] = issuer.token()
    await refresh_leases(lab)
    return issuer, data, checksum


async def facts(lab: Lab) -> tuple[int, ...]:
    async with lab.db.connect() as db:
        row = (
            await db.execute(
                text("""
          SELECT (SELECT count(*) FROM notify_order WHERE app_id=:id),
                 (SELECT count(*) FROM notify_order_jti WHERE app_id=:id),
                 (SELECT count(*) FROM notify_intent_guard WHERE app_id=:id),
                 (SELECT count(*) FROM notify_leg l JOIN notify_order o USING(order_id)
                       WHERE o.app_id=:id),
                 (SELECT count(*) FROM notify_approval a JOIN notify_order o USING(order_id)
                       WHERE o.app_id=:id)
        """),
                {"id": lab.aid},
            )
        ).one()
        return tuple(row)


async def emit(lab: Lab, issuer: Host, request: dict[str, Any]):
    with audit_principal_scope(issuer.actor.identity), correlation_scope():
        return await orders.send(
            issuer.actor, NotifySend.model_validate(request), settings=lab.settings
        )


async def test_proof_without_writes(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issuer, data, checksum = await setup(lab, tmp_path, monkeypatch)
    who = issuer.actor
    choices = await orders.templates(who, settings=lab.settings)
    assert [(x.template_id, x.variable_names) for x in choices.items] == [(2, ["code"])]
    valid = issuer.fields.copy()
    for change in (
        {"exp": valid["iat"] + 1},
        {"iat": valid["iat"] + 200, "exp": valid["exp"] + 130},
        {"plan_digest": "1" * 64},
    ):
        issuer.fields = valid | change
        with pytest.raises(ApiError) as caught:
            await emit(lab, issuer, data | {"auth_envelope": issuer.token()})
        assert caught.value.status_code == 403
    issuer.fields = valid
    with pytest.raises(ApiError):
        await emit(lab, issuer, payload())
    for params in ({"code": "new"}, {"code": "incident-x", "who": "privatevariable"}):
        with pytest.raises(ApiError):
            await emit(
                lab, issuer, data | {"content_spec": data["content_spec"] | {"variables": params}}
            )
    issuer.inner["targets"][0]["channel_coords"]["wecom_app"] = "other"
    with pytest.raises(ApiError):
        await emit(lab, issuer, data | {"auth_envelope": issuer.token()})
    assert await facts(lab) == (0, 0, 0, 0, 0)
    with audit_principal_scope(issuer.actor.identity), correlation_scope():
        estimate = await orders.preview(who, NotifySend.model_validate(data), settings=lab.settings)
    assert estimate.requires_human_approval and estimate.plan_digest == valid["plan_digest"]
    assert await facts(lab) == (0, 0, 0, 0, 0)


async def test_only_same_plan_new_jti(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issuer, data, checksum = await setup(lab, tmp_path, monkeypatch)
    receipt = await emit(lab, issuer, data)
    assert receipt.overall_status == "pending_approval"
    assert await emit(lab, issuer, data | {"auth_envelope": issuer.token()}) == receipt
    assert await facts(lab) == (1, 1, 1, 1, 1)
    valid = issuer.fields.copy()
    for offset, duration, jti in ((0, 1, tag()), (1, 0, tag()), (1, 1, valid["jti"])):
        issuer.fields = dict(valid, iat=valid["iat"] + offset, exp=valid["exp"] + duration, jti=jti)
        with pytest.raises(ApiError) as conflict:
            await emit(lab, issuer, data | {"auth_envelope": issuer.token()})
        assert conflict.value.status_code == 409
    issuer.fields = dict(valid, iat=valid["iat"] + 5, exp=valid["exp"] + 15, jti=tag())
    renewal = data | {"auth_envelope": issuer.token()}
    copies = await asyncio.gather(*(emit(lab, issuer, renewal) for _ in range(3)))
    assert all(r.order_no == receipt.order_no and r.state_version == 2 for r in copies)
    assert await facts(lab) == (1, 2, 1, 1, 1)
    async with lab.db.connect() as db:
        assert (
            await db.scalar(
                text("""
            SELECT extract(epoch FROM auth_expires_at)::bigint FROM notify_order WHERE app_id=:a
        """),
                {"a": lab.aid},
            )
            == valid["exp"] + 15
        )
        assert not await db.scalar(
            text("""
            SELECT EXISTS(SELECT FROM audit_log WHERE to_jsonb(audit_log)::text
                ~ '(privatecoord|privatevariable|intent_token)')
        """)
        )
    with pytest.raises(ApiError):
        await emit(lab, issuer, data | {"biz_id": tag()})
    issuer.inner["targets"][0]["channel_coords"]["wecom_app"] = "changed"
    issuer.bind(data, checksum)
    with pytest.raises(ApiError) as changed:
        await emit(lab, issuer, data | {"auth_envelope": issuer.token()})
    assert changed.value.status_code == 409
    issuer.inner["targets"][0]["channel_coords"]["wecom_app"] = "privatecoord"
    issuer.fields = dict(valid, iat=valid["iat"] + 6, exp=valid["exp"] + 20, jti=tag())
    await lab.write("credential.revoke", credential_id=lab.cid)
    with pytest.raises(ApiError):
        await emit(lab, issuer, data | {"auth_envelope": issuer.token()})
    assert await facts(lab) == (1, 2, 1, 1, 1)


async def test_copilot_two_recusals(
    lab: Lab, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issuer, data, checksum = await setup(lab, tmp_path, monkeypatch, copilot=True)
    original = issuer.fields.copy()
    issuer.inner["initiator_id"] = str(lab.people[4].account_id)
    issuer.bind(data, checksum)
    with pytest.raises(ApiError):
        await emit(lab, issuer, data | {"auth_envelope": issuer.token()})
    issuer.fields = original
    receipt = await emit(lab, issuer, data)
    item = (await review.list_orders(lab.people[2], number=receipt.order_no)).items[0]
    for approver in lab.people[2:4]:
        with pytest.raises(ApiError) as cannot:
            await act(lab, item, approver)
        assert cannot.value.status_code == 403
    assert await facts(lab) == (1, 1, 1, 1, 1)
