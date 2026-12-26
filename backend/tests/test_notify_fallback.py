"""备用短信只有一个可以激活的组合。"""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.notify.release import disabled_flags
from app.services.notify.contracts import NotifySend
from app.services.notify.fallback import enabled, proven
from tests.support.notify_channel import configure_fallback
from tests.support.notify_request import mixed, payload


@pytest.mark.parametrize(
    "status",
    [
        "rejected_safe",
        "delivered",
        "accepted_by_provider",
        "failed",
        "expired",
        "unknown_pending",
        "unknown_terminal",
        "cancelled",
        "rejected_policy",
        "executing",
        "ready",
    ],
)
@pytest.mark.parametrize(
    "counts", [(1, 0, 1), (0, 0, 0), (2, 0, 1), (1, 1, 1), (1, 0, 0), (2, 0, 2)]
)
def test_paid_requires_unique_definitive_refusal(status, counts):
    assert proven(status, started=counts[0], open_count=counts[1], refused=counts[2]) is (
        status == "rejected_safe" and counts == (1, 0, 1)
    )


def test_paid_always_bound_to_one_mock_application():
    cfg = SimpleNamespace()
    configure_fallback(cfg, 7)
    assert enabled(cfg, 7) and not enabled(cfg, 8)
    for k, v in [
        ("is_production", True),
        ("channel_mock", False),
        ("vendor_mock", False),
        ("notify_fallback_app_id", None),
        ("notify_approved_flags", frozenset()),
    ]:
        configure_fallback(cfg, 7)
        setattr(cfg, k, v)
        assert not enabled(cfg, 7)
    for k in disabled_flags():
        configure_fallback(cfg, 7)
        cfg.notify_flags[k] = not cfg.notify_flags[k]
        assert not enabled(cfg, 7)
    for k in ["inline", "parallel"]:
        configure_fallback(cfg, 7)
        cfg.notify_flags[k] = True
        cfg.notify_approved_flags |= {k}
        assert not enabled(cfg, 7)


def test_single_target_strategy_cannot_be_widened():
    part = payload()["content_spec"]
    part["template_kind"] = "sms_v1"
    request = mixed(part, "19" + "9" * 9)
    NotifySend.model_validate(request)
    for changes in [
        dict(ordered_channels=["sms", "wecom_app"]),
        dict(ordered_channels=["sms"]),
        dict(allow_sms=False),
        dict(max_sms_segments=0),
        dict(fallback_if="timeout"),
        dict(ordered_channels=["wecom_app", "webhook", "sms"]),
    ]:
        with pytest.raises(ValidationError):
            NotifySend.model_validate({**request, "strategy": {**request["strategy"], **changes}})
    targets = request["auth_envelope"]["service_targets"]
    targets.append({**targets[0], "recipient_ref": "secondary"})
    with pytest.raises(ValidationError):
        NotifySend.model_validate(request)
