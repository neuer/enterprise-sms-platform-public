"""会话测试的独立内存存储和签发输入。"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any

from app.core.auth.jwt import (
    JwtClaims,
    JwtService,
)

TAB_ID = "a" * 32
SECRET = "a-jwt-secret-that-is-long-enough-for-hs256-tests"


class SessionStore:
    """会话所需的键值操作与 JWT、策略脚本，每个场景独立创建。"""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.ttls: dict[str, int] = {}

    async def get(self, key: str) -> Any:
        return self.values.get(key)

    async def set(self, key: str, value: Any, *, ex: int) -> None:
        self.values[key] = value
        if ex > 0:
            self.ttls[key] = ex

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)
        self.ttls.pop(key, None)

    async def increment(self, key: str, *, window_s: int) -> int:
        value = int(self.values.get(key, 0)) + 1
        self.values[key] = value
        return value

    async def eval(self, script: str, numkeys: int, *args: Any) -> Any:
        from app.core.auth.jwt import eval_memory_jwt_script
        from app.core.auth.session_policy import eval_memory_session_policy

        jwt_result = eval_memory_jwt_script(self.values, script, args)
        if jwt_result is not None:
            return jwt_result
        policy_result = eval_memory_session_policy(self.values, script, args)
        if policy_result is not None or "auth-session-policy-" in script:
            return policy_result
        raise AssertionError(f"unexpected session script keys={numkeys}")


def access_claims(
    *,
    role: str = "operator",
    security_version: int = 1,
) -> JwtClaims:
    return JwtClaims(
        account_id=8,
        identity_id=18,
        provider_code="local",
        login_name="operator01",
        display_name="开发操作员",
        dept="业务一部",
        role=role,  # type: ignore[arg-type]
        security_version=security_version,
    )


def unbound_ad_claims() -> JwtClaims:
    return JwtClaims(
        account_id=8,
        identity_id=18,
        provider_code="ad",
        login_name="ad.user",
        display_name="目录用户",
        dept="研发部",
        role="operator",
        security_version=1,
    )


def ad_claims(
    *,
    now: datetime,
    deadline_s: int = 600,
    auth_time: float | None = None,
) -> JwtClaims:
    started = auth_time if auth_time is not None else now.timestamp()
    return replace(
        unbound_ad_claims(),
        auth_time=started,
        reauth_deadline=started + deadline_s,
        auth_policy_version=1,
    )


async def seed_policy(
    service: JwtService,
    minutes: int = 480,
    version: int = 1,
    *,
    min_accepted_policy_revision: int = 1,
) -> JwtService:
    await service.publish_ad_session_policy(
        minutes,
        version=version,
        min_accepted_policy_revision=min_accepted_policy_revision,
    )
    return service
