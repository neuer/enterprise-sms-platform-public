"""安全日报文件控制面可读性边界与配置发布状态零写放大测试。"""

from __future__ import annotations

import errno
import os
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest

from app.services.security_daily import (
    FileSecurityDailyControl,
    SecurityDailyConfiguration,
    SecurityDailyConfigurationUpdate,
    SecurityDailyControl,
    SecurityDailyControlError,
    SecurityDailyDeliveryRequest,
    SecurityDailyQuery,
    SecurityDailyRepository,
    SecurityDailyService,
)
from tests.test_security_daily import (
    SHANGHAI,
    FakeControl,
    FakeRepository,
    RepairableVersionSplitControl,
    _admin,
    _config_grant,
    record,
)


@pytest.mark.asyncio
async def test_file_control_missing_or_non_dir_control_root_raises_control_error(
    tmp_path: Path,
) -> None:
    missing_dir = tmp_path / "unmounted-control"
    config_dir = tmp_path / "config"
    control = FileSecurityDailyControl(missing_dir, config_dir)
    request_id = uuid4()

    with pytest.raises(SecurityDailyControlError, match="未连接"):
        await control.inspect_delivery(request_id)
    with pytest.raises(SecurityDailyControlError, match="未连接"):
        await control.result(request_id)

    file_as_dir = tmp_path / "not-a-dir"
    file_as_dir.write_text("file", encoding="utf-8")
    bad_control = FileSecurityDailyControl(file_as_dir, config_dir)
    with pytest.raises(SecurityDailyControlError, match="未连接"):
        await bad_control.inspect_delivery(request_id)
    with pytest.raises(SecurityDailyControlError, match="未连接"):
        await bad_control.result(request_id)


@pytest.mark.asyncio
async def test_file_control_fresh_directory_without_subdirs_returns_clean_empty_state(
    tmp_path: Path,
) -> None:
    control_dir = tmp_path / "control"
    control_dir.mkdir(mode=0o700)
    control = FileSecurityDailyControl(control_dir, tmp_path / "config")
    request_id = uuid4()

    assert await control.inspect_delivery(request_id) == "missing"
    assert await control.result(request_id) is None
    assert await control.published_config_version() is None


@pytest.mark.asyncio
async def test_file_control_permission_denied_raises_and_service_marks_unknown(
    tmp_path: Path,
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses POSIX mode 0o000 permission checks")

    control_dir = tmp_path / "control"
    request_dir = control_dir / "requests"
    result_dir = control_dir / "results"
    config_dir = tmp_path / "config"
    request_dir.mkdir(parents=True, mode=0o700)
    result_dir.mkdir(parents=True, mode=0o700)
    config_dir.mkdir(parents=True, mode=0o700)
    control = FileSecurityDailyControl(control_dir, config_dir)
    await control.sync_configuration(
        SecurityDailyConfiguration(True, "re_test_value", ("security-owner@example.com",), 1)
    )
    request_id = uuid4()

    request_dir.chmod(0o000)
    try:
        with pytest.raises(SecurityDailyControlError):
            await control.inspect_delivery(request_id)

        repository = FakeRepository(record())
        service = SecurityDailyService(cast(SecurityDailyRepository, repository), control)
        with pytest.raises(SecurityDailyControlError):
            await service.request_delivery(1, "send", principal=_admin(), ip="127.0.0.1")
        assert repository.failed == []
        assert len(repository.unknowns) == 1
        assert repository.unknowns[0][1] == "投递结果未知"
    finally:
        request_dir.chmod(0o700)

    result_dir.chmod(0o000)
    try:
        with pytest.raises(SecurityDailyControlError):
            await control.result(request_id)
    finally:
        result_dir.chmod(0o700)

    config_dir.chmod(0o000)
    try:
        with pytest.raises(SecurityDailyControlError):
            await control.published_config_version()
    finally:
        config_dir.chmod(0o700)


@pytest.mark.asyncio
async def test_file_control_eio_raises_control_error_and_service_marks_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    control_dir = tmp_path / "control"
    (control_dir / "requests").mkdir(parents=True, mode=0o700)
    (control_dir / "results").mkdir(parents=True, mode=0o700)
    config_dir = tmp_path / "config"
    control = FileSecurityDailyControl(control_dir, config_dir)
    await control.sync_configuration(
        SecurityDailyConfiguration(True, "re_test_value", ("security-owner@example.com",), 1)
    )
    request_id = uuid4()
    real_scandir = os.scandir

    def eio_on_requests(path: os.PathLike[str] | str) -> object:
        if Path(path) == control.request_dir:
            raise OSError(errno.EIO, "Input/output error")
        return real_scandir(str(path))

    monkeypatch.setattr(os, "scandir", eio_on_requests)
    with pytest.raises(SecurityDailyControlError):
        await control.inspect_delivery(request_id)

    repository = FakeRepository(record())
    service = SecurityDailyService(cast(SecurityDailyRepository, repository), control)
    with pytest.raises(SecurityDailyControlError):
        await service.request_delivery(1, "send", principal=_admin(), ip="127.0.0.1")
    assert repository.failed == []
    assert len(repository.unknowns) == 1
    assert repository.unknowns[0][1] == "投递结果未知"

    monkeypatch.setattr(os, "scandir", real_scandir)
    monkeypatch.setattr(
        Path,
        "read_text",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError(errno.EIO, "Input/output error")),
    )
    with pytest.raises(SecurityDailyControlError):
        await control.published_config_version()
    (control_dir / "results" / f"{request_id}.json").write_bytes(b"{}")
    with pytest.raises(SecurityDailyControlError):
        await control.result(request_id)


@pytest.mark.asyncio
async def test_service_marks_unknown_when_control_dir_is_unmounted(tmp_path: Path) -> None:
    control = FileSecurityDailyControl(tmp_path / "missing-control", tmp_path / "config")
    await control.sync_configuration(
        SecurityDailyConfiguration(True, "re_test_value", ("security-owner@example.com",), 1)
    )
    repository = FakeRepository(record())
    service = SecurityDailyService(cast(SecurityDailyRepository, repository), control)

    with pytest.raises(SecurityDailyControlError):
        await service.request_delivery(1, "send", principal=_admin(), ip="127.0.0.1")

    assert repository.failed == []
    assert len(repository.unknowns) == 1
    assert repository.unknowns[0][1] == "投递结果未知"

    pending = SecurityDailyDeliveryRequest(
        request_id=uuid4(),
        report_date=date(2026, 7, 15),
        action="send",
        state="pending",
        requested_at=datetime(2026, 7, 16, 8, tzinfo=SHANGHAI),
        idempotent=True,
        delivery_id="1",
        recipient_set_digest="a" * 64,
    )
    repository_recover = FakeRepository(replace(record(), delivery_status="pending"))
    repository_recover.existing_request = pending
    repository_recover.delivery_by_id[pending.request_id] = pending
    recover_service = SecurityDailyService(
        cast(SecurityDailyRepository, repository_recover),
        control,
        clock=lambda: datetime(2026, 7, 16, 8, 10, tzinfo=SHANGHAI),
    )
    assert await recover_service.recover_pending_delivery(pending.request_id) is None
    assert repository_recover.failed == []
    assert repository_recover.unknowns == [(pending.request_id, "投递结果未知")]


@pytest.mark.asyncio
async def test_readonly_endpoints_do_not_rewrite_publish_state_when_already_committed() -> None:
    repository = FakeRepository(record())
    control = FakeControl()
    service = SecurityDailyService(
        cast(SecurityDailyRepository, repository),
        cast(SecurityDailyControl, control),
    )

    await service.overview()
    await service.overview()
    await service.list_reports(SecurityDailyQuery(None, None, None, None, None, 1, 20))
    await service.get_report(1)

    assert repository.publish_states == []


@pytest.mark.asyncio
async def test_reconcile_repairs_once_then_subsequent_overview_is_noop() -> None:
    repository = FakeRepository(record())
    control = RepairableVersionSplitControl()
    service = SecurityDailyService(
        cast(SecurityDailyRepository, repository),
        cast(SecurityDailyControl, control),
    )
    update = SecurityDailyConfigurationUpdate(
        True, ("security-owner@example.com",), "re_test_value"
    )

    with pytest.raises(SecurityDailyControlError):
        await service.configure(
            update,
            principal=_admin(),
            ip="127.0.0.1",
            authorization=_config_grant(update),
            expected_config_version=1,
        )
    assert repository.publish_states == ["file_pending"]

    control.fail_sync = False
    await service.overview()
    assert repository.publish_states == ["file_pending", "file_committed"]

    await service.overview()
    await service.overview()
    assert repository.publish_states == ["file_pending", "file_committed"]
