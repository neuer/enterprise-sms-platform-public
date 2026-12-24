"""通道消息只允许数据库引用。不能携带目标、正文、调度选择或外部凭据。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

CHANNEL_TASK = "app.tasks.notify.deliver_channel"
CALLBACK_TASK = "app.tasks.notify.deliver_callback"
QUEUE = "channel"


def _uuid(raw: object) -> UUID:
    if type(raw) is not str or len(raw) != 36:
        raise ValueError("invalid reference")
    try:
        value = UUID(raw)
    except ValueError:
        raise ValueError("invalid reference") from None
    if value.int == 0 or str(value) != raw:
        raise ValueError("noncanonical reference")
    return value


@dataclass(frozen=True, slots=True)
class Reference:
    id: UUID
    resource_id: UUID
    generation: int

    @classmethod
    def parse(cls, data: Mapping[str, object]) -> Reference:
        """逐键、逐类型核验，拒绝布尔代次和携带业务数据的扩展。"""
        if set(data) != {"id", "resource_id", "generation"}:
            raise ValueError("invalid reference fields")
        generation = data["generation"]
        if type(generation) is not int or not 1 <= generation <= 2**31 - 1:
            raise ValueError("invalid generation")
        return cls(_uuid(data["id"]), _uuid(data["resource_id"]), generation)

    def wire(self) -> dict[str, object]:
        return dict(id=str(self.id), resource_id=str(self.resource_id), generation=self.generation)
