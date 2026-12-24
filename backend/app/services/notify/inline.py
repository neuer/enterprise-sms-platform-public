"""受限文本、换行和精确白名单链接。解析、扫描与渲染不能扩展成通用 Markdown。"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.channels.mail import domain
from app.core.sensitive_text import PHONE_IN_METADATA
from app.services.notify.contracts import NotifyInline, invalid
from app.services.sensitive import SensitiveWordMatcher

_LINK = re.compile(
    r"\[([^\[\]()\n]{1,80})\]\((https://([a-z0-9.-]{1,253})(?:/[a-zA-Z0-9_-]{1,64}){0,8}/?)\)"
)
_SPECIAL = re.compile(r"[<>{}\[\]()\\`*~#|%$@&]|\!\[|(?:^|\s)[+-]\s")
_URL = re.compile(
    r"(?i)(?:[a-z][a-z0-9+.-]{1,30}:|//|www\.|[a-z0-9][a-z0-9-]*\.[a-z]{2,}\b|(?:\d{1,3}\.){3}\d{1,3})"
)
_PII = re.compile(r"(?i)(?:[0-9]{4,}|ql2_?(?:agt|svc)_?|bearer\s+|@|身份证|验证码|口令|密码)")


@dataclass(frozen=True, slots=True, repr=False)
class Node:
    kind: Literal["text", "line", "link"]
    value: str = ""
    href: str = ""


def _plain(value: str) -> None:
    if not value.isprintable() or _SPECIAL.search(value) or _URL.search(value):
        raise invalid()


def _parse(value: str, allowed: frozenset[str]) -> list[Node]:
    """只有链接包含标签和目标。嵌套、裸链及其它语法一律拒绝。"""
    result = []
    for number, line in enumerate(value.split("\n")):
        if number:
            result.append(Node("line"))
        cursor = 0
        for token in _LINK.finditer(line):
            if token.start() > cursor:
                value_part = line[cursor : token.start()]
                _plain(value_part)
                if value_part.endswith("!"):
                    raise invalid()
                result.append(Node("text", value_part))
            label, url, host = token.groups()
            _plain(label)
            if not label.strip() or host not in allowed or domain(host) != host:
                raise invalid()
            result.append(Node("link", label, url))
            cursor = token.end()
        if cursor < len(line):
            _plain(line[cursor:])
            result.append(Node("text", line[cursor:]))
        if len(result) > 64:
            raise invalid()
    if not result or not any(n.value.strip() for n in result):
        raise invalid()
    return result


def _fold(value: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


def render(spec: NotifyInline, allowed: frozenset[str], words: list[str]) -> str:
    """先逐节点，再跨标题、链接标签、换行及最终正文检查敏感词与个人信息。"""
    subject = spec.subject
    source = spec.inline_markdown
    for value in (source, subject):
        if any(
            c != "\n"
            and (
                not c.isprintable()
                or (unicodedata.normalize("NFKC", c) != c and c not in "，。！？；：")
            )
            for c in value
        ):
            raise invalid()
    if subject:
        _plain(subject)
    nodes = _parse(source, allowed)
    matcher = SensitiveWordMatcher([_fold(w) for w in words])

    def scan(value: str) -> None:
        compact = _fold(value)
        if (
            matcher.hits(compact)
            or _PII.search(value)
            or _PII.search(compact)
            or PHONE_IN_METADATA.search(compact)
        ):
            raise invalid()

    pieces = [subject] + [n.value for n in nodes]
    visible = "".join(pieces)
    _plain(visible)
    _plain("".join(visible.split()))
    assembled = []
    for n in nodes:
        scan(n.value)
        if n.kind == "line":
            assembled.append("\n")
        elif n.kind == "link":
            scan(n.href)
            assembled.append(n.value + " " + n.href + " ")
        else:
            assembled.append(n.value)
    output = (subject + " " if subject else "") + "".join(assembled)
    scan(visible)
    scan(output)
    if len(output.encode()) > 8192:
        raise invalid()
    return output


async def approved(db: AsyncConnection, spec: NotifyInline, allowed: frozenset[str]) -> str:
    """使用当前数据库受限词表。词表不可读时不予签发计划。"""
    words = list((await db.execute(text("SELECT word FROM sensitive_word"))).scalars())
    try:
        return render(spec, allowed, words)
    except ValueError:
        raise invalid() from None
