"""万级频控主体解析必须是块级 SQL，且同一号码只解析一次。"""

from __future__ import annotations

from uuid import uuid4

import pytest

from app.services.usage_ledger import (
    FrequencyDecisionItem,
    UsageReservationConflict,
)
from app.services.usage_ledger.frequency_subjects import (
    _ensure_frequency_subject,
    _ensure_frequency_subjects_many,
)
from tests.support.frequency_sql import (
    RecordingConnection,
    decision_item,
    digest,
)


@pytest.mark.asyncio
async def test_new_subjects_use_bounded_sql_and_do_not_call_per_number_ensure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ensure_calls = {"count": 0}
    original = _ensure_frequency_subject

    async def wrapped(connection: object, item: FrequencyDecisionItem):
        ensure_calls["count"] += 1
        return await original(connection, item)

    monkeypatch.setattr(
        "app.services.usage_ledger.frequency_subjects._ensure_frequency_subject", wrapped
    )

    small = [decision_item(f"new-{index}") for index in range(20)]
    large = [decision_item(f"new-{index}") for index in range(80)]
    small_connection = RecordingConnection()
    large_connection = RecordingConnection()

    small_resolved, small_merged = await _ensure_frequency_subjects_many(
        small_connection, small
    )
    large_resolved, large_merged = await _ensure_frequency_subjects_many(
        large_connection, large
    )

    assert ensure_calls["count"] == 0
    assert small_merged == ()
    assert large_merged == ()
    assert len(small_resolved) == 20
    assert len(large_resolved) == 80
    assert [item.phone_hmac for item in small_resolved] == [item.phone_hmac for item in small]
    assert len(small_connection.statements) == len(large_connection.statements)
    assert len(small_connection.statements) <= 6
    assert all(
        item.subject_id in small_connection.subjects for item in small_resolved
    )


@pytest.mark.asyncio
async def test_existing_subjects_are_reused_with_one_alias_lookup_chunk() -> None:
    items = [decision_item(f"old-{index}", versions=2) for index in range(40)]
    connection = RecordingConnection()
    for item in items:
        subject_id = uuid4()
        connection.subjects[subject_id] = item.hmac_aliases[1]
        for alias in item.hmac_aliases.values():
            connection.aliases[alias] = subject_id

    resolved, merged = await _ensure_frequency_subjects_many(connection, items)

    assert merged == ()
    assert len(resolved) == 40
    assert {item.subject_id for item in resolved} == set(connection.subjects)
    assert sum("FROM usage_frequency_alias" in sql for sql in connection.statements) == 2
    assert sum("FROM usage_frequency_subject" in sql for sql in connection.statements) == 1
    assert not any("INSERT INTO usage_frequency_alias" in sql for sql in connection.statements)
    assert len(connection.statements) <= 6


@pytest.mark.asyncio
async def test_alias_conflict_fail_closed_when_bind_loses_the_race() -> None:
    item = decision_item("race")
    connection = RecordingConnection()
    winner = uuid4()
    connection.subjects[winner] = digest("other")
    connection.aliases[item.phone_hmac] = winner

    class RacingConnection(RecordingConnection):
        async def execute(self, statement: object, parameters: dict[str, object] | None = None):
            sql = str(statement)
            if "INSERT INTO usage_frequency_subject" in sql:
                result = await super().execute(statement, parameters)
                # 并发请求已把同一 HMAC 绑到另一个主体。
                self.aliases[item.phone_hmac] = winner
                return result
            return await super().execute(statement, parameters)

    racing = RacingConnection()
    with pytest.raises(UsageReservationConflict, match="alias write conflict"):
        await _ensure_frequency_subjects_many(racing, [item])


@pytest.mark.asyncio
async def test_mixed_aliases_insert_only_missing_digests_and_keep_duplicate_order() -> None:
    old, rotated, fresh = [decision_item(name, versions=2) for name in ("old", "rotation", "new")]
    connection = RecordingConnection()
    for item in (old, rotated):
        sid = uuid4()
        connection.subjects[sid] = item.hmac_aliases[1]
        connection.aliases[item.hmac_aliases[1]] = sid
    connection.aliases[old.phone_hmac] = connection.aliases[old.hmac_aliases[1]]
    batch = [old, rotated, fresh, rotated]
    resolved, merged = await _ensure_frequency_subjects_many(connection, batch)
    assert not merged
    assert [item.phone_hmac for item in resolved] == [item.phone_hmac for item in batch]
    assert resolved[1].subject_id == resolved[3].subject_id
    assert connection.bound == [rotated.phone_hmac, *fresh.hmac_aliases.values()]


@pytest.mark.asyncio
async def test_missing_rotated_alias_is_not_accepted_as_a_complete_binding() -> None:
    """仍能找到旧摘要也不能把缺少新版本的主体视作完整。"""
    item = decision_item("partial", versions=2)

    class IncompleteConnection(RecordingConnection):
        async def execute(self, statement: object, parameters: dict[str, object] | None = None):
            result = await super().execute(statement, parameters)
            if "INSERT INTO usage_frequency_alias" in str(statement):
                self.aliases.pop(item.phone_hmac)
            return result

    connection = IncompleteConnection()
    old_id = uuid4()
    connection.subjects[old_id] = item.hmac_aliases[1]
    connection.aliases[item.hmac_aliases[1]] = old_id
    with pytest.raises(UsageReservationConflict, match="alias write conflict"):
        await _ensure_frequency_subjects_many(connection, [item])


@pytest.mark.asyncio
async def test_multi_version_aliases_of_one_number_resolve_to_one_subject() -> None:
    item = decision_item("rotate", versions=3)
    connection = RecordingConnection()
    resolved, merged = await _ensure_frequency_subjects_many(connection, [item])
    assert merged == ()
    assert len(resolved) == 1
    assert resolved[0].subject_id in connection.subjects
    assert set(connection.aliases) == set(item.hmac_aliases.values())
    assert len(set(connection.aliases.values())) == 1
