"""单一邮箱和不可扩张的收件人信封。API 与 SMTP 出口共用规范化约束。"""

from __future__ import annotations

import re
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser

import idna

from app.channels.invocation import PolicyError
from app.core.sensitive_text import PHONE_IN_METADATA

BUCKET = "smtp-relay"
MAX_MIME = 256 * 1024
_LOCAL = re.compile(r"[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*")


def domain(value: str) -> str:
    """按 IDNA 2008 做完整标签比较，拒绝宽松映射、通配符与字面 IP。"""
    if not value or value != value.strip() or not value.isprintable():
        raise PolicyError()
    try:
        result = idna.encode(value.lower(), strict=True, std3_rules=True).decode("ascii")
    except idna.IDNAError:
        raise PolicyError() from None
    if "." not in result or result.endswith(".") or result.rsplit(".", 1)[1].isdigit():
        raise PolicyError()
    return result


def address(value: str, allowed: frozenset[str] | None = None) -> str:
    """受理时必须提供非空域集合。禁止展示名、地址列表、路由和参数。"""
    local, sep, name = value.partition("@")
    if not sep or len(local) > 64 or not _LOCAL.fullmatch(local) or PHONE_IN_METADATA.search(value):
        raise PolicyError()
    key = domain(name)
    if allowed is not None and key not in allowed:
        raise PolicyError()
    result = f"{local}@{key}"
    if len(result) > 254:
        raise PolicyError()
    return result


def validate(raw: bytes, recipient: str, sender: str) -> None:
    """以编码后的唯一 To 为准；从不从邮件头推导额外信封收件人。"""
    if not 0 < len(raw) <= MAX_MIME:
        raise PolicyError()
    message = BytesParser(policy=policy.SMTP).parsebytes(raw)
    available = [name.lower() for name in message]
    if (
        message.defects
        or sorted(available)
        != sorted(
            ("from", "to", "subject", "mime-version", "content-type", "content-transfer-encoding")
        )
        or message.get_content_type() != "text/plain"
        or message.is_multipart()
        or message["Content-Transfer-Encoding"] != "base64"
    ):
        raise PolicyError()
    for name, value in (("To", recipient), ("From", sender)):
        if str(message[name]) != value or address(value) != value:
            raise PolicyError()


def mime(recipient: str, sender: str, body: str) -> bytes:
    """不接收外部头或 MIME 结构。发送前校验编码大小与最终收件人。"""
    if not body or len(body) > MAX_MIME or not body.isprintable():
        raise PolicyError()
    doc = EmailMessage(policy=policy.SMTP)
    doc["From"] = address(sender)
    doc["To"] = address(recipient)
    doc["Subject"] = "业务通知"
    doc.set_content(body, subtype="plain", charset="utf-8", cte="base64")
    raw = doc.as_bytes()
    validate(raw, recipient, sender)
    return raw
