from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TextIO

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import verify_image_security as gate  # noqa: E402

SHA = "a" * 40
IMAGE = "sha256:" + "b" * 64


@pytest.mark.parametrize(
    "defect", ["none", "high", "missing", "identity", "stale", "future", "exit"]
)
def test_scan_gate_rejects_incomplete_or_mismatched_evidence(defect: str) -> None:
    raw = {
        "SchemaVersion": 2,
        "Metadata": {"ImageID": IMAGE},
        "Results": [{"Type": "alpine", "Vulnerabilities": []}],
    }
    database = {"updated_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat()}
    if defect == "high":
        raw["Results"][0]["Vulnerabilities"] = [  # type: ignore[index]
            {"Severity": "HIGH", "VulnerabilityID": "CVE-2026-12345"}
        ]
    if defect == "identity":
        raw["Metadata"] = {"ImageID": "sha256:" + "c" * 64}
    if defect in {"stale", "future"}:
        delta = timedelta(days=2 if defect == "stale" else -1)
        database["updated_at"] = (datetime.now(UTC) - delta).isoformat()
    result = gate.scan_summary(
        None if defect == "missing" else raw, 2 if defect == "exit" else 0, IMAGE, database
    )
    assert (result["outcome"] == "passed") is (defect == "none")


@pytest.mark.parametrize("label,platform", [("development", "amd64"), (SHA, "arm64")])
def test_image_source_and_platform_are_enforced(
    monkeypatch: pytest.MonkeyPatch, label: str, platform: str
) -> None:
    inspected = [
        {
            "Id": IMAGE,
            "Os": "linux",
            "Architecture": platform,
            "Config": {"Labels": {"org.opencontainers.image.revision": label}},
        }
    ]
    monkeypatch.setattr(gate, "command", lambda *args: json.dumps(inspected))
    with pytest.raises(ValueError):
        gate.inspect_image("candidate", SHA)


def test_dirty_source_cannot_produce_sha_bound_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "command", lambda *args: " M backend/Dockerfile")
    with pytest.raises(ValueError, match="unclean"):
        gate.source_sha()


@pytest.mark.parametrize(
    "attempts",
    [
        [(125, ""), (0, "clean")],
        [(125, ""), (1, "findings")],
        [(125, ""), (125, ""), (125, "")],
        [(125, "partial")],
        [(1, "findings")],
        [(1, "")],
        [(2, "")],
    ],
)
def test_only_empty_docker_start_failures_are_retried(
    attempts: list[tuple[int, str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pending = iter(attempts)
    sleeps: list[int] = []
    report = tmp_path / "report.json"

    def fake_run(
        args: tuple[str, ...], *, cwd: Path, stdout: TextIO, stderr: int, check: bool
    ) -> subprocess.CompletedProcess[bytes]:
        assert cwd == ROOT and stderr == subprocess.PIPE and not check
        code, output = next(pending)
        stdout.write(output)
        return subprocess.CompletedProcess(args, code)

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    monkeypatch.setattr(gate.time, "sleep", sleeps.append)
    assert gate.run_scanner(("docker", "run"), report) == attempts[-1][0]
    assert report.read_text() == attempts[-1][1]
    assert list(pending) == []
    assert len(sleeps) == len(attempts) - 1


def test_scan_image_enables_vuln_secret_and_misconfig_scanners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    captured_args: list[tuple[str, ...]] = []
    monkeypatch.setattr(gate, "inspect_image", lambda _img, _sha: (IMAGE, "linux/amd64"))

    def fake_command(*args: str) -> str:
        if args[:3] == ("docker", "image", "save"):
            Path(args[args.index("--output") + 1]).write_text("archive", encoding="utf-8")
        return ""

    def fake_run(cmd: tuple[str, ...], **kwargs: object) -> SimpleNamespace:
        captured_args.append(tuple(cmd))
        stdout = kwargs.get("stdout")
        if hasattr(stdout, "write"):
            stdout.write(
                json.dumps(
                    {
                        "SchemaVersion": 2,
                        "Metadata": {"ImageID": IMAGE},
                        "Results": [{"Type": "alpine", "Vulnerabilities": []}],
                    }
                )
            )
            stdout.flush()
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(gate, "command", fake_command)
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(
        gate,
        "_database_metadata",
        lambda _p: {"updated_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat()},
    )
    scratch = tmp_path / "scratch"
    output = tmp_path / "out"
    scratch.mkdir()
    output.mkdir()
    gate.scan_image("api", "sms-platform-api:local", SHA, scratch, output)
    assert captured_args
    trivy_cmd = captured_args[0]
    idx = trivy_cmd.index("--scanners")
    assert trivy_cmd[idx + 1] == "vuln,secret,misconfig"
