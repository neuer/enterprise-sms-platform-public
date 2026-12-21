"""D132 附录的两段 X25519、HKDF、AES-GCM 信封。两个用途的钥匙分别挂载。"""

from __future__ import annotations

import base64
import os
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.notify.plan import encode
from app.settings import read_secret_file

HOST = b"host-ingress"
CHANNEL = b"channel-target"
TARGET_FIELDS = (
    "app_id",
    "order_id",
    "leg_id",
    "channel",
    "provider_bucket_id",
    "recipient_ref",
    "policy_version",
    "owner_auth_generation",
    "enc_key_version",
    "key_id",
)


class Envelope(NamedTuple):
    nonce: bytes
    ciphertext: bytes
    wrapped: bytes


def mounted_key(path: Path) -> bytes:
    """密钥仅从文件读取，拒绝空密钥和无效编码。"""
    raw = base64.b64decode(read_secret_file(path), validate=True)
    if len(raw) != 32 or not any(raw):
        raise ValueError("invalid envelope key")
    return raw


def target_aad(data: Mapping[str, object]) -> bytes:
    """目标信封与应用、订单、腿、目标桶、版本和密钥不可分离。"""
    if type(data.get("aad_version")) is not int or data["aad_version"] != 1:
        raise ValueError("invalid AAD version")
    if any(data.get(k) in (None, "") or isinstance(data[k], bool) for k in TARGET_FIELDS):
        raise ValueError("incomplete AAD context")
    return encode([1, "channel_target_v1", *[str(data[k]) for k in TARGET_FIELDS]])


def _derive(shared: bytes, label: bytes, aad: bytes) -> bytes:
    if label not in (HOST, CHANNEL) or not aad:
        raise ValueError("invalid envelope domain")
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=b"qingluan/v1/" + label + b"\0" + aad
    ).derive(shared)


def seal(public: X25519PublicKey, body: bytes, aad: bytes, label: bytes) -> Envelope:
    """每次使用新的临时密钥、数据密钥和两个随机 nonce。"""
    ephemeral = X25519PrivateKey.generate()
    kek = _derive(ephemeral.exchange(public), label, aad)
    dek = AESGCM.generate_key(bit_length=256)
    wn = os.urandom(12)
    nonce = os.urandom(12)
    header = b"\x01" + ephemeral.public_key().public_bytes_raw() + wn
    wrapped = header + AESGCM(kek).encrypt(wn, dek, header + aad)
    return Envelope(nonce, AESGCM(dek).encrypt(nonce, body, aad), wrapped)


def unseal(private: X25519PrivateKey, envelope: Envelope, aad: bytes, label: bytes) -> bytes:
    """解封前核类型、固定头和长度，解封使用完整 AAD。"""
    if not isinstance(private, X25519PrivateKey):
        raise TypeError("private key required")
    nonce, cipher, wrapped = envelope
    if len(wrapped) != 93 or wrapped[:1] != b"\x01" or len(nonce) != 12 or len(cipher) < 16:
        raise ValueError("malformed envelope")
    peer = X25519PublicKey.from_public_bytes(wrapped[1:33])
    kek = _derive(private.exchange(peer), label, aad)
    dek = AESGCM(kek).decrypt(wrapped[33:45], wrapped[45:], wrapped[:45] + aad)
    return AESGCM(dek).decrypt(nonce, cipher, aad)
