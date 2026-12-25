"""Web 会话测试的客户端、请求和依赖覆盖。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.core.auth.accounts import PlatformAccount
from app.core.auth.backends import AuthenticatedIdentity
from app.core.auth.jwt import JwtService
from app.core.auth.runtime import (
    AuthFacade,
    LoginSuccess,
    PasswordChangeRequired,
    get_auth_facade,
)
from app.core.errors import ApiError
from app.main import create_app
from app.services.auth_provider import ProviderSummary
from tests.support.auth_runtime import FakeAuthService, FakeHasher, FakeUserRepository
from tests.support.auth_session import SessionStore

TAB_ID = "c" * 32


def user() -> PlatformAccount:
    return PlatformAccount(
        account_id=8,
        identity_id=18,
        provider_code="local",
        login_name="operator01",
        normalized_login_name="operator01",
        display_name="测试用户",
        dept="研发部",
        role="operator",
        security_version=3,
        account_enabled=True,
        identity_enabled=True,
    )


class FakeAuthFacade:
    def __init__(self) -> None:
        self.login_calls: list[tuple[str, str, str, str, str, str | None]] = []
        self.initial_changes: list[tuple[str, str, str]] = []
        self.daily_changes: list[tuple[str, str, str, str]] = []
        self.logout_tokens: list[str] = []
        self.logout_calls: list[tuple[str, str, str | None]] = []
        self.force_calls: list[tuple[str, str, str]] = []
        self.refresh_calls: list[tuple[str, str, str]] = []

    async def list_providers(self) -> tuple[ProviderSummary, ...]:
        return (
            ProviderSummary("local", "本地账号", "password"),
            ProviderSummary("ad", "AD 账号", "password"),
        )

    def password_policy(self) -> dict[str, int | bool | str]:
        return {
            "min_length": 12,
            "max_length": 128,
            "required_character_classes": 3,
            "forbid_username": True,
            "description": "12–128 位，至少包含大小写字母、数字、特殊字符中的三类，不能包含用户名；"
            "服务端检查常见或泄露密码",
        }

    async def login(
        self,
        provider_code: str,
        username: str,
        password: str,
        ip: str,
        tab_id: str | None = None,
        prior_refresh_token: str | None = None,
        *,
        session_mode: str = "refresh",
    ) -> LoginSuccess | PasswordChangeRequired:
        self.login_calls.append(
            (provider_code, username, password, ip, tab_id, prior_refresh_token, session_mode)
        )
        if provider_code == "disabled":
            raise ApiError(403, "AUTH_PROVIDER_DISABLED", "所选认证源未启用", None)
        if password == "temporary":
            return PasswordChangeRequired("change.jwt")
        if password != "correct":
            raise ApiError(401, "UNAUTHORIZED", "用户名或密码错误", None)
        if session_mode == "access_only":
            return LoginSuccess(
                "signed.jwt",
                "",
                900,
                0,
                user(),
                "access_only",
            )
        return LoginSuccess(
            "signed.jwt",
            "refresh.jwt",
            900,
            604800,
            user(),
            "refresh",
        )

    async def refresh(self, refresh_token: str, ip: str, tab_id: str) -> LoginSuccess:
        self.refresh_calls.append((refresh_token, ip, tab_id))
        if refresh_token != "refresh.jwt":
            raise ApiError(401, "UNAUTHORIZED", "刷新令牌无效或已使用", None)
        return LoginSuccess(
            "rotated.jwt",
            "rotated-refresh.jwt",
            900,
            604800,
            user(),
            "refresh",
        )

    async def change_initial_password(
        self,
        token: str,
        new_password: str,
        ip: str,
    ) -> None:
        self.initial_changes.append((token, new_password, ip))

    async def change_password(
        self,
        token: str,
        current_password: str,
        new_password: str,
        ip: str,
    ) -> None:
        self.daily_changes.append((token, current_password, new_password, ip))

    async def logout(
        self,
        token: str,
        ip: str,
        refresh_token: str | None = None,
    ) -> None:
        self.logout_tokens.append(token)
        self.logout_calls.append((token, ip, refresh_token))

    async def force_logout(self, token: str, username: str, ip: str) -> None:
        self.force_calls.append((token, username, ip))


def client(facade: FakeAuthFacade | AuthFacade) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_auth_facade] = lambda: facade
    return TestClient(app)


def login_payload(
    password: str = "correct",
    *,
    session_mode: str = "refresh",
) -> dict[str, str | None]:
    payload: dict[str, str | None] = {
        "provider_code": "local",
        "username": "operator01",
        "password": password,
        "session_mode": session_mode,
    }
    if session_mode == "refresh":
        payload["tab_id"] = TAB_ID
    return payload


def real_login_facade() -> AuthFacade:
    value = user()
    identity = AuthenticatedIdentity(
        provider_code="local",
        login_name="operator01",
        external_subject="local:operator01",
        display_name="测试用户",
        dept="研发部",
        groups=(),
        account=value,
    )
    users = FakeUserRepository(value)
    tokens = JwtService(
        "a-jwt-secret-that-is-long-enough-for-hs256-tests",
        SessionStore(),
        security_session_loader=users.load_security_session,
    )
    return AuthFacade(FakeAuthService(identity), users, tokens, FakeHasher())
