"""跨进程发布调度验收，使用独立 Git 仓库、临时状态目录和本机 SSH 替身。"""

from __future__ import annotations

import fcntl
import json
import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import delivery_agent as agent  # noqa: E402
import promote_harbor as promotion  # noqa: E402
import sms_delivery as sms  # noqa: E402
from release_manager import IMAGE_ENV_MAP  # noqa: E402

REPO = "sample/demo"
FLOW = "release.yml"
DIGEST = "sha256:" + "a" * 64
Doc = dict[str, Any]


def private(p: Path, text: str, permission: int = 0o600) -> Path:
    p.write_text(text)
    p.chmod(permission)
    return p


def make_agent(root: Path, role: str, **override: Any) -> agent.Agent:
    base = root / role
    base.mkdir()
    state = base / "state"
    state.mkdir(mode=0o700)
    cfg = {
        "repository": REPO,
        "workflow": FLOW,
        "state": str(state),
        "adapter": str(root / "adapter.py"),
        "staging_host": "demo-staging" if role == "publisher" else None,
        "role": role,
        **override,
    }
    return agent.Agent(private(base / "config", json.dumps(cfg)))


def entry(number: int, **kwargs: Any) -> Doc:
    return {
        "run_number": number,
        "id": 100 + number,
        "run_attempt": 1,
        "head_sha": "1" * 40,
        "path": ".github/workflows/" + FLOW,
        "event": "push",
        "head_branch": "v1.0.0",
        "repository": {"full_name": REPO},
        "head_repository": {"full_name": REPO},
        "status": "completed",
        "conclusion": "success",
        **kwargs,
    }


def release(number: int = 2) -> Doc:
    return dict(
        number=number,
        repository=REPO,
        workflow=FLOW,
        id=number + 100,
        attempt=1,
        sha="1" * 40,
        event="workflow_dispatch",
        ref="main",
    )


def test_initial_cursor_and_retry_after_ack_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实调用两个 CLI 进程及本地 Git，模拟 SSH 在部署后回执丢失。"""
    pub = make_agent(tmp_path, "publisher")
    stage = make_agent(tmp_path, "staging")
    binary = tmp_path / "bin"
    binary.mkdir()
    monkeypatch.setenv("PATH", str(binary) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "isolated.gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG_COUNT"):
        monkeypatch.delenv(key, raising=False)
    repo = tmp_path / "local"
    repo.mkdir()

    def git(*args: str) -> str:
        return agent.call("git", *args, cwd=repo).decode().strip()

    git("init", "--initial-branch=main")
    git("config", "--global", f"url.{repo.as_uri()}.insteadOf", f"https://github.com/{REPO}.git")
    git("config", "--global", "protocol.allow", "never")
    git("config", "--global", "protocol.file.allow", "always")
    git(
        "-c",
        "user.email=t@example.invalid",
        "-c",
        "user.name=test",
        "commit",
        "--allow-empty",
        "-m",
        "test",
    )
    git("tag", "v1.0.0")
    sha = git("rev-parse", "HEAD")
    monkeypatch.setenv("FIXTURE", str(tmp_path))
    private(binary / "gh", '#!/bin/sh\ncat "$FIXTURE/runs"\n', 0o700)
    private(
        binary / "ssh",
        f"""#!{sys.executable}
import os,sys,subprocess,pathlib
p=pathlib.Path(os.environ['FIXTURE'])
assert sys.argv[-2:]==['demo-staging','receive-staging-v1']
os.environ["SSH_ORIGINAL_COMMAND"]=sys.argv[-1]
r=subprocess.run([sys.executable,"-I","-B",{str(Path(agent.__file__))!r},"receive",
                  "--config",str(p/"staging/config")],capture_output=True)
if r.returncode: sys.exit(2)
if not (p/"lost").exists():
    (p/"lost").touch()
    sys.exit(1)
sys.stdout.buffer.write(r.stdout)
""",
        0o700,
    )
    private(
        pub.adapter,
        """import sys, json, os, pathlib
job=json.load(sys.stdin)
base=pathlib.Path(os.environ['FIXTURE'])
with (base/"steps").open("a") as log: print(sys.argv[1],job["run"]["number"],file=log)
print(json.dumps({"digest":"test"} if sys.argv[1]=="publish" else {"state":"healthy"}))
""",
    )
    runs = tmp_path / "runs"
    private(runs, json.dumps({"workflow_runs": [entry(1)]}))
    assert pub.execute("init")["number"] == 1
    stage.execute("init")
    assert pub.execute("poll")["state"] == "idle"
    with pytest.raises(agent.Blocked):
        pub.execute("init")
    private(
        runs,
        json.dumps({"workflow_runs": [entry(3, conclusion="failure"), entry(2, head_sha=sha)]}),
    )
    with pytest.raises(agent.Blocked, match="ssh"):
        pub.execute("poll")
    assert pub.execute("status")["published"]
    assert stage.execute("status")["number"] == 2
    assert pub.execute("poll")["state"] == "staged"
    assert pub.execute("poll")["state"] == "idle"
    assert (tmp_path / "steps").read_text().splitlines() == ["publish 2", "stage 2"]
    assert agent.read(pub.path)["receipt"] == agent.read(stage.path)["receipt"]
    git(
        "-c",
        "user.email=t@example.invalid",
        "-c",
        "user.name=test",
        "commit",
        "--allow-empty",
        "-m",
        "second",
    )
    newer = git("rev-parse", "HEAD")
    with pytest.raises(agent.Blocked, match="tag drift"):
        pub.checkout(release(3) | {"sha": newer, "event": "push", "ref": "v1.0.0"}, sha)
    with pytest.raises(agent.Blocked, match="git operation"):
        pub.checkout(release(4) | {"sha": sha}, newer)


def test_staging_interruption_requires_local_confirmation(tmp_path: Path) -> None:
    stage = make_agent(tmp_path, "staging")
    stage.execute("init")
    packet = {"run": release(), "artifact": {"digest": DIGEST}}
    with patch.object(stage, "invoke", return_value={"state": "failed"}) as invoke:
        with pytest.raises(agent.Blocked):
            stage.receive(agent.read(stage.path), packet)
        with pytest.raises(agent.Blocked, match="interrupted"):
            stage.receive(agent.read(stage.path), packet)
        with pytest.raises(agent.Blocked):
            stage.execute("resume", approval="wrong")
        assert invoke.call_count == 1
    with patch.object(stage, "invoke", return_value={"state": "healthy"}):
        status = stage.execute("status")
        assert stage.execute("resume", approval=status["confirmation"])["state"] == "staged"
    for run in [
        release(1),
        release(2) | {"attempt": 2},
        release(3) | {"repository": "someone/else"},
    ]:
        with pytest.raises(agent.Blocked):
            stage.receive(agent.read(stage.path), packet | {"run": run})
    with pytest.raises(agent.Blocked):
        stage.execute("poll")
    with pytest.raises(agent.Blocked):
        stage.execute("receive")


def test_pagination_and_workflow_boundary(tmp_path: Path) -> None:
    pub = make_agent(tmp_path, "publisher")
    page1 = {"workflow_runs": [entry(i) for i in range(105, 5, -1)]}
    page2 = {
        "workflow_runs": [
            entry(5, event="workflow_dispatch", head_branch="main"),
            entry(4, head_branch="unrelated"),
            entry(3, status="in_progress"),
            entry(2, event="workflow_dispatch", head_branch="feature"),
            entry(1),
        ]
    }
    with patch.object(agent, "call", side_effect=[agent.encode(page1), agent.encode(page2)]):
        assert [r["number"] for r in pub.runs(1)] == list(range(5, 106))
    changes: list[Doc] = [
        {"path": "wrong"},
        {"head_repository": {"full_name": "other/demo"}},
        {"event": "pull_request"},
        {"run_attempt": 0},
        {"head_sha": "malformed"},
    ]
    for change in changes:
        with (
            patch.object(
                agent, "call", return_value=agent.encode({"workflow_runs": [entry(2, **change)]})
            ),
            pytest.raises(agent.Blocked),
        ):
            pub.runs(1)


def test_dispatch_rejects_invalid_receipt_and_lock_conflicts(tmp_path: Path) -> None:
    pub = make_agent(tmp_path, "publisher")
    with (
        patch.object(agent, "call", return_value=b'{"state":"staged","receipt":"foreign"}'),
        pytest.raises(agent.Blocked),
    ):
        pub.dispatch({"run": release()})
    with (pub.root / "lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError):
            pub.execute("init")
    for message in [b'{"run":1,"run":2}', b"[]", b" " * 32769]:
        with pytest.raises(agent.Blocked):
            agent.decode(message)
    with pytest.raises(agent.Blocked):
        make_agent(tmp_path / "publisher", "staging", staging_host="other")


@pytest.mark.parametrize(
    "override",
    [
        "ENVIRONMENT=production",
        "VENDOR_MOCK=0",
        "COMPOSE_PROJECT_NAME=sms-platform",
        "AUTH_MOCK=0",
        "VENDOR_BASE_URL=https://other.example.com",
    ],
)
def test_no_production_staging(tmp_path: Path, override: str) -> None:
    base = (ROOT / "deploy/.env.example").read_text()
    with pytest.raises(agent.Blocked):
        sms.check_mock(private(tmp_path / "settings", base + "\n" + override))


def test_sms_staging_probes_exact_mock_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    private(tmp_path / "harbor-project", "registry.example.com/sms")
    private(tmp_path / ".env", (ROOT / "deploy/.env.example").read_text())
    monkeypatch.setattr(sms, "ROOT", tmp_path)
    run = release()
    doc = {
        "state": "images_verified",
        "digest": DIGEST,
        "git_sha": run["sha"],
        "workflow_run_id": run["id"],
        "workflow_run_attempt": 1,
        "images": {r: f"registry.example.com/sms/{r}@{DIGEST}" for r in IMAGE_ENV_MAP},
        "image_ids": {r: DIGEST for r in IMAGE_ENV_MAP},
    }
    request = {
        "artifact": {"digest": DIGEST},
        "folder": str(tmp_path),
        "state": str(tmp_path),
        "run": run,
    }
    calls = []

    def fake(*cmd: str, **kwargs: Any) -> bytes:
        calls.append(cmd)
        if cmd[1] == "release":
            return agent.encode(doc)
        if cmd[1] == "ps":
            return b"a" * 64
        if cmd[1] == "inspect":
            return f"sms-staging {DIGEST} true".encode()
        return b""

    monkeypatch.setattr(sms, "call", fake)
    with patch.dict(os.environ):
        assert sms.stage(request) == {"state": "healthy"}
        assert os.environ["COMPOSE_PROJECT_NAME"] == "sms-staging"
        assert os.environ["SMS_SECRETS_MODE"] == "development"
        assert all(os.environ[v] == doc["images"][r] for r, v in IMAGE_ENV_MAP.items())
        assert calls[1][1:6] == ("up", "-d", "--no-build", "--pull", "never")
        assert [c[1] for c in calls[2:4]] == ["probe-web-readyz", "probe-workers"]
        assert len([c for c in calls if c[1] == "inspect"]) == 13
        calls.clear()
        doc["workflow_run_attempt"] = 2
        with pytest.raises(agent.Blocked):
            sms.stage(request)
        assert len(calls) == 1


def test_delivery_systemd_contract() -> None:
    folder = ROOT / "deploy/delivery"
    service = (folder / "harbor-delivery@.service").read_text()
    timer = (folder / "harbor-delivery@.timer").read_text()
    assert "User=delivery-%i" in service and " poll --config " in service
    assert "OnCalendar=*:0/5" in timer and "Persistent=true" in timer
    for role in ["publisher", "publish-only", "staging"]:
        cfg = agent.read(folder / f"{role}.example.json")
        assert cfg["role"] == role and cfg["repository"] == promotion.REPO
        assert cfg["workflow"] == Path(promotion.WORKFLOW).name


def test_reject_only_inspected_run_and_no_cross_project_reuse(tmp_path: Path) -> None:
    stage = make_agent(tmp_path, "staging")
    stage.execute("init")
    packet = {"run": release(), "artifact": {"digest": DIGEST}}
    with (
        patch.object(stage, "invoke", side_effect=agent.Blocked("mock")),
        pytest.raises(agent.Blocked),
    ):
        stage.receive(agent.read(stage.path), packet)
    with pytest.raises(agent.Blocked):
        stage.execute("reject", approval="wrong")
    confirm = stage.execute("status")["confirmation"]
    assert stage.execute("reject", approval=confirm) == {"state": "rejected", "number": 2}
    assert agent.read(stage.root / "rejected-102-1.json") == packet
    with pytest.raises(agent.Blocked):
        stage.receive(agent.read(stage.path), packet)
    replaced = private(
        stage.folder / "config", json.dumps(stage.cfg | {"repository": "other/target"})
    )
    with pytest.raises(agent.Blocked, match="binding"):
        agent.Agent(replaced).execute("status")


def test_publisher_never_runs_changed_controls(tmp_path: Path) -> None:
    run = release()
    checkout = tmp_path / "source"
    checkout.mkdir()
    (checkout / "scripts").mkdir()
    private(checkout / "scripts/verify_release.sh", "exit 0")
    request = {"run": run, "folder": str(tmp_path), "state": str(tmp_path)}
    with (
        patch.object(sms, "call", return_value=run["sha"].encode()),
        patch.object(promotion, "promote") as promote,
        pytest.raises(agent.Blocked, match="review"),
    ):
        sms.publish(request)
    promote.assert_not_called()


def test_sms_publish_binds_the_discovered_attempt(tmp_path: Path) -> None:
    run = release()
    request = {"run": run, "folder": str(tmp_path), "state": str(tmp_path)}
    (tmp_path / "source").symlink_to(ROOT, target_is_directory=True)
    with (
        patch.object(sms, "call", return_value=run["sha"].encode()),
        patch.object(promotion, "ROOT", ROOT),
        patch.dict(os.environ),
        patch.object(promotion, "promote", return_value={"digest": DIGEST}) as promote,
    ):
        assert sms.publish(request) == {"digest": DIGEST}
        assert promote.call_args.kwargs == {"verify_only": False, "expected_attempt": 1}
    with (
        patch.object(promotion, "run", return_value=run["sha"]),
        patch.object(promotion, "download", return_value=2),
        patch.object(promotion, "candidate") as candidate,
        pytest.raises(RuntimeError, match="attempt"),
    ):
        promotion.promote(
            tmp_path / "evidence",
            private(tmp_path / "project", "registry.example.com/test"),
            10,
            verify_only=True,
            expected_attempt=1,
        )
    candidate.assert_not_called()


@pytest.mark.parametrize(
    "artifact",
    [{"digest": DIGEST}, {"refs": {"backend": "example/demo/backend@" + DIGEST}}],
)
def test_publish_only_continues_without_ssh_or_staging_receipts(
    tmp_path: Path, artifact: Doc
) -> None:
    """仅入库使用相同的校验适配器，保留原始制品证据，不能生成预生产回执。"""
    pub = make_agent(tmp_path, "publish-only")
    with (
        patch.object(pub, "runs", side_effect=[[release(1)], [release()], [release(3)], []]),
        patch.object(pub, "checkout") as checkout,
        patch.object(pub, "invoke", return_value=artifact) as invoke,
        patch.object(agent, "call", side_effect=AssertionError("unexpected external call")),
    ):
        assert pub.execute("init")["number"] == 1
        for number in (2, 3):
            run = release(number)
            assert pub.execute("poll") == {"state": "published", "number": number}
            outcome = agent.read(pub.root / f"published-{run['id']}-1.json")
            assert outcome["packet"] == {"run": run, "artifact": artifact}
            assert "receipt" not in outcome and outcome["state"] == "published"
            assert agent.read(pub.path) == outcome
            status = pub.execute("status")
            assert status["last_published"] == run and status["last_success"] is None
            assert status["published"] and status["pending"] is None
            assert status["last_digest"] == artifact.get("digest")
        assert not list(pub.root.glob("staged-*"))
        assert pub.execute("poll") == {"state": "idle", "number": 3}
        assert [c.args[0] for c in invoke.call_args_list] == ["publish", "publish"]
        checkout.assert_called_with(release(3), release()["sha"])
        for action in ("receive", "resume"):
            with pytest.raises(agent.Blocked):
                pub.execute(action)


def test_publish_only_failure_and_restart(tmp_path: Path) -> None:
    """验签失败不推进进度。入库后仅补记中断的本地归档，不重复上传。"""
    pub = make_agent(tmp_path, "publish-only")
    with (
        patch.object(pub, "runs", side_effect=[[], [release()]]),
        patch.object(pub, "checkout"),
        patch.object(pub, "invoke", side_effect=agent.Blocked("verification")),
    ):
        pub.execute("init")
        with pytest.raises(agent.Blocked, match="verification"):
            pub.execute("poll")
    status = pub.execute("status")
    assert status["number"] == 0 and status["pending"] == release()
    assert not status["published"] and not list(pub.root.glob("published-*"))
    with (
        patch.object(pub, "checkout"),
        patch.object(pub, "invoke", return_value={"digest": DIGEST}),
        patch.object(pub, "complete", side_effect=OSError("disk full")),
        pytest.raises(OSError),
    ):
        pub.execute("poll")
    restart = agent.Agent(pub.folder / "config")
    with patch.object(agent, "call", side_effect=AssertionError("no retry needed")):
        assert restart.execute("poll") == {"state": "published", "number": 2}
        assert restart.execute("status")["pending"] is None


def test_publish_only_requires_explicit_separate_binding(tmp_path: Path) -> None:
    with pytest.raises(agent.Blocked):
        make_agent(tmp_path, "publisher", staging_host=None)
    with pytest.raises(agent.Blocked):
        make_agent(tmp_path, "publish-only", staging_host="demo-staging")
    root = tmp_path / "switch"
    root.mkdir()
    pub = make_agent(root, "publish-only")
    with patch.object(pub, "runs", return_value=[]):
        pub.execute("init")
    other = dict(pub.cfg, role="publisher", staging_host="demo-staging")
    updated = agent.Agent(private(pub.folder / "full", json.dumps(other)))
    with pytest.raises(agent.Blocked, match="binding"):
        updated.execute("poll")
    with pytest.raises(agent.Blocked):
        pub.dispatch({"run": release()})
    with pytest.raises(agent.Blocked, match="receiver"):
        pub.receive(agent.read(pub.path), {"run": release(), "artifact": {"digest": DIGEST}})
    with pytest.raises(agent.Blocked, match="completion mode"):
        pub.complete({"run": release()}, {"state": "staged"})
