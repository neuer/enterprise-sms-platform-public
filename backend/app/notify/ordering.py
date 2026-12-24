"""D132 全局锁序。排序与逐步校验共用一个键，严禁持锁降阶或由共享锁升级。"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from uuid import UUID

type Identifier = int | str | UUID
type SortKey = tuple[int, int, int, bytes, date]
ROWS = (
    "dispatch_cursor",
    "app_budget_active principal policy_active credential app_template_grant app_callback_meta",
    "idempotency intent_guard intent_biz_map order_jti",
    "order approval leg auto_hold leg_attempt sms_slot leg_target_secret recipient_outcome",
    "draft_quota auto_app_day auto_principal_day bucket_backlog target_pacer auto_hold_day_shift",
    "v1_save bridged_sms_batches sms_bridge_map callback_task outbox channel_attempt_evidence",
    "app_budget_policy credential_policy migration_substeps",
)
POSITIONS = {
    name: (stage, index)
    for stage, names in enumerate(ROWS)
    for index, name in enumerate(names.split(), 1)
}


def encode(value: Identifier) -> bytes:
    if isinstance(value, UUID):
        return value.bytes
    if type(value) is int and 0 <= value < 2**64:
        return value.to_bytes(8, "big")
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError("invalid lock identifier")
    return unicodedata.normalize("NFC", value).encode() + b"\x00"


def key(
    table: str, ids: tuple[Identifier, ...], scope: str | None = None, day: date | None = None
) -> SortKey:
    """先表后作用域和标识，两个自然日按应用两桶、主体两桶排序。"""
    name = table.removeprefix("public.").removeprefix("notify_")
    if not ids or name not in POSITIONS:
        raise ValueError("invalid lock table or identity")
    if name in ("draft_quota", "bucket_backlog"):
        allowed = ("global", "app", "principal" if name == "draft_quota" else "bucket")
        if len(ids) != 1 or scope not in allowed:
            raise ValueError("invalid quota scope")
        if scope == "global" and ids != ("all",):
            raise ValueError("global lock identifier")
        if scope == "app":
            raw = str(ids[0])
            if not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) < 2**63:
                raise ValueError("invalid application identifier")
            ids = (str(int(raw)).zfill(20),)
        if scope == "principal":
            ids = (UUID(str(ids[0])),)
    elif scope is not None:
        raise ValueError("unexpected scope")
    dated = name in ("auto_app_day", "auto_principal_day", "auto_hold_day_shift")
    if dated != (type(day) is date) or (not dated and day is not None):
        raise ValueError("invalid Shanghai date")
    rank = {None: 0, "global": 1, "app": 2, "principal": 3, "bucket": 3}[scope]
    return (*POSITIONS[name], rank, b"".join(map(encode, ids)), day or date.min)


@dataclass(frozen=True, slots=True)
class Lock:
    table: str
    ids: tuple[Identifier, ...]
    scope: str | None = None
    day: date | None = None
    exclusive: bool = True

    @property
    def order(self) -> SortKey:
        return key(self.table, self.ids, self.scope, self.day)


def checked(requests: Iterable[Lock]) -> tuple[Lock, ...]:
    """原顺序核验。游标事务只准锁发件箱；不能把已取得的共享锁升级。"""
    locks = tuple(requests)
    previous: SortKey | None = None
    dispatch = bool(locks) and locks[0].order[0] == 0
    modes: dict[SortKey, bool] = {}
    for request in locks:
        current = request.order
        if previous is not None and current < previous:
            raise ValueError("lock order inversion")
        if dispatch and current[:2] not in {POSITIONS["dispatch_cursor"], POSITIONS["outbox"]}:
            raise ValueError("dispatcher lock violation")
        if request.exclusive and not modes.get(current, True):
            raise ValueError("lock upgrade")
        modes.setdefault(current, request.exclusive)
        previous = current
    return locks


def ordered(requests: Iterable[Lock]) -> tuple[Lock, ...]:
    """先生成不可变锁序，再做第一次业务写入。"""
    return checked(sorted(requests, key=lambda lock: lock.order))
