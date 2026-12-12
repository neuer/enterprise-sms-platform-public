"""同机一次性传输材料，只使用 root 控制的临时目录，不接受调用方传入路径或凭据。"""

from __future__ import annotations

import hashlib
import hmac
import os
import stat
import sys
from pathlib import Path

ROOT = Path("/run/sms-catalog-transfer")
LIMIT = 8 * 1024 * 1024
ROOT_UID = 0
CONTAINER_UID = 10001


def _directory(path: Path, uid: int) -> None:
    metadata = path.lstat()
    if not (
        stat.S_ISDIR(metadata.st_mode) and metadata.st_uid == uid
        and stat.S_IMODE(metadata.st_mode) == 0o700
    ):
        raise ValueError("unsafe transfer directory")


def _read(path: Path, uid: int, length: int | None = None) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        metadata = os.fstat(fd)
        if not (
            stat.S_ISREG(metadata.st_mode) and metadata.st_uid == uid
            and stat.S_IMODE(metadata.st_mode) in {0o400, 0o600} and metadata.st_nlink == 1
            and 0 < metadata.st_size <= LIMIT
        ):
            raise ValueError("unsafe transfer file")
        raw = handle.read(LIMIT + 1)
        if len(raw) != metadata.st_size or (length is not None and len(raw) != length):
            raise ValueError("invalid transfer length")
        return raw


def _create(name: str, value: bytes, uid: int) -> None:
    with (ROOT / name).open("xb") as handle:
        handle.write(value)
        handle.flush()
        os.fchmod(handle.fileno(), 0o400)
        os.fchown(handle.fileno(), uid, uid)


def prepare() -> None:
    """生成单次独立材料，已存在批次不可覆盖。"""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    ROOT.mkdir(mode=0o700)
    _directory(ROOT, ROOT_UID)
    key = Ed25519PrivateKey.generate()
    aes = os.urandom(32)
    batch = os.urandom(32)
    _create("catalog_source", key.private_bytes_raw() + aes, CONTAINER_UID)
    _create("catalog_batch", batch, CONTAINER_UID)
    _create("recipient", key.public_key().public_bytes_raw() + aes + batch, ROOT_UID)
    (ROOT / "out").mkdir(mode=0o700)
    os.chown(ROOT / "out", CONTAINER_UID, CONTAINER_UID)


def receive(expected: str) -> None:
    """接收只认源进程独立报告的摘要与本机固定公钥，复制后不再挂载可写输出目录。"""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    _directory(ROOT, ROOT_UID)
    _directory(ROOT / "out", CONTAINER_UID)
    recipient = _read(ROOT / "recipient", ROOT_UID, 96)
    blob = _read(ROOT / "out/catalog.bin", CONTAINER_UID)
    digest = hashlib.sha256(blob).digest()
    if not hmac.compare_digest(digest.hex(), expected):
        raise ValueError("transfer digest mismatch")
    Ed25519PublicKey.from_public_bytes(recipient[:32]).verify(blob[:64], blob[64:])
    _create("received", blob, CONTAINER_UID)
    _create("target", recipient + digest, CONTAINER_UID)


def check() -> None:
    """固定路径、属主和文件类型，在启动容器前复核已封存的摘要。"""
    _directory(ROOT, ROOT_UID)
    material = _read(ROOT / "target", CONTAINER_UID, 128)
    blob = _read(ROOT / "received", CONTAINER_UID)
    if not hmac.compare_digest(hashlib.sha256(blob).digest(), material[96:]):
        raise ValueError("transfer digest mismatch")


if __name__ == "__main__":
    os.umask(0o077)
    if os.geteuid() != 0:
        raise SystemExit(2)
    match sys.argv[1:]:
        case ["prepare"]:
            prepare()
        case ["receive", expected]:
            receive(expected)
        case ["check"]:
            check()
        case _:
            raise SystemExit(2)
