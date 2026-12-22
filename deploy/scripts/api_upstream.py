"""生命周期锁保护的 Nginx 后端目录。仅允许主 API 和独立候选两个地址。"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path

FILE = "active-api.conf"
SLOTS = {name: f"server {name}:8000;\n" for name in ("api", "api-next")}


# 发布器和隔离演练都按重载前的真实进程集合确认排空。
READ_WORKERS = 'pid=$(cat /tmp/nginx.pid); cat "/proc/$pid/task/$pid/children"'
DRAIN_WORKERS = (
    'for n in $(seq 1 150); do left=0; for pid in "$@"; do '
    'if test -d "/proc/$pid"; then left=1; fi; done; '
    'test "$left" = 1 || exit 0; sleep .5; done; exit 1'
)


def mount_probe(slot: str) -> tuple[str, str, str, str]:
    """只读挂载连续两次呈现预期长度和内容后，才能运行 nginx -t。"""
    if slot not in SLOTS:
        raise ValueError("invalid upstream choice")
    body = SLOTS[slot].encode()
    return (
        'f="$1"; ok=0; for n in $(seq 1 30); do '
        'if [ ! -L "$f" ] && [ -f "$f" ] && [ "$(stat -c %s "$f")" = "$2" ] '
        '&& [ "$(sha256sum "$f" | cut -d" " -f1)" = "$3" ]; then '
        'ok=$((ok+1)); [ "$ok" -lt 2 ] || exit 0; else ok=0; fi; '
        "sleep .1; done; exit 1",
        "/etc/nginx/runtime-upstreams/" + FILE,
        str(len(body)),
        hashlib.sha256(body).hexdigest(),
    )


def _directory(directory: Path) -> None:
    """挂载只读目录，拒绝可被其他用户写入或被重定向的路径。"""
    if directory.resolve() != directory.absolute():
        raise ValueError("upstream directory redirected")
    meta = directory.lstat()
    if (
        not stat.S_ISDIR(meta.st_mode)
        or meta.st_uid != os.geteuid()
        or meta.st_mode & 0o022
        or meta.st_mode & 0o005 != 0o005
    ):
        raise ValueError("unsafe upstream directory")


def read_slot(directory: Path) -> str:
    _directory(directory)
    path = directory / FILE
    st = path.lstat()
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_uid != os.geteuid()
        or stat.S_IMODE(st.st_mode) != 0o644
        or st.st_nlink != 1
        or st.st_size > 64
    ):
        raise ValueError("unsafe upstream file")
    body = path.read_bytes()
    for name, expected in SLOTS.items():
        if body == expected.encode():
            return name
    raise ValueError("unknown upstream")


def _publish(directory: Path, slot: str, fd: int) -> None:
    with tempfile.NamedTemporaryFile(
        dir=directory, prefix=".new-", delete=False
    ) as out:
        candidate = Path(out.name)
        try:
            out.write(SLOTS[slot].encode())
            out.flush()
            os.fchmod(out.fileno(), 0o644)
            os.fsync(out.fileno())
        except BaseException:
            candidate.unlink(missing_ok=True)
            raise
    # 先关闭文件再发布，避免虚拟文件系统仍在同步长度时读到截断内容。
    try:
        os.replace(candidate, directory / FILE)
        os.fsync(fd)
    finally:
        candidate.unlink(missing_ok=True)


def bootstrap(directory: Path) -> str:
    """首次引导只创建主端，重入时不得覆盖有效候选或修补未知文件。"""
    try:
        directory.mkdir(mode=0o755)
    except FileExistsError:
        pass
    else:
        directory.chmod(0o755)
    _directory(directory)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if not os.path.lexists(directory / FILE):
            _publish(directory, "api", fd)
        return read_slot(directory)
    finally:
        os.close(fd)


def replace_checked(directory: Path, slot: str, validate: Callable[[], None]) -> None:
    """验证时 worker 仍处理旧配置，nginx -t 失败恢复原文件，禁止 reload。"""
    if slot not in SLOTS:
        raise ValueError("invalid upstream choice")
    _directory(directory)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        previous = read_slot(directory)
        try:
            _publish(directory, slot, fd)
            validate()
        except BaseException:
            _publish(directory, previous, fd)
            raise
    finally:
        os.close(fd)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    bootstrap(parser.parse_args().directory)
