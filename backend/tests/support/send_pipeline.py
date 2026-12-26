"""发送受理测试共用的内存记录器。具体故障和预期留在各自的测试中。"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID, uuid4

from app.core.auth.accounts import (
    ActorPrincipal,
    SecurityPrincipal,
)
from app.services.crypto import CryptoService
from app.services.idempotency import (
    IdempotencyFingerprint,
    IdempotencyScope,
)
from app.services.pipeline import (
    BatchResponse,
    InFlightLimitExceeded,
    StoredBatch,
)
from app.services.send_inflight import (
    AcceptCommitResolution,
    InFlightReservation,
)
from app.services.usage_ledger.common import UsageReservation
from tests.support.crypto_fixtures import make_crypto

ADMIN = SecurityPrincipal(1, 10, "admin", "平台部", "admin")


def crypto() -> CryptoService:
    return make_crypto(b"x")


class FakeIdempotency:
    def __init__(
        self,
        existing: str | None = None,
        *,
        stored_request_hash: str | None = None,
        stored_key_version: int = 1,
    ) -> None:
        self.existing = existing
        self.stored_request_hash = stored_request_hash
        self.stored_key_version = stored_key_version
        self.remembered: list[tuple[IdempotencyScope, str, str]] = []
        self.released: list[str] = []
        self.lookup_calls: list[tuple[IdempotencyScope, str]] = []
        self.inspect_view: Any = None

    async def lookup(self, scope: IdempotencyScope, biz_id: str) -> str | None:
        self.lookup_calls.append((scope, biz_id))
        return self.existing

    async def request_fingerprint(
        self, scope: IdempotencyScope, biz_id: str
    ) -> IdempotencyFingerprint | None:
        if self.stored_request_hash is None:
            return None
        return IdempotencyFingerprint(self.stored_request_hash, self.stored_key_version)

    def claim_key(self, scope: IdempotencyScope, biz_id: str) -> str:
        return f"idem:claim:{scope.key}:{biz_id}"

    def frequency_result_key(self, scope: IdempotencyScope, biz_id: str) -> str:
        return f"idem:freq:{scope.key}:{biz_id}"

    def quota_result_key(self, scope: IdempotencyScope, biz_id: str, date_key: str) -> str:
        return f"idem:quota:{scope.key}:{biz_id}:{date_key}"

    async def remember(self, scope: IdempotencyScope, biz_id: str, batch_no: str) -> None:
        self.remembered.append((scope, biz_id, batch_no))

    async def inspect(self, scope: IdempotencyScope, biz_id: str) -> Any:
        return self.inspect_view

    async def claim(self, scope: IdempotencyScope, biz_id: str, **_kwargs: object) -> str | None:
        return "claim-token"

    async def wait(self, scope: IdempotencyScope, biz_id: str) -> str | None:
        return self.existing

    async def release(self, scope: IdempotencyScope, biz_id: str, token: str) -> None:
        self.released.append(token)

    async def renew(self, scope: IdempotencyScope, biz_id: str, token: str) -> bool:
        return True

    async def heartbeat(
        self,
        scope: IdempotencyScope,
        biz_id: str,
        token: str,
        lost: asyncio.Event,
    ) -> None:
        await asyncio.Event().wait()


class FakeStore:
    def __init__(self) -> None:
        self.commands: list[Any] = []
        self.unbound_releases: list[tuple[int, int, int]] = []
        self.sensitive_hits_result: list[str] = []
        self.sensitive_audits: list[tuple[ActorPrincipal, int]] = []
        self.response_queries: list[str] = []

    async def response_for(self, batch_no: str) -> BatchResponse:
        self.response_queries.append(batch_no)
        return BatchResponse(
            batch_no,
            True,
            1,
            0,
            0,
            0,
            1,
            1,
            "queued",
            None,
            None,
        )

    async def blacklisted(self, phone_hmacs: set[str]) -> set[str]:
        return set()

    async def sensitive_hits(self, content: str) -> list[str]:
        return self.sensitive_hits_result

    async def audit_sensitive_hit(self, principal: ActorPrincipal, hit_count: int) -> None:
        self.sensitive_audits.append((principal, hit_count))

    async def save(self, command: Any) -> StoredBatch:
        self.commands.append(command)
        return StoredBatch("new-batch", False)

    async def reserve_in_flight_chunks(
        self,
        app_id: int,
        estimated: int,
        limit: int,
    ) -> InFlightReservation:
        if estimated > limit:
            raise InFlightLimitExceeded("应用在途分片已达上限")
        return InFlightReservation(id=1, generation=1, estimated_chunks=estimated)

    async def release_in_flight_reservation(
        self,
        reservation_id: int,
        generation: int,
        reason: str,
    ) -> bool:
        return True

    async def release_unbound_acceptance_reservation(
        self, reservation_id: int, generation: int, app_id: int
    ) -> bool:
        self.unbound_releases.append((reservation_id, generation, app_id))
        return True

    async def resolve_ambiguous_acceptance_commit(self, **_kwargs: object) -> object:
        return AcceptCommitResolution("UNKNOWN")


class FakePublisher:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    async def enqueue(self, batch_no: str, queue: str) -> None:
        self.events.append((batch_no, queue))


class FakeUsageLedger:
    def __init__(self, *, allowed: bool = True, reused: bool = False) -> None:
        self.reservation_id = uuid4()
        self.allowed = allowed
        self.reused = reused
        self.started: list[dict[str, Any]] = []
        self.frequency: list[dict[str, Any]] = []
        self.quota: list[dict[str, Any]] = []
        self.releases: list[tuple[UUID, str]] = []
        self.unlinked_releases: list[tuple[UUID, str]] = []

    async def start_reservation(self, **values: Any) -> UsageReservation:
        self.started.append(values)
        return UsageReservation(self.reservation_id, self.reused)

    async def allow_frequency(
        self,
        reservation_id: UUID,
        category: str,
        **values: Any,
    ) -> bool:
        self.frequency.append({"reservation_id": reservation_id, "category": category, **values})
        return self.allowed

    async def allow_frequency_many(
        self,
        reservation_id: UUID,
        category: str,
        *,
        app_id: int,
        items: Any,
        limits: Any,
        now: Any = None,
    ) -> list[bool]:
        results = []
        for item in items:
            results.append(
                await self.allow_frequency(
                    reservation_id,
                    category,
                    app_id=app_id,
                    phone_hmac=item.phone_hmac,
                    hmac_aliases=dict(item.hmac_aliases),
                    limits=limits,
                    now=now,
                )
            )
        return results

    async def reserve_quota(self, reservation_id: UUID, **values: Any) -> None:
        self.quota.append({"reservation_id": reservation_id, **values})

    async def request_release(self, reservation_id: UUID, *, event_id: str) -> bool:
        self.releases.append((reservation_id, event_id))
        return True

    async def request_unlinked_release(
        self,
        reservation_id: UUID,
        *,
        event_id: str,
    ) -> bool:
        self.unlinked_releases.append((reservation_id, event_id))
        return True
