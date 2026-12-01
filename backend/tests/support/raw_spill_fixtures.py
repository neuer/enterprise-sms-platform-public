"""原始报文落盘单测共享夹具：枚举指定后缀的遗留临时或隔离文件。"""

from __future__ import annotations

from pathlib import Path


def leftover_spill_names(directory: Path, *suffixes: str) -> list[str]:
    """返回目录下文件名以任一指定后缀结尾的文件名列表。"""
    return [
        path.name
        for path in directory.iterdir()
        if any(path.name.endswith(suffix) for suffix in suffixes)
    ]
