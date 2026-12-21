"""非秘密的部署许可表。别名与实际端点分开，变更端点后旧密文不能重定向。"""

from __future__ import annotations

import re
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from app.channels.invocation import PolicyError
from app.channels.mail import domain
from app.core.sensitive_text import PHONE_IN_METADATA
from app.notify.plan import decode, digest
from app.settings import Settings

_PATH = re.compile(r"/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*")


class Endpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)
    app_id: int = Field(ge=1, le=9007199254740991)
    channel: Literal["webhook", "wecom_bot"]
    alias_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,31}$")
    alias_version: int = Field(ge=1, le=2147483647)
    account: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$", repr=False)
    host: str = Field(default="", max_length=253, repr=False)
    prefix: str = Field(default="", max_length=128, repr=False)
    path: str = Field(default="", max_length=256, repr=False)

    @model_validator(mode="after")
    def approved(self) -> Self:
        if any(
            PHONE_IN_METADATA.search(v)
            for v in (self.alias_id, self.account, self.host, self.prefix, self.path)
        ):
            raise ValueError("sensitive config")
        if self.channel == "wecom_bot":
            if self.host or self.prefix or self.path:
                raise ValueError("unexpected endpoint")
        elif (
            domain(self.host) != self.host
            or self.host in ("qyapi.weixin.qq.com",)
            or not _PATH.fullmatch(self.prefix)
            or not _PATH.fullmatch(self.path)
            or (self.path != self.prefix and not self.path.startswith(self.prefix + "/"))
        ):
            raise ValueError("path not approved")
        return self

    @property
    def binding(self) -> str:
        return digest(self.model_dump(mode="json"))


_ADAPTER: TypeAdapter[list[Endpoint]] = TypeAdapter(
    Annotated[list[Endpoint], Field(max_length=256)]
)


def registry(settings: Settings) -> list[Endpoint]:
    """同一服务的所有别名共用一个账号。禁止用多个账号拆分同一路径的节拍。"""
    try:
        rows = _ADAPTER.validate_python(decode(settings.notify_channel_targets.encode(), 32768))
        keys = {(v.app_id, v.channel, v.alias_id) for v in rows}
        if len(keys) != len(rows):
            raise PolicyError()
        providers: dict[tuple[str, str], str] = {}
        for row in rows:
            if row.channel != "webhook":
                continue
            for path in (row.prefix, row.path):
                key = (row.host, path)
                if providers.setdefault(key, row.account) != row.account:
                    raise PolicyError()
        return rows
    except (ValueError, TypeError, UnicodeError):
        raise PolicyError("invalid channel registry") from None


def match(
    settings: Settings,
    aid: int,
    channel: str,
    *,
    alias: str | None = None,
    binding: str | None = None,
) -> Endpoint:
    """入站只接受别名，调用前只接受已封存的部署绑定摘要。"""
    rows = [
        r
        for r in registry(settings)
        if r.channel == channel
        and r.app_id == aid
        and (
            alias is not None
            and r.alias_id == alias
            or binding is not None
            and r.binding == binding
        )
    ]
    if len(rows) != 1 or (alias is None) == (binding is None):
        raise PolicyError("not registered")
    return rows[0]
