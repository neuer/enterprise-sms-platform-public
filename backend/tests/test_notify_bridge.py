"""内部桥接作用域与稳定的账本请求键。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from uuid import UUID, uuid4

import pytest

from app.notify.bridge import Bridge
from app.services.idempotency import IdempotencyScope, usage_request_key


@pytest.mark.parametrize(
    "scope", ["", "01", "0", "-1", "１２", "x", "1.0", "1:1", "9223372036854775808"]
)
def test_only_positive_canonical_app_id(scope: str) -> None:
    with pytest.raises(ValueError):
        IdempotencyScope("notify_bridge", scope)


def test_biz_and_scope_are_bound() -> None:
    ref = Bridge(uuid4(), 1, uuid4(), 2, UUID("0123456789abcdef" * 2))
    assert ref.biz == "abcdefghijklmnop" * 2
    day = date(2026, 12, 21)
    actual = ref.usage_key(2, day)
    assert actual == usage_request_key(IdempotencyScope("notify_bridge", "2"), ref.biz, "20261221")
    assert actual != ref.usage_key(2, day + timedelta(days=1))
    assert actual != ref.usage_key(3, day)
    assert actual != usage_request_key(IdempotencyScope("app", "2"), ref.biz, "20261221")
    assert actual == replace(ref, epoch=4, lease=uuid4()).usage_key(2, day)


@pytest.mark.parametrize(
    "kw",
    [
        {"leg": str(uuid4())},
        {"lease": UUID(int=0)},
        {"hold": None},
        {"epoch": False},
        {"generation": True},
        {"epoch": 0},
        {"generation": 2**31},
    ],
)
def test_no_degenerate_identity(kw: dict[str, object]) -> None:
    ref = Bridge(uuid4(), 1, uuid4(), 2, uuid4())
    with pytest.raises(ValueError):
        replace(ref, **kw)
