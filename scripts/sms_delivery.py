"""短信平台适配器。正式发布机只入库，独立 Mock 预生产机只拉取并验收。"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "deploy/scripts")]

import promote_harbor as promotion  # noqa: E402
from delivery_agent import LIMIT, call, decode, require, validate_run  # noqa: E402
from harbor_release import _service_role  # noqa: E402
from release_contract import DIGEST, control_digest, harbor_project, private_file  # noqa: E402
from release_manager import IMAGE_ENV_MAP, MANAGED_SERVICES  # noqa: E402

Doc = dict[str, Any]


def publish(request: Doc) -> Doc:
    """共用调度器已确认主线祖先，复用正式发布验签与归档核验。"""
    run = request["run"]
    root = Path(request["state"])
    checkout = root / "source"
    require(
        call("git", "rev-parse", "HEAD", cwd=checkout).decode().strip() == run["sha"],
        "checkout changed",
    )
    for name in (
        "scripts/verify_release.sh",
        "scripts/release_builder.sh",
        "scripts/release_metadata.py",
        "deploy/scripts/release_contract.py",
        promotion.WORKFLOW,
    ):
        path = checkout / name
        require(
            not path.is_symlink() and path.read_bytes() == (ROOT / name).read_bytes(),
            "publisher controls need review",
        )
    require(control_digest(checkout) == control_digest(ROOT), "host controls need review")
    os.environ["SMS_DOCKER_ACCESS"] = "authenticated"
    promotion.ROOT = checkout
    audit = Path(tempfile.mkdtemp(prefix=f"run-{run['id']}-", dir=root))
    result = promotion.promote(
        audit / "output",
        Path(request["folder"]) / "harbor-project",
        run["id"],
        verify_only=False,
        expected_attempt=run["attempt"],
    )
    return {"digest": result["digest"]}


def check_mock(path: Path) -> None:
    """启动前限定开发身份、唯一 Mock 端点和专用预生产 Compose 项目。"""
    required = {
        "ENVIRONMENT": "development",
        "AUTH_MOCK": "1",
        "VENDOR_MOCK": "1",
        "CHANNEL_MOCK": "1",
        "VENDOR_BASE_URL": "http://mock-vendor:9028",
        "DEBUG": "1",
        "COMPOSE_PROFILES": "dev",
    }
    lines = private_file(path).decode().splitlines()
    for name, value in required.items():
        matches = [s for s in lines if re.match(rf"^\s*(?:export\s+)?{name}\s*=", s)]
        require(matches == [f"{name}={value}"], "staging must be Mock only")
    for line in lines:
        require(
            not re.match(
                r"^\s*(?:export\s+)?(?:COMPOSE_PROJECT_NAME|COMPOSE_FILE|DOCKER_HOST|"
                r"SMS_(?:SECRETS_MODE|RELEASE_ROOT|PLATFORM_ROOT|PRODUCTION_SMOKE))\s*=",
                line,
            ),
            "unsafe staging override",
        )


def stage(request: Doc) -> Doc:
    """只运行独立的 Mock 栈，不调用测试重建、生产升级或业务发送入口。"""
    require(
        Path("/opt/sms-platform") != ROOT and not Path("/etc/sms-platform/platform.env").exists(),
        "production host refused",
    )
    run = request["run"]
    artifact = request["artifact"]
    require(
        set(artifact) == {"digest"} and DIGEST.fullmatch(artifact["digest"]), "invalid OCI digest"
    )
    check_mock(ROOT / ".env")
    folder = Path(request["folder"])
    require(
        harbor_project(folder / "harbor-project") == harbor_project(ROOT / "harbor-project"),
        "staging project mismatch",
    )
    work = Path(request["state"])
    for key in list(os.environ):
        if key.startswith(("SMS_", "COMPOSE_", "DOCKER_")) and key != "DOCKER_CONFIG":
            del os.environ[key]
    os.environ.update(
        SMS_DOCKER_ACCESS="authenticated",
        SMS_SECRETS_MODE="development",
        SMS_RUNTIME_ROOT=str(work / "runtime" / "secrets"),
        SMS_TRUSTED_PROXY_CONF=str(work / "trusted-proxies.conf"),
        COMPOSE_PROJECT_NAME="sms-staging",
        COMPOSE_PROFILES="dev",
    )

    def compose(*args: str) -> bytes:
        return call(str(ROOT / "deploy/sms-compose"), *args, cwd=ROOT, timeout=5400)

    doc = decode(compose("release", "verify", "--digest", artifact["digest"]))
    require(
        doc["state"] == "images_verified"
        and doc["digest"] == artifact["digest"]
        and doc["git_sha"] == run["sha"]
        and doc["workflow_run_id"] == run["id"]
        and doc["workflow_run_attempt"] == run["attempt"],
        "wrong staging candidate",
    )
    for role, name in IMAGE_ENV_MAP.items():
        os.environ[name] = doc["images"][role]
    compose("up", "-d", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "240")
    compose("probe-web-readyz")
    compose("probe-workers")
    for service in (*MANAGED_SERVICES, "mock-vendor"):
        container = compose("ps", "--quiet", service).decode().strip()
        require(re.fullmatch("[0-9a-f]{12,64}", container), "missing staging service")
        status = (
            call(
                "docker",
                "inspect",
                "--type",
                "container",
                "--format",
                '{{index .Config.Labels "com.docker.compose.project"}} '
                "{{.Image}} {{.State.Running}}",
                container,
            )
            .decode()
            .strip()
        )
        require(
            status == f"sms-staging {doc['image_ids'][_service_role(service)]} true",
            "unexpected staging container",
        )
    return {"state": "healthy"}


def main() -> int:
    try:
        request = decode(sys.stdin.buffer.read(LIMIT + 1))
        validate_run(
            request["run"],
            {"repository": promotion.REPO, "workflow": Path(promotion.WORKFLOW).name},
        )
        action = {"publish": publish, "stage": stage}[sys.argv[1]]
        print(json.dumps(action(request)))
        return 0
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
