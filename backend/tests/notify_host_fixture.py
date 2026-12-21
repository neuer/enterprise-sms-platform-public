"""独立宿主样本。签发、承诺、入站加密不调用 API 侧序列化与密码实现。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from jwt.api_jws import PyJWS


def packed(obj: object) -> bytes:
    # 向量仅含已规范化的 BMP 字符和 ASCII 键。扩展码元排序由规范化测试单独覆盖。
    return json.dumps(
        obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False
    ).encode()


def b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def tag() -> str:
    return os.urandom(16).hex().translate(str.maketrans("0123456789", "ghijklmnop"))


class Host:
    def __init__(self, actor: Any, path: Path, patch: pytest.MonkeyPatch) -> None:
        self.actor = actor
        self.signer = Ed25519PrivateKey.generate()
        self.key = os.urandom(32)
        self.aid = str(actor.app.app_id)
        self.index = f"{self.aid}:{actor.issuer}:local-v1"
        ingress = X25519PrivateKey.generate()
        self.pub = ingress.public_key()
        self.ring = path / "public"
        for name, value, key in (
            (
                "_PUBLIC_KEYS",
                packed(
                    {
                        self.index: base64.b64encode(
                            self.signer.public_key().public_bytes_raw()
                        ).decode()
                    }
                ),
                self.ring,
            ),
            ("_PRIVATE", base64.b64encode(ingress.private_bytes_raw()), path / "ingress"),
        ):
            key.touch(mode=0o600)
            key.write_bytes(value)
            patch.setattr("app.core.auth.host." + name, key)
        self.inner: dict[str, Any] = dict(
            targets=[{"recipient_ref": "duty", "channel_coords": {"wecom_app": "privatecoord"}}],
            variables={"who": "privatevariable"},
            initiator_id=None,
            binding_key=b64(self.key),
        )
        self.fields: dict[str, Any] = dict(
            iss=actor.issuer,
            aud="qingluan-v2",
            app_id=self.aid,
            principal_id=str(actor.principal_id),
            credential_id=str(actor.credential_id),
            intent_id=tag(),
            purpose="incident_notice",
            jti=tag(),
            iat=1000,
            exp=1900,
            plan_digest="a" * 64,
        )

    def bind(self, request: dict[str, Any], checksum: str) -> dict[str, object]:
        """按配置和受信受众重建独立计划向量。"""
        values = request["content_spec"]["variables"] | self.inner["variables"]
        rendered = "工单 " + values["code"] + " 通知 " + values["who"]

        def mac(label: str, value: object) -> str:
            return hmac.new(
                self.key, packed([1, "wecom_app." + label, self.aid, value]), hashlib.sha256
            ).hexdigest()

        person = self.inner["targets"][0]
        f = self.fields
        expires = (
            datetime.fromisoformat(request["expires_at"])
            .astimezone(UTC)
            .isoformat()
            .replace("+00:00", "Z")
        )
        plan: dict[str, object] = dict(
            v=1,
            aud=f["aud"],
            issuer=f["iss"],
            app_id=f["app_id"],
            principal_id=f["principal_id"],
            credential_id=f["credential_id"],
            owner_auth_generation=self.actor.generation,
            policy_id=str(self.actor.policy_id),
            policy_version=self.actor.policy_version,
            intent_id=f["intent_id"],
            purpose=f["purpose"],
            copilot=self.actor.initiator_required,
            initiator_id=self.inner["initiator_id"],
            category="notice",
            lane="bulk",
            mode="single",
            ordered_channels=["wecom_app"],
            allow_sms=False,
            max_sms_segments=0,
            expires_at=expires,
            otp_expires_at=None,
            incident_ref=None,
            fallback_if=None,
            recipients=[
                dict(
                    ref=person["recipient_ref"],
                    bindings=[
                        dict(
                            channel="wecom_app",
                            target_commitment=mac("target", person["channel_coords"]["wecom_app"]),
                            alias=None,
                            alias_version=None,
                            bucket="wecom-app-default",
                        )
                    ],
                )
            ],
            content=[
                dict(
                    channel="wecom_app",
                    kind="group_v2",
                    id="2",
                    version=1,
                    sign_id=None,
                    template_digest=checksum,
                    render_commitment=mac("render", [rendered, values]),
                )
            ],
        )
        assert len(plan) == 25
        f["plan_digest"] = hashlib.sha256(packed(plan)).hexdigest()
        return plan

    def payload(
        self, *, domain: bytes = b"host-ingress", aad_suffix: bytes = b""
    ) -> dict[str, Any]:
        f = self.fields
        aad = (
            packed([1, self.aid, f["principal_id"], f["intent_id"], f["jti"], f["purpose"]])
            + aad_suffix
        )
        ephemeral = X25519PrivateKey.generate()
        wrap, nonce, dek = os.urandom(12), os.urandom(12), os.urandom(32)
        kek = HKDF(hashes.SHA256(), 32, None, b"qingluan/v1/" + domain + b"\0" + aad).derive(
            ephemeral.exchange(self.pub)
        )
        header = b"\x01" + ephemeral.public_key().public_bytes_raw() + wrap
        sealed = dict(
            nonce=b64(nonce),
            ciphertext=b64(AESGCM(dek).encrypt(nonce, packed(self.inner), aad)),
            wrapped=b64(header + AESGCM(kek).encrypt(wrap, dek, header + aad)),
        )
        return dict(f, sealed=sealed)

    def sign(self, body: bytes | None = None, **headers: Any) -> str:
        return PyJWS().encode(
            body if body is not None else packed(self.payload()),
            self.signer,
            algorithm="EdDSA",
            headers=dict({"kid": "local-v1", "typ": "ql-intent+jwt"}, **headers),
        )

    def token(self) -> dict[str, str]:
        return dict(mode="host_intent_token", intent_token=self.sign())
