"""通道调用的本地凭证。必须在 begin 事务成功退出后构造，不能序列化为队列参数。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import InitVar, dataclass, field
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Literal, NoReturn
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from app.notify.envelope import CHANNEL, Envelope, mounted_key, target_aad, unseal
from app.notify.plan import decode, digest, encode

_PRIVATE = Path("/run/secrets/channel_endpoint_private_key")
type ChannelName = Literal["wecom_app", "wecom_bot", "email", "webhook"]
type Outcome = Literal[
    "accepted_by_provider",
    "rejected_policy",
    "rejected_safe",
    "unknown_after_invoke",
    "aborted_pre_socket_stall",
]

_ISSUE = object()


class PolicyError(ValueError):
    """授权未满足或材料错误。异常消息必须独立于传入材料。"""


class Unconfirmed(Exception):
    """无法确认提供方结果，禁止另投或自动重发。"""


@dataclass(frozen=True, slots=True)
class OutcomeRecord:
    outcome: Outcome
    reason: str
    reference: str | None = None

    @property
    def detail(self) -> str:
        return digest([1, self.outcome, self.reason, self.reference])


UNKNOWN = OutcomeRecord("unknown_after_invoke", "RESULT_UNKNOWN")
DENIED = OutcomeRecord("rejected_policy", "POLICY_DENIED")
REJECTED = OutcomeRecord("rejected_safe", "PROVIDER_NOT_ACCEPTED")
STALLED = OutcomeRecord("aborted_pre_socket_stall", "LOCAL_STALL")


@dataclass(frozen=True, slots=True)
class Material:
    target: str = field(repr=False)
    rendered: str = field(repr=False)


def open_target(row: Mapping[str, object]) -> Material:
    """只用 worker 自己的私钥解封当前腿，核验版本和全部 AAD 字段。"""
    try:
        if (
            row.get("channel") not in ("wecom_app", "wecom_bot", "email", "webhook")
            or row.get("key_id") != "channel-v1"
            or type(row.get("enc_key_version")) is not int
            or row["enc_key_version"] != 1
        ):
            raise PolicyError()
        envelope = Envelope(
            *(
                _bytea(row[key])
                for key in ("target_nonce", "target_ciphertext", "wrapped_target_dek")
            )
        )
        key = X25519PrivateKey.from_private_bytes(mounted_key(_PRIVATE))
        plaintext = unseal(key, envelope, target_aad(row), CHANNEL)
        obj = decode(plaintext, 1048576)
        if (
            not isinstance(obj, dict)
            or set(obj) != {"version", "target", "rendered"}
            or type(obj["version"]) is not int
            or obj["version"] != 1
            or encode(obj) != plaintext
        ):
            raise PolicyError()
        for name in ("target", "rendered"):
            if not isinstance(obj[name], str) or not obj[name]:
                raise PolicyError()
        return Material(obj["target"], obj["rendered"])
    except (KeyError, TypeError, ValueError, InvalidTag, RuntimeError, OSError):
        raise PolicyError("invalid sealed target") from None


def _bytea(value: object) -> bytes:
    if not isinstance(value, bytes):
        raise PolicyError()
    return value


@dataclass(slots=True)
class Invocation:
    attempt_id: UUID
    channel: ChannelName
    bucket: str
    expires: float
    proof: InitVar[object]
    _spent: bool = field(default=False, init=False)
    _token_requested: bool = field(default=False, init=False)

    def __post_init__(self, proof: object) -> None:
        if proof is not _ISSUE:
            raise PolicyError("unconfirmed invocation")

    def __reduce__(self) -> NoReturn:
        raise TypeError("invocation is process-local")

    @classmethod
    def after_commit(
        cls,
        *,
        confirmed: bool,
        decision: str,
        attempt_id: UUID,
        channel: ChannelName,
        bucket: str,
        started: datetime,
        deadline: datetime,
        before_begin: float,
    ) -> Invocation:
        """以数据库时差换算本地单调时钟，保守扣除 begin 和 COMMIT 的全部往返时间。"""
        if (
            confirmed is not True
            or decision != "invoke"
            or started.tzinfo is None
            or deadline.tzinfo is None
            or not attempt_id.int
            or not bucket
            or channel not in ("wecom_app", "wecom_bot", "email", "webhook")
            or not 0 < before_begin <= monotonic()
        ):
            raise PolicyError("uncommitted invocation")
        return cls(
            attempt_id,
            channel,
            bucket,
            before_begin + min(10.0, (deadline - started).total_seconds()),
            _ISSUE,
        )

    def remaining(self) -> float:
        remain = self.expires - monotonic()
        if not 0 < remain <= 10.0:
            raise PolicyError("expired invocation")
        return remain

    def consume(self, channel: ChannelName, *, token: bool = False) -> None:
        """一个授权只允许一次投递。企微令牌申请不允许重复或发生在投递之后。"""
        self.remaining()
        if channel != self.channel or self._spent:
            raise PolicyError("invalid invoke scope")
        if token:
            if channel != "wecom_app" or self._token_requested:
                raise PolicyError("token request refused")
            self._token_requested = True
        else:
            self._spent = True
