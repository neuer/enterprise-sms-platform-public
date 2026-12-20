
from app.services.billing_preview import QuotaSummary, build_billing_preview


def test_preview_uses_final_notice_content_and_returns_server_segment_parts() -> None:
    preview = build_billing_preview(
        category="notice",
        content="通" * 150,
        sign_name=None,
        accepted_count=10,
        notice_threshold=100,
    )
    assert preview.est_segments == 3
    assert preview.quota_cost == 30
    assert sum(item.used for item in preview.segment_parts) == 150
    assert [item.capacity for item in preview.segment_parts] == [67, 67, 67]


def test_preview_length_and_parts_include_sign_name() -> None:
    preview = build_billing_preview(
        category="notice",
        content="通" * 67,
        sign_name="【平台】",
        accepted_count=1,
        notice_threshold=100,
    )
    assert preview.final_length == 71
    assert preview.est_segments == 2
    assert sum(item.used for item in preview.segment_parts) == 71


def test_preview_final_content_assembles_sign_and_body_without_suffix() -> None:
    preview = build_billing_preview(
        category="notice",
        content="维护通知",
        sign_name="【平台】",
        accepted_count=3,
        notice_threshold=100,
    )
    assert preview.final_content == "【平台】维护通知"
    assert preview.final_length == len("【平台】维护通知")


def test_preview_enforces_approval_for_small_notice_at_threshold() -> None:
    preview = build_billing_preview(
        category="notice",
        content="维护通知",
        sign_name=None,
        accepted_count=1,
        notice_threshold=1,
    )
    assert preview.approval_required is True


def test_preview_passes_through_quota_summary() -> None:
    quota = QuotaSummary(used=3412, limit=20000, remaining=16588)
    preview = build_billing_preview(
        category="notice",
        content="通知",
        sign_name=None,
        accepted_count=1,
        notice_threshold=100,
        quota=quota,
    )
    assert preview.quota == quota
    degraded = build_billing_preview(
        category="notice",
        content="通知",
        sign_name=None,
        accepted_count=1,
        notice_threshold=100,
    )
    assert degraded.quota is None
