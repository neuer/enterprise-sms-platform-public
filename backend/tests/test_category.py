from __future__ import annotations

import pytest

from app.services.category import (
    CategoryNotAllowed,
    policy_for_category,
    queue_for_category,
    require_send_category,
)


def test_queue_for_category_routes_market_to_bulk() -> None:
    assert queue_for_category("market") == "bulk"
    assert queue_for_category("notice") == "realtime"
    assert queue_for_category("verify") == "realtime"


@pytest.mark.parametrize("category", ["market", "unknown", ""])
def test_retired_categories_are_denied_even_with_legacy_authorization(category: str) -> None:
    with pytest.raises(ValueError, match="仅支持"):
        policy_for_category(category, {category})


def test_web_only_allows_notice_and_api_keeps_verify() -> None:
    require_send_category("notice", channel="web")
    require_send_category("verify", channel="api")
    with pytest.raises(CategoryNotAllowed):
        require_send_category("verify", channel="web")
