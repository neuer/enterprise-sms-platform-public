"""兼容发布必须保留健康路由，覆盖候选故障和逐步断电重入。"""

from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy/scripts"))
from api_upstream import bootstrap, read_slot  # noqa: E402
from compatible_rolling import Instance, Pair, Rolling  # noqa: E402
from release_contract import (  # noqa: E402
    NOTIFY,
    PRE_NOTIFY,
    ReleaseError,
    require_rolling_pair,
)
from rolling_service import clone  # noqa: E402


def digest(value: str) -> str:
    return "sha256:" + value * 64


PAIR = Pair(
    digest("4"), Instance("a" * 64, digest("1")), digest("2"), Instance("b" * 64, digest("3"))
)
NEXT = Instance("c" * 64, PAIR.target, PAIR.operation)
NEW = Instance("d" * 64, PAIR.target)


class PowerLoss(BaseException):
    pass


class Runtime:
    def __init__(self, path: Path) -> None:
        self.path = path / "upstream"
        bootstrap(self.path)
        self.calls: list[str] = []
        self.slots = {"api": PAIR.previous, "web": PAIR.web}
        self.fail = ""
        self.broken: set[str] = set()
        self.interrupt = ""
        self.journal: dict[str, str] = {}
        self.active = "api"

    def step(self, event: str) -> None:
        self.calls.append(event)
        if self.fail == event:
            self.fail = ""
            raise ReleaseError(event)
        if self.interrupt == event:
            self.interrupt = ""
            raise PowerLoss

    def current(self, slot: str) -> Instance | None:
        return self.slots.get(slot)

    def start(self) -> None:
        self.slots["api-next"] = NEXT
        self.step("start")

    def primary(self, image: str) -> None:
        assert self.active == "api-next" and self.calls[-2] == "200 api-next"
        self.slots["api"] = NEW if image == PAIR.target else Instance("e" * 64, PAIR.previous.image)
        self.step("replace" if image == PAIR.target else "restore image")

    def ready(self, slot: str, *, warmup: bool = False) -> None:
        if slot in self.broken:
            raise ReleaseError("503")
        self.step("ready " + slot)

    def validate(self, slot: str) -> None:
        assert read_slot(self.path) == slot
        self.step("nginx -t " + slot)

    def reload(self) -> str:
        self.active = read_slot(self.path)
        self.step("reload " + self.active)
        return "23 24"

    def routed(self, slot: str) -> None:
        assert self.active == slot
        self.step("200 " + slot)

    def drain(self, workers: str) -> None:
        assert workers == "23 24"
        self.step("drain " + self.active)

    def remove(self, cid: str) -> None:
        assert self.active == "api" and cid == self.slots["api-next"].cid
        del self.slots["api-next"]
        self.step("remove api-next")

    def save(self, state: dict[str, str]) -> None:
        self.journal = state
        self.step("journal " + state["stage"])

    def controller(self) -> Rolling:
        return Rolling(self.path, self, PAIR, dict(self.journal), self.save)


def assert_order(calls: list[str], expected: list[str]) -> None:
    remaining = iter(calls)
    assert all(item in remaining for item in expected), calls


def test_rolling_only_removes_drained_candidate(tmp_path: Path) -> None:
    host = Runtime(tmp_path)
    host.controller().run()
    assert host.slots == {"api": NEW, "web": PAIR.web}
    assert host.journal["stage"] == "complete"
    assert_order(
        host.calls,
        [
            "start",
            "ready api-next",
            "nginx -t api-next",
            "reload api-next",
            "200 api-next",
            "drain api-next",
            "replace",
            "ready api",
            "nginx -t api",
            "reload api",
            "200 api",
            "drain api",
            "remove api-next",
        ],
    )
    host.controller().run()
    assert host.calls.count("start") == host.calls.count("replace") == 1


@pytest.mark.parametrize(
    "failure",
    [
        "ready api-next",
        "nginx -t api-next",
        "reload api-next",
        "200 api-next",
        "drain api-next",
        "replace",
        "nginx -t api",
        "reload api",
        "drain api",
    ],
)
def test_candidate_fault_recovers_old_without_release_stop(tmp_path: Path, failure: str) -> None:
    host = Runtime(tmp_path)
    host.fail = failure
    with pytest.raises(ReleaseError, match="previous release restored"):
        host.controller().run()
    assert host.active == read_slot(host.path) == "api"
    assert host.slots["api"].image == PAIR.previous.image
    assert "api-next" not in host.slots
    assert_order(
        host.calls,
        [
            failure,
            "ready api",
            "nginx -t api",
            "reload api",
            "200 api",
            "drain api",
            "remove api-next",
        ],
    )
    if failure == "ready api-next":
        assert "reload api-next" not in host.calls


@pytest.mark.parametrize(
    "interrupt",
    [
        "journal checked",
        "journal starting",
        "start",
        "journal warming",
        "journal publishing",
        "journal reloading",
        "reload api-next",
        "journal checking",
        "journal draining",
        "journal drained",
        "journal replacing",
        "replace",
        "journal primary_ready",
        "reload api",
        "journal removing",
        "remove api-next",
        "journal complete",
    ],
)
def test_reentry_reprobes_the_live_route(tmp_path: Path, interrupt: str) -> None:
    host = Runtime(tmp_path)
    host.interrupt = interrupt
    with pytest.raises(PowerLoss):
        host.controller().run()
    host.controller().run()
    assert host.active == "api" and host.slots["api"] == NEW
    assert host.calls.count("start") == host.calls.count("replace") == 1


def test_unhealthy_old_never_loses_the_sole_live_route(tmp_path: Path) -> None:
    host = Runtime(tmp_path)
    host.interrupt = "reload api-next"
    with pytest.raises(PowerLoss):
        host.controller().run()
    host.broken.add("api")
    with pytest.raises(ReleaseError, match="503"):
        host.controller().restore()
    assert host.active == "api-next" and host.slots["api-next"] == NEXT
    assert "remove api-next" not in host.calls


def test_missing_ownership_or_drain_evidence_blocks_cleanup(tmp_path: Path) -> None:
    host = Runtime(tmp_path)
    host.slots["api-next"] = Instance("a" * 64, PAIR.target, digest("f"))
    with pytest.raises(ReleaseError, match="unowned"):
        host.controller().run()
    with pytest.raises(ReleaseError, match="evidence"):
        host.controller().retire(PAIR.previous)
    host.journal = {"operation": digest("7")}
    with pytest.raises(ReleaseError, match="journal"):
        host.controller()
    assert not host.calls


def test_pair_rejects_data_web_drift_and_downgrade() -> None:
    previous = {
        "schema_revision": PRE_NOTIFY,
        "images": dict(api="v1", web="W", redis="R", postgres="P"),
    }
    candidate = copy.deepcopy(previous)
    candidate["migration_revisions"] = [PRE_NOTIFY]
    candidate["images"]["api"] = "dual"
    approval = {"rollback_compatible": True}
    require_rolling_pair(previous, candidate, approval)
    for role in ("web", "redis", "postgres"):
        changed = copy.deepcopy(candidate)
        changed["images"][role] = "unapproved"
        with pytest.raises(ReleaseError):
            require_rolling_pair(previous, changed, approval)
    with pytest.raises(ReleaseError):
        require_rolling_pair({**previous, "schema_revision": NOTIFY}, candidate, approval)
    with pytest.raises(ReleaseError):
        require_rolling_pair(previous, candidate, {"rollback_compatible": False})


def test_compose_clone_has_no_public_port_or_other_roles() -> None:
    api = {
        "environment": {"SMS_COMPONENT": "api", "DB_RUNTIME_ROLE": "accept"},
        "networks": {"default": {}, "ingress": {"ipv4_address": "127.0.0.1"}},
        "secrets": [{"source": "db_accept_password"}],
        "read_only": True,
        "ports": ["8000"],
        "build": {},
        "depends_on": {"migrate": {}},
    }
    project = {
        "services": {"api": api},
        "name": "fixture",
        "volumes": {},
        "networks": {},
        "secrets": {},
    }
    result = clone(project, "test", PAIR.operation, "fixture")
    assert list(result["services"]) == ["api-next"]
    other = result["services"]["api-next"]
    assert "ports" not in other and "build" not in other and "depends_on" not in other
    assert other["networks"]["ingress"] == {} and "ports" in api
    for key, value in (
        ("privileged", True),
        ("read_only", False),
        ("secrets", [{"source": "db_owner_password"}]),
    ):
        with pytest.raises(ReleaseError):
            clone(
                {**project, "services": {"api": {**api, key: value}}},
                "test",
                PAIR.operation,
                "fixture",
            )


def test_container_validates_published_bytes_before_syntax_check() -> None:
    """即使宿主已经替换，容器仍只见前半段时也不能执行语法检查或 reload。"""
    import hashlib

    from api_upstream import SLOTS
    from compatible_rolling import DockerRuntime

    class RecordingRuntime(DockerRuntime):
        visible = b"server api"
        syntax = 0

        def _web(self, script: str, *args: str, timeout: int = 12) -> str:
            if script == "nginx -t":
                self.syntax += 1
            else:
                assert "stat -c %s" in script and "sha256sum" in script
                assert args[0] == "/etc/nginx/runtime-upstreams/active-api.conf"
                if args[1:] != (str(len(self.visible)), hashlib.sha256(self.visible).hexdigest()):
                    raise ReleaseError("incomplete")
            return ""

    host = RecordingRuntime("fixture", lambda *args, **kwargs: "", lambda: None, lambda image: None)
    with pytest.raises(ReleaseError, match="incomplete"):
        host.validate("api-next")
    host.visible = SLOTS["api-next"].encode().replace(b"api-next", b"api-fake")
    with pytest.raises(ReleaseError, match="incomplete"):
        host.validate("api-next")
    assert host.syntax == 0
    host.visible = SLOTS["api-next"].encode()
    host.validate("api-next")
    assert host.syntax == 1
