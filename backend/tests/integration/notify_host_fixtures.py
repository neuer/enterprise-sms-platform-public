"""以隔离数据库时钟签发通知宿主凭据并查询授权相关事实。"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text

from tests.integration.notify_fixtures import Lab, refresh_leases
from tests.integration.notify_review_fixtures import policy
from tests.notify_host_fixture import Host
from tests.support.notify_request import payload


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
