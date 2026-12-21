"""仅检查隔离通道替身在实际调用入口采得的单调纳秒序列。"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path

PREFIX = "G2_ROBOT_INVOKE_NS="
INTERVAL = 3334000000
WINDOW = 60000000000


def measure(times: Sequence[int], expected: int) -> dict[str, object]:
    """逐次检查左开右闭 60 秒滑窗。缺采、倒序、重复和样本过短均不通过。"""
    if (
        type(expected) is not int
        or expected < 19
        or len(times) != expected
        or any(type(v) is not int or v <= 0 for v in times)
    ):
        raise ValueError("incomplete sample")
    gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
    first = 0
    counts = []
    for i, end in enumerate(times):
        while first < i and times[first] <= end - WINDOW:
            first += 1
        counts.append(i + 1 - first)
    if min(gaps) < INTERVAL or times[-1] - times[0] < WINDOW or max(counts) > 18:
        raise ValueError("provider pacing violation")
    return {
        "calls": len(times),
        "span_ns": times[-1] - times[0],
        "min_ns": min(gaps),
        "max_in_60s": max(counts),
        "rolling_counts": counts,
        "monotonic_ns": list(times),
    }


def parse(lines: Sequence[str], expected: int) -> dict[str, object]:
    samples = []
    for line in lines:
        if PREFIX not in line:
            continue
        match = re.fullmatch(PREFIX + r"([0-9]{1,20})", line)
        if not match:
            raise ValueError("invalid event")
        samples.append(int(match.group(1)))
    return measure(samples, expected)


if __name__ == "__main__":
    report = parse(Path(sys.argv[1]).read_text(encoding="utf8").splitlines(), int(sys.argv[2]))
    print(json.dumps(report, sort_keys=True))
