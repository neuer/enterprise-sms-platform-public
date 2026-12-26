"""批量频控的别名建数与 SQL 调用记录。"""

from __future__ import annotations

import hashlib
from uuid import UUID

from app.services.usage_ledger import (
    FrequencyDecisionItem,
)


def digest(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


def decision_item(label: str, *, versions: int = 1) -> FrequencyDecisionItem:
    aliases = {version: digest(f"{label}:{version}") for version in range(1, versions + 1)}
    return FrequencyDecisionItem(aliases[versions], aliases)


class _Result:
    def __init__(self, rows: list[dict[str, object]] | None = None) -> None:
        self._rows = rows or []

    def mappings(self) -> list[dict[str, object]]:
        return self._rows


class RecordingConnection:
    def __init__(self) -> None:
        self.statements: list[str] = []
        self.aliases: dict[str, UUID] = {}
        self.subjects: dict[UUID, str] = {}
        self.bound: list[str] = []

    async def execute(
        self, statement: object, parameters: dict[str, object] | None = None
    ) -> _Result:
        sql = str(statement)
        self.statements.append(sql)
        params = parameters or {}
        if "FROM usage_frequency_alias" in sql and "SELECT phone_hmac" in sql:
            wanted = set(params["digests"])
            return _Result(
                [
                    {"phone_hmac": hmac, "subject_id": subject_id}
                    for hmac, subject_id in self.aliases.items()
                    if hmac in wanted
                ]
            )
        if "FROM usage_frequency_subject" in sql and "SELECT id,projection_hmac" in sql:
            wanted = set(params["subject_ids"])
            return _Result(
                [
                    {"id": subject_id, "projection_hmac": hmac}
                    for subject_id, hmac in self.subjects.items()
                    if subject_id in wanted
                ]
            )
        if "INSERT INTO usage_frequency_subject" in sql:
            self.subjects.update(zip(params["ids"], params["digests"], strict=True))
            return _Result()
        if "INSERT INTO usage_frequency_alias" in sql:
            for subject, _version, hmac in zip(
                params["subject_ids"], params["versions"], params["digests"], strict=True
            ):
                self.bound.append(hmac)
                self.aliases.setdefault(hmac, subject)
            return _Result()
        raise AssertionError(f"unexpected SQL: {sql}")
