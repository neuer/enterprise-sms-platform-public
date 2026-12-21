"""独占 G2 使用新的本地 Compose 项目，销毁前复核资源标签。"""

from __future__ import annotations

import ipaddress
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path


def check_environment(env: Mapping[str, str]) -> tuple[str, str]:
    """核实本轮命名、Mock 标志、回环端口、数据目录和网络。"""
    project = env.get("COMPOSE_PROJECT_NAME", "")
    run = env.get("G2_DISPOSABLE_RUN", "")
    if not re.fullmatch(r"[a-z][a-z0-9-]{7,45}", project) or project == "sms-platform":
        raise ValueError("distinct Compose project required")
    if not re.fullmatch("[a-zA-Z0-9_-]{12,80}", run):
        raise ValueError("invalid disposable run")
    if (
        env.get("ENVIRONMENT") != "development"
        or any(env.get(k) != "1" for k in ("AUTH_MOCK", "DEBUG", "VENDOR_MOCK", "CHANNEL_MOCK"))
        or env.get("SMS_DEV_ISOLATE") != "true"
        or env.get("WEB_BIND_IP") != "127.0.0.1"
    ):
        raise ValueError("isolated mock required")
    for kind in ("api", "web", "postgres", "redis"):
        if env.get(f"SMS_{kind.upper()}_IMAGE") != f"{project}-{kind}:local":
            raise ValueError("dedicated image required")
    root = Path(env["SMS_RUNTIME_ROOT"])
    if not root.is_absolute() or run not in root.resolve().parts:
        raise ValueError("runtime directory ownership")
    net = ipaddress.IPv4Network(env["SMS_INGRESS_SUBNET"])
    hosts = {ipaddress.IPv4Address(env[f"SMS_{svc}_INGRESS_IPV4"]) for svc in ("API", "WEB")}
    ports = {int(env[p]) for p in ("API_PORT", "WEB_PORT", "MOCK_VENDOR_PORT")}
    if len(hosts) != 2 or not net.is_private or not all(ip in net for ip in hosts):
        raise ValueError("invalid isolated network")
    if len(ports) != 3 or not all(1024 <= p <= 65535 for p in ports):
        raise ValueError("invalid isolated ports")
    return project, run


def verify(phase: str, env: Mapping[str, str]) -> None:
    """生产者和回收者均按 Compose 标签筛选，不访问 Secret 正文。"""
    project, run = check_environment(env)
    if phase not in ("before", "after"):
        raise ValueError("unknown phase")
    for kind in ("container", "network", "volume"):
        select = [
            "docker",
            kind,
            "ls",
            "-q",
            "--filter",
            f"label=com.docker.compose.project={project}",
        ]
        if kind == "container":
            select.append("--all")
        found = subprocess.check_output(select, text=True).split()
        if not found:
            continue
        if phase == "before":
            raise ValueError(f"existing {kind}")
        labels = ".Config.Labels" if kind == "container" else ".Labels"
        fmt = "{{index " + labels + ' "org.sms.g2.run"}}'
        seen = subprocess.check_output(
            ["docker", kind, "inspect", "--format", fmt, *found],
            text=True,
        ).splitlines()
        if seen != [run] * len(found):
            raise ValueError(f"unowned {kind}")


if __name__ == "__main__":
    verify(sys.argv[1], os.environ)
