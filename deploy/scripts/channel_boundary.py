"""对展开后的 Compose 逐个匹配来源、挂载路径和职责。只输出错误类型。"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

API = {
    "host_intent_verify_pubkeys",
    "api_host_ingress_private_key",
    "channel_endpoint_public_key",
    "notify_credential_pepper",
    "notify_plan_binding_key",
    "notify_cursor_key",
}
WORKER = {
    "db_channel_password",
    "channel_endpoint_private_key",
    "channel_wecom_credentials",
    "channel_smtp_credentials",
}
BROKER = "redis_broker_channel_client_password"
CTRL = "redis_control_channel_ctrl_password"
LOADER = "redis_control_channel_loader_password"
PROVISION = "postgres_db_channel_password"
MANAGED = {
    **{name: name for name in API | WORKER},
    BROKER: "redis_broker_password",
    CTRL: "redis_control_password",
    LOADER: "redis_control_password",
    PROVISION: "db_channel_password",
}
APPROVED = {
    "worker-channel": WORKER | {BROKER, CTRL},
    "channel-loader": {LOADER},
    "api": API,
    "api-next": API,
    "db-role-provision": {PROVISION},
}


def _hardening(name: str, service: Mapping[str, Any]) -> None:
    """拒绝运行时绕开最小挂载、隔离与内存上限。"""
    security = service.get("security_opt", [])
    if (
        service.get("read_only") is not True
        or service.get("cap_drop") != ["ALL"]
        or security not in (["no-new-privileges:true"], ["no-new-privileges=true"])
        or str(service.get("pids_limit")) != "256"
        or str(service.get("mem_limit")) not in ("768m", "805306368")
        or any(
            service.get(key)
            for key in (
                "privileged",
                "cap_add",
                "devices",
                "pid",
                "ipc",
                "volumes_from",
                "network_mode",
                "configs",
            )
        )
        or str(service.get("user")) != "10001:10001"
    ):
        raise ValueError("channel resource boundary")
    for volume in service.get("volumes", []):
        if (
            not isinstance(volume, dict)
            or volume.get("type") != "bind"
            or volume.get("read_only") is not True
            or volume.get("target") != "/etc/sms-platform/redis-tls/ca.pem"
            or volume.get("source") != volume.get("target")
        ):
            raise ValueError("channel mount boundary")
    env = service["environment"]
    if name == "worker-channel":
        if (env.get("SMS_COMPONENT"), env.get("DB_RUNTIME_ROLE"), env.get("REDIS_BROKER_ROLE")) != (
            "channel",
            "channel",
            "channel",
        ):
            raise ValueError("channel component binding")
    elif (
        env.get("SMS_COMPONENT") != "channel-loader"
        or "DB_RUNTIME_ROLE" in env
        or "REDIS_BROKER_ROLE" in env
    ):
        raise ValueError("loader component binding")


def validate(config: Mapping[str, Any], root: Path | None = None) -> None:
    """同时检查源名、实际文件和目标名，禁止改名挂入高权限凭据。"""
    services = config["services"]
    if not {"api", "worker-channel", "db-role-provision"} <= services.keys():
        raise ValueError("missing boundary services")
    for name, service in services.items():
        approved = APPROVED.get(name, set())
        exclusive = name in {"worker-channel", "channel-loader"}
        if exclusive:
            _hardening(name, service)
        for key in service.get("environment", {}):
            if key.lower() in (
                set(MANAGED)
                | {"db_channel_password", "channel_wecom_credentials", "channel_smtp_credentials"}
            ) or (key.lower().removesuffix("_file") in MANAGED):
                raise ValueError("inline channel credential")
        sources = set()
        targets = set()
        for spec in service.get("secrets", []):
            key = spec if isinstance(spec, str) else spec["source"]
            target = key if isinstance(spec, str) else spec.get("target", key)
            if key not in config["secrets"]:
                raise ValueError("undefined secret")
            file = config["secrets"][key].get("file", "")
            if target in targets or key in sources or target != Path(target).name:
                raise ValueError("ambiguous mount")
            targets.add(target)
            sources.add(key)
            if key in MANAGED:
                relative = {
                    PROVISION: "postgres/db_channel_password",
                    BROKER: "backend/redis_broker_channel_password",
                }.get(key, "backend/" + key)
                if (
                    key not in approved
                    or target != MANAGED[key]
                    or not file.endswith("/" + relative)
                    or (root is not None and Path(file) != root / relative)
                ):
                    raise ValueError("channel credential mismatch")
            elif (
                exclusive
                or Path(file).name in (set(MANAGED) | {"redis_broker_channel_password"})
                or target in MANAGED
                or (
                    name in {"api", "api-next"}
                    and any(
                        word in repr((key, target, file))
                        for word in (
                            "broker",
                            "vendor_secret",
                            "channel_endpoint_private",
                            "db_owner",
                            "channel_ctrl",
                            "channel_loader",
                            "reload_key",
                        )
                    )
                )
            ):
                raise ValueError("unexpected credential")
        if not approved <= sources:
            raise ValueError("missing channel credentials")


if __name__ == "__main__":
    try:
        validate(json.load(sys.stdin), Path(os.environ["SMS_RUNTIME_SECRETS_DIR"]))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise SystemExit("invalid channel credentials or topology") from None
