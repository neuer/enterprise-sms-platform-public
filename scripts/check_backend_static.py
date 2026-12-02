#!/usr/bin/env python3
"""各门禁共用同一后端 Ruff/Mypy 范围，并拒绝依赖锁漂移。"""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MYPY_TARGETS = (
    "app",
    "migrations",
    "scripts_support",
    *(f"../scripts/{path.name}" for path in sorted((ROOT / "scripts").glob("*.py"))),
    *(f"../deploy/scripts/{path.name}" for path in sorted((ROOT / "deploy/scripts").glob("*.py"))),
)


def main() -> int:
    """一次配置驱动本地、CI 和 full G2 的静态检查。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool", choices=("ruff", "mypy", "all"), default="all")
    args = parser.parse_args()
    ruff_targets = [
        "app",
        "migrations",
        "scripts_support",
        "tests",
        "../scripts",
        "../deploy/scripts",
    ]
    if (ROOT / ".cursor/hooks").is_dir():
        ruff_targets.append("../.cursor/hooks")
    for name, targets in (("ruff", ("check", *ruff_targets)), ("mypy", MYPY_TARGETS)):
        if args.tool in (name, "all"):
            result = subprocess.run(["uv", "run", "--locked", name, *targets], cwd=ROOT / "backend")
            if result.returncode:
                return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
