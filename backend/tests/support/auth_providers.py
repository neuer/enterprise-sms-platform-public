"""认证测试共享的目录配置和身份提供方。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.auth.backends import (
    AuthenticatedIdentity,
    AuthenticationPurpose,
    InvalidCredentials,
)
from app.core.auth.ldap_real import LdapConfig
from app.core.auth.ldap_timing import LdapTimingProfile
from app.services.auth_provider import ProviderRecord, ProviderTestResult


def ldap_config(**kwargs: Any) -> LdapConfig:
    profile = LdapTimingProfile(
        version=1,
        server=kwargs["server"],
        service_bind_dn=kwargs["bind_dn"],
        sink_dn="CN=timing-sink,OU=NoAccounts,DC=example,DC=com",
        safety_contract="non_account_rejection",
        approval_ref="test-only",
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    return LdapConfig(**kwargs, timing_profile=profile)


def provider_record(
    *,
    code: str,
    kind: str,
    enabled: bool = True,
) -> ProviderRecord:
    now = datetime(2026, 7, 16, 8, tzinfo=UTC)
    config: dict[str, object] = {} if kind == "local" else {"server": "ldaps://dc.example:636"}
    return ProviderRecord(
        id=1 if code == "local" else 2,
        code=code,
        name="本地账号" if code == "local" else "AD 账号",
        kind=kind,
        enabled=enabled,
        draft_config=config,
        active_config=config if enabled else None,
        draft_version=1,
        tested_version=1 if enabled and kind != "local" else None,
        active_version=1 if enabled and kind != "local" else None,
        last_tested_at=None,
        last_test_status=None,
        created_at=now,
        updated_at=now,
    )


class FakeProviderRepository:
    def __init__(self, *records: ProviderRecord) -> None:
        self.records = {record.code: record for record in records}

    async def get(self, code: str) -> ProviderRecord:
        return self.records[code]


class RecordingProviderKind:
    def __init__(
        self,
        provider_code: str,
        *,
        fails: bool = False,
        valid_password: str | None = None,
    ) -> None:
        self.provider_code = provider_code
        self.fails = fails
        self.valid_password = valid_password
        self.calls: list[tuple[str, str]] = []
        self.purposes: list[AuthenticationPurpose] = []

    def auth_flow(self) -> str:
        return "password"

    def validate_config(self, config: dict[str, object]) -> dict[str, object]:
        return config

    async def test_config(self, config: dict[str, object]) -> ProviderTestResult:
        return ProviderTestResult(True, "OK")

    async def authenticate(
        self,
        record: ProviderRecord,
        login_name: str,
        password: str,
        *,
        purpose: AuthenticationPurpose,
    ) -> AuthenticatedIdentity:
        self.calls.append((login_name, password))
        self.purposes.append(purpose)
        if self.fails or (self.valid_password is not None and password != self.valid_password):
            raise InvalidCredentials("uniform failure")
        return AuthenticatedIdentity(
            provider_code=record.code,
            login_name=login_name,
            external_subject=f"{record.code}:{login_name}",
            display_name=login_name,
            dept="研发部",
            groups=("CN=SMS-Viewers",),
        )
