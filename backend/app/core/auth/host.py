"""宿主注册、签名与第一段信封。任何失败只暴露同一授权错误。"""

from __future__ import annotations

import base64
import hmac
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from jwt import PyJWTError
from jwt.api_jws import PyJWS
from pydantic import Field

from app.core.auth.notify import Subject, denied
from app.notify.envelope import HOST, Envelope, mounted_key, unseal
from app.notify.plan import decode, encode, require_mode
from app.services.notify.config import Name, Strict
from app.services.notify.contracts import NotifyPreview, NotifyTarget, Parameter, Reference
from app.settings import read_secret_file

_PUBLIC_KEYS = Path("/run/secrets/host_intent_verify_pubkeys")
_PRIVATE = Path("/run/secrets/api_host_ingress_private_key")


class _Header(Strict):
    alg: Literal["EdDSA"]
    typ: Literal["ql-intent+jwt"]
    kid: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")


class _Sealed(Strict):
    nonce: str = Field(min_length=16, max_length=16, repr=False)
    ciphertext: str = Field(min_length=23, max_length=5483, repr=False)
    wrapped: str = Field(min_length=124, max_length=124, repr=False)


class Signature(Strict):
    iss: str
    aud: Literal["qingluan-v2"]
    app_id: str
    principal_id: str
    credential_id: str
    intent_id: Reference
    purpose: Literal["incident_notice"]
    jti: Reference
    iat: int
    exp: int
    plan_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    sealed: _Sealed = Field(repr=False)

    def validate_time(self, now: datetime) -> None:
        """以持有授权锁后的数据库时钟裁决，不使用签发机或 API 时钟。"""
        if not (
            0 < self.exp - self.iat <= 900 and self.iat - 60 <= int(now.timestamp()) < self.exp
        ):
            raise denied()

    def deadline(self, expires: datetime) -> datetime:
        return min(datetime.fromtimestamp(self.exp, UTC), expires)


class _Inner(Strict):
    targets: list[NotifyTarget] = Field(min_length=1, max_length=20, repr=False)
    variables: dict[Name, Parameter] = Field(max_length=16, repr=False)
    initiator_id: str | None = Field(pattern=r"^[1-9][0-9]{0,18}$")
    binding_key: str = Field(min_length=43, max_length=43, repr=False)


@dataclass(frozen=True, slots=True, repr=False)
class Authority:
    issuer: str
    intent_id: str
    targets: list[NotifyTarget]
    injected: dict[str, str]
    initiator: int | None = None
    signature: Signature | None = None
    key: bytes | None = None

    def check_digest(self, value: str) -> None:
        if self.signature and not hmac.compare_digest(self.signature.plan_digest, value):
            raise denied()


def _unpack(part: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", part):
        raise ValueError("invalid base64url")
    raw = base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    if base64.urlsafe_b64encode(raw).rstrip(b"=") != part.encode():
        raise ValueError("invalid base64url")
    return raw


def _verify(actor: Subject, token: str) -> Signature:
    """先用已认证主体查预置的唯一验签公钥，再解析受信负载。"""
    if not actor.issuer or actor.issuer == "service_direct" or len(token) > 8192:
        raise denied()
    head, body, signature = token.split(".")
    if len(_unpack(signature)) != 64:
        raise denied()
    header = _Header.model_validate(decode(_unpack(head), 256))
    ring = decode(read_secret_file(_PUBLIC_KEYS).encode(), 65536)
    index = f"{actor.app.app_id}:{actor.issuer}:{header.kid}"
    if not isinstance(ring, dict) or not isinstance(ring.get(index), str):
        raise denied()
    public = Ed25519PublicKey.from_public_bytes(base64.b64decode(ring[index], validate=True))
    checked = PyJWS(algorithms=["EdDSA"]).decode_complete(token, public, algorithms=["EdDSA"])
    if checked["payload"] != _unpack(body):
        raise denied()
    claim = Signature.model_validate(decode(checked["payload"], 6144))
    if (claim.iss, claim.app_id, claim.principal_id, claim.credential_id) != (
        actor.issuer,
        str(actor.app.app_id),
        str(actor.principal_id),
        str(actor.credential_id),
    ):
        raise denied()
    return claim


def _open(actor: Subject, claim: Signature) -> Authority:
    sealed = claim.sealed
    body = unseal(
        X25519PrivateKey.from_private_bytes(mounted_key(_PRIVATE)),
        Envelope(_unpack(sealed.nonce), _unpack(sealed.ciphertext), _unpack(sealed.wrapped)),
        encode([1, claim.app_id, claim.principal_id, claim.intent_id, claim.jti, claim.purpose]),
        HOST,
    )
    inner = _Inner.model_validate(decode(body, 4096))
    key = _unpack(inner.binding_key)
    initiator = int(inner.initiator_id) if inner.initiator_id is not None else None
    if (
        actor.initiator_required != (initiator is not None)
        or initiator is not None
        and initiator >= 2**63
        or not any(key)
        or len(key) != 32
    ):
        raise denied()
    return Authority(
        claim.iss, claim.intent_id, inner.targets, inner.variables, initiator, claim, key
    )


def resolve(actor: Subject, data: NotifyPreview) -> Authority:
    """从注册身份裁定模式，所有受信注入都在模型输入之外完成。"""
    auth = data.auth_envelope
    try:
        require_mode(actor.kind, actor.initiator_required, auth.mode)
        if auth.mode == "service_direct":
            return Authority(auth.mode, auth.intent_id, auth.service_targets, {})
        if data.category != "notice":
            raise denied()
        authority = _open(actor, _verify(actor, auth.intent_token))
        if (
            authority.injected.keys() & data.variable_names()
            or len(authority.targets) != 1
            or any(
                set(t.channel_coords.model_dump(exclude_none=True))
                != set(data.strategy.ordered_channels)
                for t in authority.targets
            )
        ):
            raise denied()
        return authority
    except (ValueError, TypeError, InvalidTag, PyJWTError, OSError, OverflowError, RuntimeError):
        raise denied() from None
