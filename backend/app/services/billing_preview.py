"""Web 发送最终内容与计费分段预览。"""

from __future__ import annotations

from dataclasses import dataclass

from app.services.approval import requires_approval
from app.services.billing import calculate_quota_cost, calculate_segments, segment_capacity
from app.services.pipeline import prepare_content


@dataclass(frozen=True, slots=True)
class SegmentPart:
    used: int
    capacity: int
    partial: bool


@dataclass(frozen=True, slots=True)
class QuotaSummary:
    """部门日配额只读摘要；limit=0 表示不限，此时 remaining 为 None。"""

    used: int
    limit: int
    remaining: int | None


@dataclass(frozen=True, slots=True)
class BillingPreview:
    final_length: int
    est_segments: int
    quota_cost: int
    segment_parts: list[SegmentPart]
    next_segment_at: int
    approval_required: bool
    final_content: str
    quota: QuotaSummary | None = None


def build_billing_preview(
    *,
    category: str,
    content: str,
    sign_name: str | None,
    accepted_count: int,
    verify_otp_mask: bool = True,
    notice_threshold: int,
    quota: QuotaSummary | None = None,
) -> BillingPreview:
    """预览通知的签名、计费和审批。配额投影不可用时仅省略只读摘要。"""

    prepared = prepare_content(
        category=category,
        channel="web",
        rendered_content=content,
        sign_name=sign_name,
        verify_otp_mask=verify_otp_mask,
    )
    final_content = f"{sign_name or ''}{prepared.send_content}"
    length = len(final_content)
    segments = calculate_segments(final_content)
    capacity = segment_capacity(segments)
    remaining = length
    parts: list[SegmentPart] = []
    for _ in range(segments):
        used = min(capacity, remaining)
        parts.append(SegmentPart(used, capacity, used < capacity))
        remaining -= used
    next_boundary = segments * capacity + 1
    approval_required = requires_approval(
        "web", category, accepted_count, notice_threshold=notice_threshold
    )
    return BillingPreview(
        final_length=length,
        est_segments=segments,
        quota_cost=calculate_quota_cost(
            final_content,
            recipient_count=accepted_count,
        ),
        segment_parts=parts,
        next_segment_at=max(1, next_boundary - length),
        approval_required=approval_required,
        final_content=final_content,
        quota=quota,
    )
