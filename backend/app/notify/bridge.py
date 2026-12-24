"""短信桥接单槽租约。租约、预占、独立账本和最终提交各有独立的数据库证据。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.services.idempotency import IdempotencyConflict, IdempotencyScope, usage_request_key

type Disposition = Literal[
    "save", "filtered", "release", "blacklist", "frequency", "quota", "post_check"
]
_PREPARE = text("""
    SELECT public.notify_prepare_sms(:leg,:g,:lease,:epoch,:h,:fp,:kv,:op)
""")
_LEASE = text("""
  UPDATE notify_leg l SET status='bridging',lease_id=:lease,lease_epoch=lease_epoch+1,
     lease_until=clock_timestamp()+interval '60 seconds', updated_at=clock_timestamp()
   FROM notify_order o
   WHERE l.leg_id=:leg AND l.order_id=o.order_id
     AND l.channel='sms' AND l.payload_erased_at IS NULL
     AND (:activated AND l.fallback_from IS NOT NULL AND o.strategy_mode='fallback'
           OR NOT :activated AND l.fallback_from IS NULL AND o.strategy_mode<>'fallback')
     AND o.overall_status IN ('queued','dispatching') AND o.payload_erased_at IS NULL
     AND (l.status='ready' OR (l.status='bridging' AND l.lease_until<=clock_timestamp()))
     AND NOT EXISTS(SELECT FROM notify_sms_bridge_map m WHERE m.leg_id=l.leg_id)
   RETURNING l.activation_generation,l.lease_epoch
""")
_CHECK = text("""
 SELECT public.notify_check_reservation(:h,:app,:key,:day,:lease,:epoch)
""")
_BOUND = text("""
 SELECT h.bridge_biz_id
   FROM notify_auto_hold h JOIN notify_order o USING(order_id,app_id,principal_id)
   JOIN app a ON a.id=h.app_id
  WHERE h.hold_id=:h AND h.leg_id=:leg AND h.activation_generation=:g
    AND h.app_id=:app AND h.state='held' AND h.shanghai_date=:day
    AND a.dept=:dept AND o.category=:category AND o.quota_cost_expected=h.cost_segments
""")


def _number(value: object, limit: int) -> bool:
    return type(value) is int and 0 < value <= limit


@dataclass(frozen=True, slots=True)
class Bridge:
    leg: UUID
    generation: int
    lease: UUID
    epoch: int
    hold: UUID
    template_stamp: bytes | None = None

    def __post_init__(self) -> None:
        if (
            (
                self.template_stamp is not None
                and (not isinstance(self.template_stamp, bytes) or len(self.template_stamp) != 32)
            )
            or not all(isinstance(v, UUID) and v.int for v in (self.leg, self.lease, self.hold))
            or not _number(self.generation, 2**31 - 1)
            or not _number(self.epoch, 2**63 - 1)
        ):
            raise ValueError("invalid bridge identity")

    @property
    def biz(self) -> str:
        return self.hold.hex.translate(str.maketrans("0123456789abcdef", "abcdefghijklmnop"))

    def identity(self) -> dict[str, object]:
        return dict(
            leg=self.leg, g=self.generation, lease=self.lease, epoch=self.epoch, h=self.hold
        )

    def usage_key(self, app_id: int, day: date) -> str:
        if not _number(app_id, 2**63 - 1) or type(day) is not date:
            raise ValueError("invalid bridge scope")
        return usage_request_key(
            IdempotencyScope("notify_bridge", str(app_id)), self.biz, day.strftime("%Y%m%d")
        )

    async def inspect(self, db: AsyncConnection) -> bool:
        """在读取敏感材料或释放占用之前复核租约，在同一事务持续持锁。"""
        value = await db.scalar(_PREPARE, dict(self.identity(), fp=None, kv=None, op="inspect"))
        if value not in ("inspect", "denied"):
            raise IdempotencyConflict("invalid bridge inspection")
        return bool(value == "inspect")

    async def prepare(self, db: AsyncConnection, fp: str, kv: int, op: Disposition = "save") -> str:
        """先取得完整授权锁序。最终事务也必须重新调用以刷新当前事务号。"""
        if not _number(kv, 32767):
            raise ValueError("invalid bridge fingerprint version")
        value = await db.scalar(_PREPARE, dict(self.identity(), fp=fp, kv=kv, op=op))
        if value not in ("denied", self.biz if op == "save" else op):
            raise IdempotencyConflict("unexpected bridge hold")
        return str(value)

    async def check_reservation(
        self,
        db: AsyncConnection,
        *,
        app_id: int,
        request_key: str,
        day: date,
        dept: str,
        category: str,
    ) -> None:
        """和账本 INSERT 同一事务，独立检查预算日、租约、激活代次、应用和类别。"""
        if request_key != self.usage_key(app_id, day):
            raise IdempotencyConflict("bridge usage identity changed")
        args = dict(
            self.identity(), app=app_id, key=request_key, day=day, dept=dept, category=category
        )
        await db.execute(_CHECK, args)
        if await db.scalar(_BOUND, args) != self.biz:
            raise IdempotencyConflict("bridge budget identity changed")


async def acquire(db: AsyncConnection, leg: UUID) -> Bridge | None:
    """先锁授权和订单再取腿。旧租约过期后仍沿用同一激活代次和原预占。"""
    if not isinstance(leg, UUID) or not leg.int:
        raise ValueError("invalid leg")
    args = {"leg": leg}
    await db.execute(text("SELECT public.lock_notify_authority(:leg)"), args)
    await db.execute(
        text("""SELECT o.order_id FROM notify_order o
         JOIN notify_leg l USING(order_id) WHERE l.leg_id=:leg FOR UPDATE OF o"""),
        args,
    )
    return await lease_locked(db, leg, activated=False)


async def lease_locked(db: AsyncConnection, leg: UUID, *, activated: bool) -> Bridge | None:
    """仅供持有授权和父单锁的普通申请、备用决策事务共用。"""
    lease = uuid4()
    args = {"leg": leg, "lease": lease, "activated": activated}
    row = (await db.execute(_LEASE, args)).one_or_none()
    if not row:
        return None
    hold = await db.scalar(
        text("""SELECT hold_id FROM notify_auto_hold
        WHERE leg_id=:leg AND activation_generation=:g"""),
        dict(args, g=row.activation_generation),
    )
    return Bridge(leg, row.activation_generation, lease, row.lease_epoch, hold or uuid4())
