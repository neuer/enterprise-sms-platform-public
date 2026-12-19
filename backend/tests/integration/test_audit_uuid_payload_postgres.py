"""审计载荷中的 UUID/随机引用不得因手机号形状片段被 ck_audit_payload_no_pii 拒绝。

str(uuid4()) 末段 12 位 hex 约 0.045% 会形成独立的「1 开头 11 位数字」。这里用固定的
碰撞值驱动真实数据库约束，覆盖历史载荷形状。
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.correlation import correlation_scope
from app.core.runtime_resources import bind_connection_system_audit, close_runtime_resources

pytestmark = pytest.mark.skipif(
    "SECURITY_SESSION_POSTGRES_DSN" not in os.environ,
    reason="requires isolated migrated PostgreSQL",
)

# 末段 hex 含独立的「1 开头 11 位数字」，与约束的手机号模式碰撞。
PHONE_SHAPED_A = UUID("00000000-0000-4000-8000-a12345678901")
# vendor_test_manager 生成的 checkpoint 形如 vendor-activation-<UTC>-<12 位随机 hex>。
PHONE_SHAPED_CHECKPOINT = "vendor-activation-20261010T010203Z-a12345678901"


@pytest.fixture
async def owner() -> AsyncIterator[tuple[AsyncEngine, URL]]:
    url = make_url(os.environ["SECURITY_SESSION_POSTGRES_DSN"])
    engine = create_async_engine(url)
    try:
        yield engine, url
    finally:
        await close_runtime_resources()
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "legacy_payload",
    [
        {"request_id": str(PHONE_SHAPED_A), "state": "failed"},
        {"operation_id": str(PHONE_SHAPED_A), "publish_state": "file_committed"},
        {"correlation_id": str(PHONE_SHAPED_A), "count": 1, "outcome": "succeeded"},
        {"count": 1, "operation_id": str(PHONE_SHAPED_A)},
        {"checkpoint_id": PHONE_SHAPED_CHECKPOINT, "count": 1},
    ],
)
async def test_phone_shaped_reference_is_rejected_inside_audit_payload(
    owner: tuple[AsyncEngine, URL],
    legacy_payload: dict[str, object],
) -> None:
    """对照：约束不放宽，旧载荷原样抄入碰撞引用必然被 CHECK 拒绝。"""

    engine, _ = owner
    async with engine.connect() as connection:
        await connection.begin()
        with correlation_scope():
            await bind_connection_system_audit(
                connection, actor_name="audit-uuid-probe", action="audit_uuid_probe"
            )
            with pytest.raises(IntegrityError) as caught:
                await connection.execute(
                    text(
                        """
                        INSERT INTO audit_log(
                          actor,actor_subject_kind,role,action,object_type,object_id,after_val
                        ) VALUES(
                          'audit-uuid-probe','system','system','audit_uuid_probe',
                          'audit_uuid_probe','probe',CAST(:after AS jsonb)
                        )
                        """
                    ),
                    {"after": json.dumps(legacy_payload)},
                )
        await connection.rollback()
    assert "ck_audit_payload_no_pii" in str(caught.value)
