"""消息类别策略矩阵的唯一实现。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from zoneinfo import ZoneInfo

Category = Literal["verify", "notice"]
SEND_CATEGORIES = frozenset({"verify", "notice"})
QueueName = Literal["realtime", "bulk"]
SHANGHAI = ZoneInfo("Asia/Shanghai")


class CategoryNotAllowed(PermissionError):
    """应用未获准发送该类别，对应 CATEGORY_NOT_ALLOWED/403。"""


@dataclass(frozen=True, slots=True)
class CategoryPolicy:
    category: Category
    queue: QueueName
    blacklist_required: bool
    approval_threshold_key: str | None
    qps_lane: Literal["realtime", "bulk"]


def policy_for_category(
    category: str,
    allowed_categories: set[str] | frozenset[str],
    *,
    notice_blacklist: bool = True,
) -> CategoryPolicy:
    """校验类别授权并返回集中式队列/黑名单/审批/QPS 策略。"""

    require_send_category(category)
    if category not in allowed_categories:
        raise CategoryNotAllowed("应用无权发送该消息类别")
    if category == "verify":
        return CategoryPolicy("verify", "realtime", False, None, "realtime")
    return CategoryPolicy(
        "notice",
        "realtime",
        notice_blacklist,
        "approval_threshold",
        "realtime",
    )


def is_retired_send(category: str, is_test: bool) -> bool:
    """旧试发和非现役类别仅可查阅、收取回执或处置，不可再次下发。"""

    return is_test or category not in SEND_CATEGORIES


def require_send_category(category: str, *, channel: str = "api") -> None:
    """所有新建、预览和重发都使用相同的渠道及类别边界。"""

    if category not in SEND_CATEGORIES:
        raise ValueError("仅支持验证码和通知短信")
    if channel == "web" and category != "notice":
        raise CategoryNotAllowed("人工发送仅支持通知短信")


def queue_for_category(category: str) -> QueueName:
    """历史队列仍可识别，现役验证码和通知均走实时通道。"""

    return "bulk" if category == "market" else "realtime"


def notification_lanes(category: str, lanes: frozenset[str]) -> frozenset[str]:
    """发现和受理共用车道边界。验证码只走实时，通知在策略授权内选择车道。"""
    require_send_category(category)
    return lanes & ({"realtime"} if category == "verify" else {"realtime", "bulk"})


def notification_weight(
    category: str, lane: QueueName, categories: frozenset[str], lanes: frozenset[str]
) -> int:
    """通知入口同时校验类别与车道，实时车道占四份调度权重。"""
    policy = policy_for_category(category, categories)
    if lane not in notification_lanes(policy.category, lanes):
        raise CategoryNotAllowed("通知车道不在授权内")
    return 4 if lane == "realtime" else 1
