from __future__ import annotations

from datetime import UTC, datetime
from ipaddress import ip_network

import pytest

from app.core.auth.accounts import SecurityPrincipal
from app.core.auth.admin_authorization import AdminAuthorization
from app.services.admin import (
    AdminService,
    AuditQuery,
    AuditRecord,
    ConfigRow,
    ConfigUpdate,
    InvalidAdminQuery,
    config_write_parameters,
)
from app.services.admin_step_up import AdminIntent, admin_intent

REVISION = datetime(2026, 1, 2, tzinfo=UTC)


def grant(updates):
    try:
        intent = admin_intent("config_update", "default", config_write_parameters(updates))
    except InvalidAdminQuery:
        intent = AdminIntent("config_update", "default", "invalid-input-unit-only")
    return AdminAuthorization(1, 10, 1, "local", intent)


ADMIN = SecurityPrincipal(1, 10, "admin01", "平台部", "admin")


class FakeRepository:
    def __init__(self) -> None:
        self.updates: list[tuple[tuple[ConfigUpdate, ...], SecurityPrincipal, str]] = []
        self.audit_queries: list[AuditQuery] = []

    async def list_configs(self) -> tuple[ConfigRow, ...]:
        return (
            ConfigRow("vendor_qps", "5", "int", "厂商 QPS", None, None),
            ConfigRow("reserved_realtime_qps", "2", "int", "实时预留", None, None),
            ConfigRow("report_poll_seconds", "60", "int", "报告轮询", None, None),
            ConfigRow("verify_otp_mask", "true", "bool", "验证码打码", None, None),
            ConfigRow(
                "alert_wecom_webhook",
                "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=current",
                "str",
                "Webhook",
                None,
                None,
            ),
            ConfigRow("alert_mail_to", "", "str", "收件人", None, None),
            ConfigRow("alert_smtp_host", "smtp", "str", "SMTP 主机", None, None),
            ConfigRow("sensitive_hit_action", "block", "str", "敏感词策略", None, None),
            ConfigRow("callback_allow_cidrs", "10.0.0.0/8", "str", "回调网段", None, None),
            ConfigRow("alert_smtp_port", "25", "int", "SMTP 端口", None, None),
            ConfigRow("fail_rate_threshold", "20", "int", "失败率", None, None),
            ConfigRow(
                "callback_retry_schedule",
                "60,300,900,3600,3600",
                "str",
                "回调重试",
                None,
                None,
            ),
        )

    async def update_configs(
        self,
        updates: tuple[ConfigUpdate, ...],
        *,
        authorization: AdminAuthorization,
        principal: SecurityPrincipal,
        ip: str,
    ) -> tuple[ConfigRow, ...]:
        self.updates.append((updates, principal, ip))
        return await self.list_configs()

    async def list_audits(self, query: AuditQuery) -> tuple[tuple[AuditRecord, ...], int]:
        self.audit_queries.append(query)
        return ((), 0)

    async def list_audit_actions(self) -> tuple[str, ...]:
        return ("config_update", "user_create")

    async def load_auth_session_policy(self):
        from app.core.auth.session_policy import AuthSessionPolicy

        return AuthSessionPolicy(1, 480)


@pytest.mark.asyncio
async def test_configs_are_grouped_and_sensitive_value_is_never_returned() -> None:
    service = AdminService(FakeRepository())

    items = await service.list_configs()

    webhook = next(item for item in items if item.key == "alert_wecom_webhook")
    assert webhook.value is None and webhook.configured is True and webhook.sensitive is True
    report = next(item for item in items if item.key == "report_poll_seconds")
    assert report.group == "运行调度" and report.beat_restart_required is True


@pytest.mark.asyncio
async def test_config_items_expose_registry_metadata_for_console_controls() -> None:
    service = AdminService(FakeRepository())

    items = await service.list_configs()

    vendor_qps = next(item for item in items if item.key == "vendor_qps")
    assert vendor_qps.default == "5"
    assert vendor_qps.min_value is None
    assert vendor_qps.max_value == 200
    assert vendor_qps.group == "运行调度"
    reserved_qps = next(item for item in items if item.key == "reserved_realtime_qps")
    assert reserved_qps.max_value == 199
    report = next(item for item in items if item.key == "report_poll_seconds")
    assert (report.min_value, report.max_value) == (10, 3_600)
    action = next(item for item in items if item.key == "sensitive_hit_action")
    assert action.min_value is None and action.max_value is None
    assert action.group == "发送策略"
    cidrs = next(item for item in items if item.key == "callback_allow_cidrs")
    assert cidrs.group == "安全控制"
    fail_rate = next(item for item in items if item.key == "fail_rate_threshold")
    assert fail_rate.group == "告警通知" and fail_rate.max_value == 100


@pytest.mark.asyncio
async def test_config_update_validates_types_duplicates_and_sensitive_keep_semantics() -> None:
    repository = FakeRepository()
    service = AdminService(repository)

    await service.update_configs(
        (
            ConfigUpdate("vendor_qps", "8", REVISION),
            ConfigUpdate("verify_otp_mask", "false", REVISION),
            ConfigUpdate("alert_wecom_webhook", None, REVISION),
        ),
        principal=ADMIN,
        ip="10.0.0.8",
        authorization=grant(
            (
                ConfigUpdate("vendor_qps", "8", REVISION),
                ConfigUpdate("verify_otp_mask", "false", REVISION),
                ConfigUpdate("alert_wecom_webhook", None, REVISION),
            )
        ),
    )

    assert repository.updates[0][0] == (
        ConfigUpdate("vendor_qps", "8", REVISION),
        ConfigUpdate("verify_otp_mask", "false", REVISION),
        ConfigUpdate("alert_wecom_webhook", None, REVISION),
    )
    with pytest.raises(InvalidAdminQuery, match="重复"):
        await service.update_configs(
            (ConfigUpdate("vendor_qps", "5", REVISION), ConfigUpdate("vendor_qps", "6", REVISION)),
            principal=ADMIN,
            ip="10.0.0.8",
            authorization=grant(
                (
                    ConfigUpdate("vendor_qps", "5", REVISION),
                    ConfigUpdate("vendor_qps", "6", REVISION),
                )
            ),
        )
    with pytest.raises(InvalidAdminQuery, match="正整数"):
        await service.update_configs(
            (ConfigUpdate("vendor_qps", "0", REVISION),),
            principal=ADMIN,
            ip="10.0.0.8",
            authorization=grant((ConfigUpdate("vendor_qps", "0", REVISION),)),
        )
    with pytest.raises(InvalidAdminQuery, match="布尔"):
        await service.update_configs(
            (ConfigUpdate("verify_otp_mask", "yes", REVISION),),
            principal=ADMIN,
            ip="10.0.0.8",
            authorization=grant((ConfigUpdate("verify_otp_mask", "yes", REVISION),)),
        )


@pytest.mark.asyncio
async def test_audit_query_requires_aware_ordered_range() -> None:
    repository = FakeRepository()
    service = AdminService(repository)
    start = datetime(2026, 7, 12, 8, tzinfo=UTC)
    end = datetime(2026, 7, 12, 9, tzinfo=UTC)

    await service.list_audits(AuditQuery(None, None, None, start, end, 1, 20))

    assert repository.audit_queries[0].start == start
    with pytest.raises(InvalidAdminQuery, match="时区"):
        await service.list_audits(AuditQuery(None, None, None, datetime(2026, 7, 12), None, 1, 20))
    with pytest.raises(InvalidAdminQuery, match="晚于"):
        await service.list_audits(AuditQuery(None, None, None, end, start, 1, 20))


@pytest.mark.asyncio
async def test_audit_query_object_id_length_is_bounded() -> None:
    repository = FakeRepository()
    service = AdminService(repository)

    await service.list_audits(
        AuditQuery(None, None, None, None, None, 1, 20, object_id="vendor_qps")
    )

    assert repository.audit_queries[0].object_id == "vendor_qps"
    with pytest.raises(InvalidAdminQuery, match="object_id 过滤值过长"):
        await service.list_audits(
            AuditQuery(None, None, None, None, None, 1, 20, object_id="x" * 65)
        )


@pytest.mark.asyncio
async def test_audit_actions_pass_through_repository() -> None:
    service = AdminService(FakeRepository())

    assert await service.list_audit_actions() == ("config_update", "user_create")


@pytest.mark.asyncio
async def test_audit_query_exclude_action_length_is_bounded() -> None:
    repository = FakeRepository()
    service = AdminService(repository)

    await service.list_audits(
        AuditQuery(None, None, None, None, None, 1, 20, exclude_action="session_refresh")
    )

    assert repository.audit_queries[0].exclude_action == "session_refresh"
    with pytest.raises(InvalidAdminQuery, match="exclude_action 过滤值过长"):
        await service.list_audits(
            AuditQuery(None, None, None, None, None, 1, 20, exclude_action="x" * 49)
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "value"),
    (
        ("market_send_window", "08:00-21:00"),
        ("unsubscribe_suffix", "回T退订"),
        ("unsubscribe_auto_append", "true"),
        ("market_freq_per_day", "1"),
        ("market_approval_threshold", "50"),
        ("import_expire_hours", "24"),
        ("import_max_mb", "10"),
        ("import_max_rows", "50000"),
        ("test_send_max", "5"),
        ("callback_allow_cidrs", "not-a-network"),
        ("callback_allow_cidrs", "0.0.0.0/0"),
        ("callback_allow_cidrs", "100.64.0.0/10"),
        ("callback_allow_cidrs", "127.0.0.0/8"),
        ("callback_allow_cidrs", "169.254.0.0/16"),
        ("alert_smtp_port", "70000"),
        ("fail_rate_threshold", "101"),
        ("callback_retry_schedule", "60,300"),
        ("alert_mail_to", "not-an-email"),
        ("alert_mail_to", "ops@example.com, bad-address"),
        ("report_poll_seconds", "9"),
        ("vendor_qps", "201"),
    ),
)
async def test_invalid_semantic_config_is_rejected_before_any_write(
    key: str,
    value: str,
) -> None:
    repository = FakeRepository()

    with pytest.raises(InvalidAdminQuery):
        await AdminService(repository).update_configs(
            (ConfigUpdate(key, value, REVISION),),
            principal=ADMIN,
            ip="10.0.0.8",
            authorization=grant((ConfigUpdate(key, value, REVISION),)),
        )

    assert repository.updates == []


@pytest.mark.asyncio
async def test_cross_field_config_is_validated_atomically() -> None:
    repository = FakeRepository()

    with pytest.raises(InvalidAdminQuery, match="reserved_realtime_qps"):
        await AdminService(repository).update_configs(
            (
                ConfigUpdate("vendor_qps", "8", REVISION),
                ConfigUpdate("reserved_realtime_qps", "8", REVISION),
            ),
            principal=ADMIN,
            ip="10.0.0.8",
            authorization=grant(
                (
                    ConfigUpdate("vendor_qps", "8", REVISION),
                    ConfigUpdate("reserved_realtime_qps", "8", REVISION),
                )
            ),
        )

    assert repository.updates == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("alert_wecom_webhook", "https://attacker.example/hook"),
        ("alert_wecom_webhook", "http://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x"),
    ],
)
async def test_alert_egress_config_is_rejected_before_write(key: str, value: str) -> None:
    repository = FakeRepository()

    with pytest.raises(InvalidAdminQuery):
        await AdminService(
            repository,
            allowed_smtp_hosts={"smtp", "mail.internal"},
        ).update_configs(
            (ConfigUpdate(key, value, REVISION),),
            principal=ADMIN,
            ip="10.0.0.8",
            authorization=grant((ConfigUpdate(key, value, REVISION),)),
        )

    assert repository.updates == []


@pytest.mark.asyncio
async def test_active_smtp_egress_config_is_rejected_before_write() -> None:
    repository = FakeRepository()

    with pytest.raises(InvalidAdminQuery, match="alert_smtp_host 不在部署允许列表"):
        await AdminService(
            repository,
            allowed_smtp_hosts={"smtp", "mail.internal"},
        ).update_configs(
            (
                ConfigUpdate("alert_mail_to", "ops@example.com", REVISION),
                ConfigUpdate("alert_smtp_host", "attacker.internal", REVISION),
            ),
            principal=ADMIN,
            ip="10.0.0.8",
            authorization=grant(
                (
                    ConfigUpdate("alert_mail_to", "ops@example.com", REVISION),
                    ConfigUpdate("alert_smtp_host", "attacker.internal", REVISION),
                )
            ),
        )

    assert repository.updates == []


@pytest.mark.asyncio
async def test_inactive_smtp_host_does_not_block_unrelated_config_updates() -> None:
    repository = FakeRepository()

    await AdminService(
        repository,
        allowed_smtp_hosts={"mail.internal"},
    ).update_configs(
        (ConfigUpdate("vendor_qps", "8", REVISION),),
        principal=ADMIN,
        ip="10.0.0.8",
        authorization=grant((ConfigUpdate("vendor_qps", "8", REVISION),)),
    )

    assert repository.updates[0][0] == (ConfigUpdate("vendor_qps", "8", REVISION),)


@pytest.mark.asyncio
async def test_callback_admin_policy_cannot_expand_deployment_maximum() -> None:
    repository = FakeRepository()

    with pytest.raises(InvalidAdminQuery, match="部署允许"):
        await AdminService(
            repository,
            callback_egress_networks=(ip_network("10.20.0.0/16"),),
        ).update_configs(
            (ConfigUpdate("callback_allow_cidrs", "10.0.0.0/8", REVISION),),
            principal=ADMIN,
            ip="10.0.0.8",
            authorization=grant((ConfigUpdate("callback_allow_cidrs", "10.0.0.0/8", REVISION),)),
        )

    assert repository.updates == []


@pytest.mark.asyncio
async def test_empty_callback_deployment_does_not_block_unrelated_config_updates() -> None:
    repository = FakeRepository()

    await AdminService(
        repository,
        callback_egress_networks=(),
    ).update_configs(
        (ConfigUpdate("vendor_qps", "8", REVISION),),
        principal=ADMIN,
        ip="10.0.0.8",
        authorization=grant((ConfigUpdate("vendor_qps", "8", REVISION),)),
    )

    assert repository.updates[0][0] == (ConfigUpdate("vendor_qps", "8", REVISION),)


class CatalogRepository(FakeRepository):
    async def list_configs(self) -> tuple[ConfigRow, ...]:
        base = await FakeRepository.list_configs(self)
        return (
            *base,
            ConfigRow("security_daily_enabled", "true", "bool", "日报开关", None, None),
            ConfigRow("security_daily_resend_api_key", "legacy", "str", None, None, None),
            ConfigRow("__internal_marker", "1", "str", "内部", None, None),
        )

    async def update_configs(
        self,
        updates: tuple[ConfigUpdate, ...],
        *,
        authorization: AdminAuthorization,
        principal: SecurityPrincipal,
        ip: str,
    ) -> tuple[ConfigRow, ...]:
        await super().update_configs(
            updates,
            authorization=authorization,
            principal=principal,
            ip=ip,
        )
        return await self.list_configs()


@pytest.mark.asyncio
async def test_general_config_catalog_hides_security_daily_and_internal_keys() -> None:
    repository = CatalogRepository()
    service = AdminService(repository)
    listed = {item.key for item in await service.list_configs()}
    saved = await service.update_configs(
        (ConfigUpdate("callback_retry_schedule", "2,3,4,5,6", REVISION),),
        principal=ADMIN,
        ip="10.0.0.8",
        authorization=grant((ConfigUpdate("callback_retry_schedule", "2,3,4,5,6", REVISION),)),
    )
    kept = await service.update_configs(
        (ConfigUpdate("alert_wecom_webhook", None, REVISION),),
        principal=ADMIN,
        ip="10.0.0.8",
        authorization=grant((ConfigUpdate("alert_wecom_webhook", None, REVISION),)),
    )
    assert {item.key for item in saved} == listed
    assert {item.key for item in kept} == listed
    assert not any(key.startswith("security_daily_") for key in listed)
    assert "__internal_marker" not in listed
    assert "callback_retry_schedule" in listed
    webhook = next(item for item in kept if item.key == "alert_wecom_webhook")
    assert webhook.value is None and webhook.configured is True
    with pytest.raises(InvalidAdminQuery, match="未知配置"):
        await service.update_configs(
            (ConfigUpdate("security_daily_enabled", "false", REVISION),),
            principal=ADMIN,
            ip="10.0.0.8",
            authorization=grant((ConfigUpdate("security_daily_enabled", "false", REVISION),)),
        )
