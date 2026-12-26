"""通道 worker 的隔离 Mock 配置与通知策略样本。"""

from pathlib import Path
from types import MappingProxyType
from typing import Any

from app.notify.release import disabled_flags
from app.settings import Settings

APPROVED_WEBHOOK = MappingProxyType(
    dict(
        app_id=1,
        channel="webhook",
        alias_id="alerts",
        alias_version=1,
        account="sink",
        host="events.invalid",
        prefix="/v2/duty",
        path="/v2/duty/alarm",
    )
)


def channel_settings(tmp_path: Path) -> Settings:
    path = tmp_path / "broker"
    path.write_bytes(b"synthetic")
    path.chmod(0o600)
    return Settings(
        _env_file=None,
        sms_component="channel",
        redis_broker_role="channel",
        db_runtime_role="channel",
        redis_broker_password_file=path,
    )


def configure_fallback(cfg: Any, app_id: int) -> None:
    flags = disabled_flags()
    flags.update(
        dict.fromkeys(
            ["rest_v2", "approval", "channel", "publisher", "sms_bridge", "paid_fallback"], True
        )
    )
    cfg.notify_flags = flags
    cfg.notify_approved_flags = frozenset(k for k, v in flags.items() if v)
    cfg.notify_fallback_app_id = app_id
    cfg.channel_mock = cfg.vendor_mock = True
    cfg.is_production = False
