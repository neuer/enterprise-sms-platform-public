from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.services.housekeeping import (
    CLEANUP_TABLES,
    CleanupCounts,
    CleanupCursor,
    CleanupPage,
    HousekeepingService,
    LifecyclePolicy,
)

CUTOFF = datetime(2026, 1, 1, tzinfo=UTC)


class FakeRepository:
    def __init__(self) -> None:
        self.pages: list[tuple[str, datetime, CleanupCursor | None, int]] = []

    async def policy(self) -> LifecyclePolicy:
        return LifecyclePolicy(90, 90, 30)

    async def cleanup_page(
        self,
        table: str,
        policy: LifecyclePolicy,
        *,
        cutoff: datetime,
        cursor: CleanupCursor | None,
        limit: int,
    ) -> CleanupPage:
        self.pages.append((table, cutoff, cursor, limit))
        return CleanupPage(0, cursor)


@pytest.mark.asyncio
async def test_housekeeping_round_robin_uses_fixed_cutoff_keyset_and_round_budget() -> None:
    class Repository(FakeRepository):
        async def cleanup_page(
            self,
            table: str,
            policy: LifecyclePolicy,
            *,
            cutoff: datetime,
            cursor: CleanupCursor | None,
            limit: int,
        ) -> CleanupPage:
            await super().cleanup_page(table, policy, cutoff=cutoff, cursor=cursor, limit=limit)
            last_id = int(cursor[0]) if cursor else 0  # type: ignore[call-overload]
            return CleanupPage(limit, (last_id + limit,), CleanupCounts(raw=limit))

    repository = Repository()
    result = await HousekeepingService(
        repository,
        batch_size=7,
        max_pages=20,
    ).run(cutoff=CUTOFF)
    assert result.total == 20 * 7
    table_count = len(CLEANUP_TABLES)
    assert len({table for table, *_ in repository.pages[:table_count]}) == table_count
    assert all(cutoff == CUTOFF and limit == 7 for _, cutoff, _, limit in repository.pages)
    assert repository.pages[table_count][2] == (7,)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("child", "parent"),
    [
        ("callbacks", "callback_events"),
        ("usage_frequency", "usage"),
        ("usage_frequency", "usage_alias"),
        ("usage_frequency", "usage_subject"),
        ("usage_quota", "usage"),
        ("usage_alias", "usage_subject"),
    ],
)
async def test_housekeeping_revisits_parent_after_multiple_child_pages(
    child: str, parent: str
) -> None:
    class Repository(FakeRepository):
        children = 5
        parent_exists = True
        child_sizes: list[int]
        parent_attempts = 0

        def __init__(self) -> None:
            super().__init__()
            self.child_sizes = []

        async def cleanup_page(
            self, table: str, policy: LifecyclePolicy, **kwargs: object
        ) -> CleanupPage:
            limit = int(kwargs["limit"])  # type: ignore[call-overload]
            if table == child and self.children:
                affected = min(limit, self.children)
                self.children -= affected
                self.child_sizes.append(affected)
                return CleanupPage(affected, (5 - self.children,))
            if table == parent:
                self.parent_attempts += 1
                if not self.children and self.parent_exists:
                    self.parent_exists = False
                    return CleanupPage(1, (1,))
            return CleanupPage(0, None)

    repository = Repository()
    result = await HousekeepingService(repository, batch_size=2).run(
        cutoff=CUTOFF
    )
    assert repository.child_sizes == [2, 2, 1]
    assert repository.parent_attempts >= 2
    assert not repository.parent_exists
    assert not result.has_more
