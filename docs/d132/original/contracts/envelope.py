"""D132 Two-Stage X25519 + HKDF-SHA256 + AES-256-GCM Envelope Sealing."""
import json
import os
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

def encode(a) -> bytes:
    return json.dumps(a, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")

def target_aad(x: dict) -> bytes:
    keys = (
        "app_id", "order_id", "leg_id", "channel", "provider_bucket_id",
        "recipient_ref", "policy_version", "owner_auth_generation", "enc_key_version", "key_id",
    )
    if x["aad_version"] != 1 or any(x[k] is None for k in keys):
        raise ValueError("incomplete AAD context")
    return encode([1, "channel_target_v1", *[str(x[k]) for k in keys]])

def derive(shared: bytes, label: bytes, aad: bytes) -> bytes:
    if label not in (b"host-ingress", b"channel-target"):
        raise ValueError("invalid domain label")
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"qingluan/v1/" + label + b"\0" + aad).derive(shared)

def seal(public: X25519PublicKey, body: bytes, aad: bytes, label: bytes) -> tuple[bytes, bytes, bytes]:
    one = X25519PrivateKey.generate()
    kek = derive(one.exchange(public), label, aad)
    dek = AESGCM.generate_key(bit_length=256)
    wn = os.urandom(12)
    pn = os.urandom(12)
    header = b"\x01" + one.public_key().public_bytes_raw() + wn
    wrapped = header + AESGCM(kek).encrypt(wn, dek, header + aad)
    return pn, AESGCM(dek).encrypt(pn, body, aad), wrapped

def unseal(private: X25519PrivateKey, envelope: tuple[bytes, bytes, bytes], aad: bytes, label: bytes) -> bytes:
    nonce, cipher, wrapped = envelope
    if not isinstance(private, X25519PrivateKey):
        raise TypeError("private key required")
    if len(wrapped) != 93 or wrapped[:1] != b"\x01" or len(nonce) != 12:
        raise ValueError("malformed wrapped DEK")
    kek = derive(private.exchange(X25519PublicKey.from_public_bytes(wrapped[1:33])), label, aad)
    dek = AESGCM(kek).decrypt(wrapped[33:45], wrapped[45:], wrapped[:45] + aad)
    return AESGCM(dek).decrypt(nonce, cipher, aad)
