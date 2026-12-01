"""后端单测共享加密服务夹具：统一单版本与双版本轮换密钥构造。"""

from __future__ import annotations

import base64
import json

from app.services.crypto import CryptoService


def _encode_key(fill: bytes) -> str:
    if len(fill) != 1:
        raise ValueError("fill must be a single byte")
    return base64.b64encode(fill * 32).decode("ascii")


def make_crypto(fill: bytes = b"k") -> CryptoService:
    """使用重复单字节构造单版本对称 AES/HMAC 测试 CryptoService。"""
    key = _encode_key(fill)
    return CryptoService.from_secret_values(key, key)


def make_rotated_crypto(
    v1_fill: bytes = b"1",
    v2_fill: bytes = b"2",
    *,
    active_version: int = 2,
) -> CryptoService:
    """构造含版本 1 与版本 2 的轮换密钥环测试 CryptoService。"""
    ring = json.dumps(
        {
            "active_version": active_version,
            "keys": {
                "1": _encode_key(v1_fill),
                "2": _encode_key(v2_fill),
            },
        }
    )
    return CryptoService.from_secret_values(ring, ring)
