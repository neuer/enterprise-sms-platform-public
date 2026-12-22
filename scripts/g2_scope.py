"""独占 G2 使用新的本地 Compose 项目，销毁前复核资源标签。"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_PRIVATE_NETWORKS = tuple(
    ipaddress.IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


def usable_host(network: ipaddress.IPv4Network, address: ipaddress.IPv4Address) -> bool:
    """仅接受本轮 RFC 1918 子网内可分配的单播主机地址。"""
    return (
        any(network.subnet_of(block) for block in _PRIVATE_NETWORKS)
        and address in network
        and address not in {network.network_address, network.broadcast_address}
    )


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
    if len(hosts) != 2 or not all(usable_host(net, ip) for ip in hosts):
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


def validate_topology(conf: dict[str, Any], project: str, run: str, env: Mapping[str, str]) -> None:
    """只在内存核对 Compose 展开结果。不能将渲染后的配置输出到测试日志。"""
    root = Path(env["SMS_RUNTIME_ROOT"]).resolve()
    public = Path(__file__).resolve().parents[1] / "deploy"
    allowed_bind = {
        public / x for x in ("auth-policy", "initdb/01-create-app-role.sh", "provision-db-roles.sh")
    }
    if conf.get("name") != project or set(conf["networks"]) != {"ingress", "default"}:
        raise ValueError("unexpected Compose topology")
    for section in ("volumes", "networks", "services"):
        for name, item in conf[section].items():
            if item.get("external") or item.get("labels", {}).get("org.sms.g2.run") != run:
                raise ValueError("external or unowned Compose resource")
            if section != "services" and item.get("name") != project + "_" + name:
                raise ValueError("unscoped volume or network")
            if section == "networks" and item.get("internal") is not True:
                raise ValueError("external network route")
    images = {f"{project}-{k}:local" for k in ("api", "web", "postgres", "redis")}
    ports = []
    for service in conf["services"].values():
        if service["image"] not in images or service.get("network_mode"):
            raise ValueError("unexpected service image or host network")
        for port in service.get("ports", []):
            if port.get("host_ip") != "127.0.0.1":
                raise ValueError("nonlocal listener")
            ports.append(str(port["published"]))
        for mount in service.get("volumes", []):
            source = mount["source"]
            if mount["type"] == "volume" and source in conf["volumes"]:
                continue
            location = Path(source).resolve()
            if mount["type"] != "bind" or not (
                (location in allowed_bind and mount.get("read_only") is True)
                or (run in location.parts and location.is_relative_to(root.parent))
            ):
                raise ValueError("unowned mount")
    if sorted(ports) != sorted(env[k] for k in ("API_PORT", "WEB_PORT", "MOCK_VENDOR_PORT")):
        raise ValueError("unexpected port mapping")
    for secret in conf["secrets"].values():
        if secret.get("external") or not Path(secret["file"]).resolve().is_relative_to(root):
            raise ValueError("unowned secret path")
    required = {
        "ENVIRONMENT": "development",
        "VENDOR_MOCK": "1",
        "CHANNEL_MOCK": "1",
        "AUTH_MOCK": "1",
        "DEBUG": "1",
        "VENDOR_BASE_URL": "http://mock-vendor:9028",
    }
    environment = conf["services"]["api"]["environment"]
    if (
        any(environment.get(k) != v for k, v in required.items())
        or environment.get("CHANNEL_MOCK", "1") != "1"
    ):
        raise ValueError("unexpected runtime mode")


def preflight(env: Mapping[str, str]) -> None:
    """禁止无标签同名旧资源和旧镜像，执行前检查真实渲染结果。"""
    project, run = check_environment(env)
    root = Path(__file__).resolve().parents[1]
    for kind in ("network", "volume", "container"):
        extra = ["--all"] if kind == "container" else []
        pattern = "{{.Names}}" if kind == "container" else "{{.Name}}"
        names = subprocess.check_output(
            ["docker", kind, "ls", *extra, "--format", pattern], text=True
        )
        if any(n.startswith((project + "_", project + "-")) for n in names.splitlines()):
            raise ValueError("preexisting named resource")
    for role in ("api", "web", "postgres", "redis"):
        tag = env["SMS_" + role.upper() + "_IMAGE"]
        if subprocess.check_output(["docker", "image", "ls", "-q", tag], text=True).strip():
            owner = subprocess.check_output(
                [
                    "docker",
                    "image",
                    "inspect",
                    "--format",
                    '{{index .Config.Labels "org.sms.g2.run"}}',
                    tag,
                ],
                text=True,
            ).strip()
            if owner != run:
                raise ValueError("unowned image")
    result = subprocess.check_output(
        [
            "docker",
            "compose",
            "--env-file",
            str(root / ".env"),
            "-f",
            str(root / "deploy/docker-compose.yml"),
            "-f",
            str(root / "deploy/docker-compose.development-api.yml"),
            "config",
            "--format",
            "json",
        ],
        env={
            **env,
            "COMPOSE_PROFILES": "dev",
            "SMS_RUNTIME_SECRETS_DIR": str(Path(env["SMS_RUNTIME_ROOT"]) / "current"),
        },
    )
    validate_topology(json.loads(result), project, run, env)


if __name__ == "__main__":
    if sys.argv[1] == "before":
        preflight(os.environ)
    verify(sys.argv[1], os.environ)
