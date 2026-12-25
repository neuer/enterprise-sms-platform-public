"""独立签发端、PG 时钟、追加授权与 Copilot 双回避。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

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
from tests.integration.notify_fixtures import channel_keys as channel_keys
from tests.integration.notify_fixtures import lab as lab
from tests.integration.notify_host_fixtures import facts, setup
from tests.integration.notify_review_fixtures import act
from tests.notify_host_fixture import Host, tag
from tests.support.notify_request import payload

pytestmark = [
    SECURITY_SESSION_POSTGRES_MARK,
    pytest.mark.asyncio,
    pytest.mark.usefixtures("channel_keys"),
]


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
