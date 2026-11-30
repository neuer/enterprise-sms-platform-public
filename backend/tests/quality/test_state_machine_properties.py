from __future__ import annotations

import sys
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "deploy/scripts"))

from release_manager import (  # noqa: E402
    ALLOWED_TRANSITIONS,
    ReleaseError,
    ReleaseState,
    transition_release_state,
)


@pytest.mark.property
@given(
    expected=st.sampled_from(tuple(ReleaseState)),
    target=st.sampled_from(tuple(ReleaseState)),
)
@settings(max_examples=len(ReleaseState) ** 2, deadline=None)
def test_release_state_machine_accepts_exactly_declared_edges(
    expected: ReleaseState,
    target: ReleaseState,
) -> None:
    """任意状态对都必须与固定邻接表完全一致，禁止扩大终态或跳跃迁移。"""

    if target in ALLOWED_TRANSITIONS[expected]:
        assert transition_release_state(expected, target) == target
    else:
        with pytest.raises(ReleaseError, match="illegal release state transition"):
            transition_release_state(expected, target)
