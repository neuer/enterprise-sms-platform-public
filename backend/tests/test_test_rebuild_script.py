from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "test_rebuild.sh"


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.mark.parametrize(
    "arguments",
    [
        ("--ref",),
        ("--ref", "main"),
        ("--ref", "origin/../main"),
        ("--ref", "origin/main; rm -rf /"),
        ("apply",),
        ("--public-snapshot-cutover",),
    ],
)
def test_rebuild_rejects_invalid_arguments_before_any_network_or_ssh(
    arguments: tuple[str, ...],
) -> None:
    """参数校验先于 fetch、CI 核验与 SSH，非法输入只返回用法错误。"""
    result = _run(*arguments)

    assert result.returncode == 2
    assert "test-rebuild" in result.stderr or "usage:" in result.stderr


def test_rebuild_rejects_config_with_unexpected_keys(tmp_path: Path) -> None:
    """本地连接文件只接受目标与端口，出现其它键立即失败且不回显其值。"""
    checkout = tmp_path / "repo"
    (checkout / "scripts").mkdir(parents=True)
    script = checkout / "scripts" / "test_rebuild.sh"
    shutil.copy2(SCRIPT, script)
    (checkout / ".env.test-update").write_text(
        "SMS_TEST_UPDATE_TARGET=operator@test-host\nSMS_TEST_PASSWORD=do-not-echo\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        ["bash", str(script)],
        env={"PATH": os.environ["PATH"]},
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 1
    assert "只允许" in result.stderr
    assert "do-not-echo" not in result.stderr + result.stdout


def test_retired_test_update_script_is_absent() -> None:
    """旧 test_update.sh 入口已退役，不得恢复可执行脚本文件。"""
    assert SCRIPT.is_file()
    assert not (ROOT / "scripts" / "test_update.sh").exists()
