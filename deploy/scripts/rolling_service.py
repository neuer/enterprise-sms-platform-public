"""从当前受控 Compose 渲染中克隆一个无宿主端口的候选。禁止输出完整配置。"""

from __future__ import annotations

import copy
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from typing import Any

from release_contract import DIGEST, ReleaseError


def clone(
    config: dict[str, Any],
    image: str,
    operation: str,
    project: str,
) -> dict[str, Any]:
    """沿用 API 凭据、TLS 和资源约束，独立 DNS，不借用主端的 IP。"""
    if not DIGEST.fullmatch(operation) or config["name"] != project:
        raise ReleaseError("unbound candidate")
    api = copy.deepcopy(config["services"]["api"])
    opts = api["environment"]
    if opts.get("SMS_COMPONENT") != "api" or opts.get("DB_RUNTIME_ROLE") != "accept":
        raise ReleaseError("unexpected API runtime")
    if (
        not api.get("read_only")
        or api.get("privileged")
        or api.get("network_mode")
        or set(api["networks"]) != {"default", "ingress"}
        or any(key.upper() in {"NOTIFY_FLAGS", "NOTIFY_APPROVED_FLAGS"} for key in opts)
    ):
        raise ReleaseError("rolling only accepts the dark API runtime")
    for secret in api["secrets"]:
        target = secret.get("target", secret["source"])
        if any(
            word in target
            for word in (
                "broker",
                "vendor_secret",
                "db_owner",
                "channel_endpoint_private",
                "channel_loader",
                "reload_key",
                "channel_ctrl",
            )
        ):
            raise ReleaseError("forbidden candidate secret")
    for field in ("build", "ports", "depends_on", "container_name", "profiles"):
        api.pop(field, None)
    api["image"] = opts["IMAGE_DIGEST"] = image
    api["networks"] = {"default": {}, "ingress": {}}
    api.setdefault("labels", {})["org.sms.roll.operation"] = operation
    api["restart"] = "no"
    result = {k: config[k] for k in ("name", "volumes", "networks", "secrets")}
    result["services"] = {"api-next": api}
    return result


def start(compose: Sequence[str], image: str, operation: str, project: str) -> None:
    """仅内存管道传递展开结果。镜像必须已在本地，不能隐式拉取或构建。"""
    queried = subprocess.run(
        [*compose, "config", "--format", "json"], capture_output=True, timeout=30, check=False
    )
    if queried.returncode:
        raise ReleaseError("rendering failed")
    payload = clone(json.loads(queried.stdout), image, operation, project)
    child = subprocess.run(
        [
            "docker",
            "compose",
            "-p",
            project,
            "-f",
            "-",
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            "api-next",
        ],
        input=json.dumps(payload).replace("$", "$$").encode(),
        capture_output=True,
        timeout=180,
        check=False,
    )
    if child.returncode:
        raise ReleaseError("candidate start failed")


def main(argv: list[str]) -> int:
    """生产调用由 sms-compose 验证持有生命周期锁和受保护的 Compose 路径。"""
    image, operation, *compose = argv
    if not re.fullmatch(r"[a-z0-9._:/-]+@sha256:[a-f0-9]{64}", image):
        raise ReleaseError("digest-pinned API required")
    if compose[:2] != ["docker", "compose"]:
        raise ReleaseError("controlled Compose required")
    start(compose, image, operation, "sms-platform")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
