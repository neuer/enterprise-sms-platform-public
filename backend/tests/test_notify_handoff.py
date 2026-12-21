"""双单元发布计划。B1 到 B3 的失败不能让旧单头 API 再接管新库。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy/scripts"))
from compatible_rolling import DARK_CONSUMERS, UNIT_B_STEPS, complete_foundation  # noqa: E402
from release_contract import NOTIFY, PRE_NOTIFY, ReleaseError, require_rolling_pair  # noqa: E402
from release_manager import services_for  # noqa: E402


@pytest.mark.parametrize("stage", UNIT_B_STEPS)
@pytest.mark.parametrize("after", [False, True])
def test_forward_recovery_for_each_persisted_operation(stage: str, after: bool) -> None:
    head = PRE_NOTIFY
    journal: dict[str, str] = {}
    invoked = []
    interrupted = False

    def save(state: dict[str, str]) -> None:
        journal.clear()
        journal.update(state)

    def invoke(name: str) -> None:
        nonlocal interrupted, head
        if stage == name and not interrupted and not after:
            interrupted = True
            raise OSError
        invoked.append(name)
        if name == "migrate":
            assert head == PRE_NOTIFY
            head = NOTIFY
        if name in DARK_CONSUMERS:
            assert head == NOTIFY and "verify" in invoked
        if stage == name and not interrupted:
            interrupted = True
            raise OSError

    def run() -> None:
        complete_foundation(dict(journal), revision=lambda: head, invoke=invoke, save=save)

    with pytest.raises(OSError):
        run()
    assert journal["inflight"] == stage
    run()
    assert journal == {"last": "worker-channel"}
    assert invoked.count("migrate") == 1 and invoked[-1] == "verify"
    assert list(dict.fromkeys(s for s in invoked if s in DARK_CONSUMERS)) == list(DARK_CONSUMERS)
    assert not {"web", "api", "release-stop", "downgrade"}.intersection(invoked)


def test_only_supported_revision_transition() -> None:
    data = {"postgres": "db", "redis": "R", "web": "W"}
    old = {"schema_revision": PRE_NOTIFY, "images": {**data, "api": "v1"}}
    new = {
        "schema_revision": NOTIFY,
        "images": {**data, "api": "dual"},
        "migration_revisions": [PRE_NOTIFY, NOTIFY],
    }
    ok = {"rollback_compatible": True}
    require_rolling_pair(old, new, ok)
    with pytest.raises(ReleaseError):
        require_rolling_pair(new, {**old, "migration_revisions": [NOTIFY, PRE_NOTIFY]}, ok)
    with pytest.raises(ReleaseError):
        require_rolling_pair(old, {**new, "migration_revisions": [PRE_NOTIFY]}, ok)
    assert set(services_for(NOTIFY)) - set(services_for(PRE_NOTIFY)) == {"worker-channel"}


@pytest.mark.parametrize(
    "state,head",
    [
        ({}, NOTIFY),
        ({"inflight": "verify"}, PRE_NOTIFY),
        ({"last": "migrate"}, PRE_NOTIFY),
        ({"last": "beat", "inflight": "worker-report"}, NOTIFY),
        ({"unknown": "x"}, PRE_NOTIFY),
        ({"last": "roles"}, "other"),
    ],
)
def test_refuse_unproven_recovery(state: dict[str, str], head: str) -> None:
    with pytest.raises(ReleaseError):
        complete_foundation(
            state,
            revision=lambda: head,
            invoke=lambda _: pytest.fail(),
            save=lambda _: pytest.fail(),
        )


@pytest.mark.parametrize("head,check", [(PRE_NOTIFY, "migrate"), (NOTIFY, "verify")])
def test_stop_if_no_migration_or_bad_catalog(head: str, check: str) -> None:
    called = []

    def invoke(name: str) -> None:
        called.append(name)
        if name == "verify":
            raise ReleaseError()

    with pytest.raises(ReleaseError):
        complete_foundation(
            {"last": "migrate"} if head == NOTIFY else {},
            revision=lambda: head,
            invoke=invoke,
            save=lambda _: None,
        )
    assert called[-1] == check
    assert not set(called).intersection(DARK_CONSUMERS)


@pytest.mark.parametrize("operation", ["release-unit-b", "rolling-api-next", "release-unit-c"])
def test_lifecycle_lock_accepts_only_registered_steps(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    import run_with_lifecycle_lock as lock

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "test",
            "--runtime-root",
            "/tmp/example",
            "--wrapper",
            "/local/sms-compose",
            "--operation",
            operation,
            "--",
            "roles",
        ],
    )
    if operation == "release-unit-c":
        with pytest.raises(SystemExit):
            lock._parse_run_args()
    else:
        parsed = lock._parse_run_args()
        assert parsed.operation == operation and parsed.arguments[-1] == "roles"
