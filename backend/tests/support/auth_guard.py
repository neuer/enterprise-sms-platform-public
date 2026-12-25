"""模拟登录守卫与审计转换，保留租约、重试和故障语义。"""

from __future__ import annotations

from typing import Any

from app.core.auth.security_events import AuthSecurityTransition
from tests.support.auth_session import SessionStore


class LoginGuardStore(SessionStore):
    """登录守卫需要额外模拟准入、失败计数和审计状态，普通会话不加载这些行为。"""

    async def eval(self, script: str, numkeys: int, *args: Any) -> Any:
        if "auth-admit-v3" in script or "auth-admit-v2" in script:
            return self._admit(numkeys, args)
        if "auth-invalid-v2" in script or "auth-invalid-v1" in script:
            return self._invalid(numkeys, args)
        if "auth-audit-" in script:
            return self._audit(script, args)
        return await super().eval(script, numkeys, *args)

    def _admit(self, numkeys: int, args: tuple[Any, ...]) -> list[Any]:
        assert numkeys == 4
        ban_key, ip_fail_key, bucket_key, window_key = map(str, args[:4])
        values = args[4:]
        ban_transition = str(values[0])
        burst = int(values[1])
        long_limit = int(values[4])
        lease_id = str(values[6]) if len(values) > 6 else ban_transition
        ban = self.values.get(ban_key)
        if ban is not None:
            if ban == "1":
                ban = ban_transition
                self.values[ban_key] = ban
            claimed, state = self._claim_existing(str(ban), lease_id)
            return [
                2,
                "",
                0,
                ban,
                int(self.values.get(ip_fail_key, 0)),
                0,
                900,
                "",
                claimed,
                "",
                state,
            ]
        long_count = int(self.values.get(window_key, 0))
        used = int(self.values.get(bucket_key, 0))
        if long_count >= long_limit or used >= burst:
            return [3, "", 0, "", long_count, 0, 300, "", "", "", ""]
        self.values[bucket_key] = used + 1
        self.values[window_key] = long_count + 1
        return [0, "", 0, "", long_count + 1, 0, 300, "", "", "", ""]

    def _invalid(self, numkeys: int, args: tuple[Any, ...]) -> list[Any]:
        assert numkeys == 4
        user_fail_key, ip_fail_key, lock_key, ban_key = map(str, args[:4])
        values = args[4:]
        user_limit = int(values[2])
        lock_ttl = int(values[3])
        ip_limit = int(values[4])
        ban_ttl = int(values[5])
        lock_transition = str(values[6])
        ban_transition = str(values[7])
        lock_lease = str(values[8]) if len(values) > 8 else lock_transition
        ban_lease = str(values[10]) if len(values) > 10 else ban_transition
        provider = str(values[13]) if len(values) > 13 else ""
        ip = str(values[14]) if len(values) > 14 else ""
        existing_ban = self.values.get(ban_key)
        if existing_ban is not None:
            claimed, state = self._claim_existing(str(existing_ban), ban_lease)
            return [
                2,
                "",
                0,
                existing_ban,
                int(self.values.get(ip_fail_key, 0)),
                0,
                ban_ttl,
                "",
                claimed,
                "",
                state,
            ]
        user_count = int(self.values.get(user_fail_key, 0)) + 1
        ip_count = int(self.values.get(ip_fail_key, 0)) + 1
        self.values[user_fail_key] = user_count
        self.values[ip_fail_key] = ip_count
        lock = self.values.get(lock_key)
        created_lock = False
        if lock == "1":
            lock = lock_transition
            self.values[lock_key] = lock
            created_lock = True
        if user_count >= user_limit and lock is None:
            self.values[lock_key] = lock_transition
            lock = lock_transition
            created_lock = True
        elif user_count >= user_limit:
            lock = self.values.get(lock_key)
        ban = self.values.get(ban_key)
        created_ban = False
        if ip_count >= ip_limit and ban is None:
            self.values[ban_key] = ban_transition
            ban = ban_transition
            created_ban = True
        lock_claimed, lock_state = ("", "")
        ban_claimed, ban_state = ("", "")
        if lock:
            if created_lock:
                lock_claimed, lock_state = self._create_and_claim(
                    str(lock),
                    lock_lease,
                    action="auth_account_locked",
                    provider_code=provider,
                    result_code="ACCOUNT_LOCKED",
                    count=user_count,
                    remaining=lock_ttl,
                    ip=ip,
                    object_kind="account",
                )
            else:
                lock_claimed, lock_state = self._claim_existing(str(lock), lock_lease)
        if ban:
            if created_ban:
                ban_claimed, ban_state = self._create_and_claim(
                    str(ban),
                    ban_lease,
                    action="auth_ip_banned",
                    provider_code=provider,
                    result_code="RATE_LIMITED",
                    count=ip_count,
                    remaining=ban_ttl,
                    ip=ip,
                    object_kind="ip",
                )
            else:
                ban_claimed, ban_state = self._claim_existing(str(ban), ban_lease)
        if ban is not None:
            return [
                2,
                lock or "",
                user_count,
                ban,
                ip_count,
                lock_ttl,
                ban_ttl,
                lock_claimed,
                ban_claimed,
                lock_state,
                ban_state,
            ]
        if lock is not None:
            return [
                1,
                lock,
                user_count,
                "",
                ip_count,
                lock_ttl,
                0,
                lock_claimed,
                "",
                lock_state,
                "",
            ]
        return [0, "", user_count, "", ip_count, 0, 0, "", "", "", ""]

    def _audit_key(self, transition_id: str) -> str:
        return f"auth:audit:transition:{transition_id}"

    def _now_ms(self) -> int:
        return int(self.values.get("__now_ms", 0))

    def _due(self) -> dict[str, int]:
        from app.core.auth.service import AUDIT_DUE_KEY

        current = self.values.get(AUDIT_DUE_KEY)
        if not isinstance(current, dict):
            current = {}
            self.values[AUDIT_DUE_KEY] = current
        return current

    def _open(self) -> dict[str, int]:
        from app.core.auth.service import AUDIT_OPEN_KEY

        current = self.values.get(AUDIT_OPEN_KEY)
        if not isinstance(current, dict):
            current = {}
            self.values[AUDIT_OPEN_KEY] = current
        return current

    def _persist(self, key: str) -> None:
        self.ttls.pop(key, None)

    def _expire(self, key: str, ttl_s: int) -> None:
        if ttl_s > 0:
            self.ttls[key] = ttl_s

    def ttl(self, key: str) -> int:
        if key not in self.values:
            return -2
        if key not in self.ttls:
            return -1
        return int(self.ttls[key])

    def _field_class(self, transition_id: str) -> str:
        current = self.values.get(self._audit_key(transition_id))
        if not isinstance(current, dict):
            return "missing_hash"
        tid = str(current.get("transition_id", "") or "")
        if tid and tid != transition_id:
            return "id"
        schema = str(current.get("schema_version", "") or "")
        if schema and schema != "1":
            return "schema"
        action = str(current.get("action", ""))
        if action not in {"auth_account_locked", "auth_ip_banned"}:
            return "action"
        if not str(current.get("provider_code", "")):
            return "provider"
        result = str(current.get("result_code", ""))
        if action == "auth_account_locked" and result != "ACCOUNT_LOCKED":
            return "result"
        if action == "auth_ip_banned" and result != "RATE_LIMITED":
            return "result"
        try:
            if int(current.get("count", 0)) < 1:
                return "count"
            if int(current.get("remaining_ttl_seconds", 0)) < 1:
                return "ttl"
        except (TypeError, ValueError):
            return "count"
        if not str(current.get("ip", "")):
            return "ip"
        if current.get("created_at_ms") in {None, ""}:
            return "created"
        return ""

    def _orphan_reason(self, field: str) -> str:
        if field == "missing_hash":
            return "missing_hash"
        if field == "id":
            return "id_mismatch"
        return "incomplete_envelope"

    def _mark_orphan(self, transition_id: str, field: str) -> str:
        reason = self._orphan_reason(field)
        self._due().pop(str(transition_id), None)
        self._open().pop(str(transition_id), None)
        key = self._audit_key(transition_id)
        current = self.values.get(key)
        if isinstance(current, dict):
            current["state"] = "orphaned"
            current["last_error_class"] = reason
            current.pop("lease_id", None)
            current.pop("lease_expires_ms", None)
            current.pop("next_retry_at_ms", None)
            self._expire(key, 86400)
        self.values[f"auth:audit:dead-letter:{transition_id}"] = {
            "reason": reason,
            "field_class": field,
            "discovered_at_ms": str(self._now_ms()),
        }
        return reason

    def _claim_existing(self, transition_id: str, lease_id: str) -> tuple[str, str]:
        from app.core.auth.service import WRITER_LEASE_MS

        field = self._field_class(transition_id)
        if field:
            self._mark_orphan(transition_id, field)
            return "", "orphaned"
        key = self._audit_key(transition_id)
        current = self.values[key]
        now = self._now_ms()
        state = str(current.get("state"))
        if state in {"audited", "dead", "orphaned"}:
            self._due().pop(str(transition_id), None)
            self._open().pop(str(transition_id), None)
            return "", state
        if state == "writing" and int(current.get("lease_expires_ms", 0)) > now:
            return "", "writing"
        if state == "pending" and int(current.get("next_retry_at_ms", 0)) > now:
            return "", "pending"
        current["state"] = "writing"
        current["lease_id"] = lease_id
        current["lease_expires_ms"] = now + WRITER_LEASE_MS
        self._persist(key)
        self._due()[str(transition_id)] = now + WRITER_LEASE_MS
        self._open()[str(transition_id)] = int(current["created_at_ms"])
        return lease_id, "writing"

    def _create_and_claim(
        self,
        transition_id: str,
        lease_id: str,
        *,
        action: str,
        provider_code: str,
        result_code: str,
        count: int,
        remaining: int,
        ip: str,
        object_kind: str,
    ) -> tuple[str, str]:
        from app.core.auth.service import WRITER_LEASE_MS

        key = self._audit_key(transition_id)
        if isinstance(self.values.get(key), dict):
            return self._claim_existing(transition_id, lease_id)
        if (
            count < 1
            or remaining < 1
            or not provider_code
            or not ip
            or action not in {"auth_account_locked", "auth_ip_banned"}
        ):
            return "", "invalid"
        now = self._now_ms()
        self.values[key] = {
            "transition_id": transition_id,
            "schema_version": "1",
            "action": action,
            "provider_code": provider_code,
            "result_code": result_code,
            "count": str(count),
            "remaining_ttl_seconds": str(remaining),
            "ip": ip,
            "object_kind": object_kind,
            "created_at_ms": now,
            "state": "writing",
            "attempts": 0,
            "lease_id": lease_id,
            "lease_expires_ms": now + WRITER_LEASE_MS,
        }
        self._persist(key)
        self._due()[str(transition_id)] = now + WRITER_LEASE_MS
        self._open()[str(transition_id)] = now
        return lease_id, "writing"

    def _claim_write(
        self,
        transition_id: str,
        lease_id: str,
        *,
        action: str = "",
        allow_create: bool = False,
        envelope: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        if isinstance(self.values.get(self._audit_key(transition_id)), dict):
            return self._claim_existing(transition_id, lease_id)
        if allow_create and envelope is not None:
            return self._create_and_claim(
                transition_id,
                lease_id,
                action=str(envelope.get("action") or action),
                provider_code=str(envelope.get("provider_code", "")),
                result_code=str(envelope.get("result_code", "")),
                count=int(envelope.get("count", 0)),
                remaining=int(envelope.get("remaining", 0)),
                ip=str(envelope.get("ip", "")),
                object_kind=str(envelope.get("object_kind", "")),
            )
        return "", "orphaned"

    def _audit(self, script: str, args: tuple[Any, ...]) -> Any:
        """每个审计命令仅分派到对应操作，未约定的脚本必须报错。"""
        if "auth-audit-ack-" in script:
            return self._ack_transition(args)
        if "auth-audit-fail-" in script:
            return self._fail_transition(args)
        if "auth-audit-load-v1" in script:
            return self._load_transition(args)
        if "auth-audit-due-scan-v1" in script:
            return self._due_transitions(args)
        if "auth-audit-due-stats-v1" in script:
            return self._due_stats()
        if "auth-audit-reconcile-claim-" in script:
            return self._claim_for_reconciliation(args)
        if "auth-audit-integrity-scan-v1" in script:
            return self._transition_keys()
        if "auth-audit-open-scan-v1" in script:
            return self._open_transitions(args)
        if "auth-audit-integrity-stats-page-v1" in script:
            return self._count_index_mismatches(args)
        if "auth-audit-integrity-v1" in script:
            return self._repair_index(args)
        raise AssertionError("unexpected auth audit script")

    def _ack_transition(self, args: tuple[Any, ...]) -> int:
        key = str(args[0])
        lease_id = str(args[1])
        current = self.values.get(key)
        if isinstance(current, dict) and current.get("lease_id") == lease_id:
            current["state"] = "audited"
            current.pop("lease_id", None)
            current.pop("lease_expires_ms", None)
            current.pop("next_retry_at_ms", None)
            transition_id = key.rsplit(":", 1)[-1]
            self._due().pop(transition_id, None)
            self._open().pop(transition_id, None)
            self._expire(key, int(args[2]) if len(args) > 2 else 86400)
            return 1
        return 0

    def _fail_transition(self, args: tuple[Any, ...]) -> int:
        from app.core.auth.service import MAX_TRANSITION_ATTEMPTS, MAX_TRANSITION_RECOVERY_MS

        key = str(args[0])
        lease_id = str(args[1])
        current = self.values.get(key)
        if isinstance(current, dict) and current.get("lease_id") == lease_id:
            if current.get("created_at_ms") in {None, ""}:
                return 0
            attempts = int(current.get("attempts", 0)) + 1
            delays = (1000, 2000, 5000, 10000, 30000)
            delay = delays[min(attempts, len(delays)) - 1]
            now = self._now_ms()
            created = int(current["created_at_ms"])
            max_attempts = int(args[3]) if len(args) > 3 else MAX_TRANSITION_ATTEMPTS
            max_recovery = int(args[4]) if len(args) > 4 else MAX_TRANSITION_RECOVERY_MS
            transition_id = key.rsplit(":", 1)[-1]
            current.pop("lease_id", None)
            current.pop("lease_expires_ms", None)
            if attempts >= max_attempts or (now - created) >= max_recovery:
                current["state"] = "dead"
                current["attempts"] = attempts
                current.pop("next_retry_at_ms", None)
                self._due().pop(transition_id, None)
                self._open().pop(transition_id, None)
                self._expire(key, int(args[2]) if len(args) > 2 else 86400)
                return -1
            current["state"] = "pending"
            current["attempts"] = attempts
            current["next_retry_at_ms"] = now + delay
            self._due()[transition_id] = now + delay
            self._persist(key)
            return attempts
        return 0

    def _load_transition(self, args: tuple[Any, ...]) -> list[Any]:
        key = str(args[0])
        current = self.values.get(key)
        if not isinstance(current, dict):
            return ["", "", "", "", "", "", ""]
        return [
            current.get("action", ""),
            current.get("provider_code", ""),
            current.get("result_code", ""),
            current.get("count", ""),
            current.get("remaining_ttl_seconds", ""),
            current.get("ip", ""),
            current.get("created_at_ms", ""),
        ]

    def _due_transitions(self, args: tuple[Any, ...]) -> list[str]:
        now = self._now_ms()
        limit = int(args[1]) if len(args) > 1 else 20
        due = [
            tid
            for tid, score in sorted(self._due().items(), key=lambda item: int(item[1]))
            if int(score) <= now
        ]
        return due[:limit]

    def _due_stats(self) -> list[int]:
        due = self._due()
        if not due:
            return [0, 0]
        oldest = min(int(score) for score in due.values())
        return [len(due), max(0, self._now_ms() - oldest) // 1000]

    def _claim_for_reconciliation(self, args: tuple[Any, ...]) -> list[Any]:
        transition_id = str(args[0])
        lease_id = str(args[1])
        current = self.values.get(self._audit_key(transition_id))
        previous = str(current.get("state", "")) if isinstance(current, dict) else ""
        field = self._field_class(transition_id)
        if field:
            reason = self._mark_orphan(transition_id, field)
            return [
                "",
                "orphaned",
                "",
                "",
                "",
                "",
                "",
                "",
                previous,
                "orphaned",
                reason,
                field,
                "",
            ]
        lease, state = self._claim_existing(transition_id, lease_id)
        mapping = self.values.get(self._audit_key(transition_id))
        fields = mapping if isinstance(mapping, dict) else {}
        outcome = "skipped"
        if lease:
            outcome = "claimed"
        if state == "orphaned":
            outcome = "orphaned"
        if state in {"audited", "dead", "orphaned"}:
            outcome = "terminal" if state != "orphaned" else "orphaned"
        return [
            lease,
            state,
            fields.get("action", ""),
            fields.get("provider_code", ""),
            fields.get("result_code", ""),
            fields.get("count", ""),
            fields.get("remaining_ttl_seconds", ""),
            fields.get("ip", ""),
            previous,
            outcome,
            "",
            "",
            str(fields.get("created_at_ms", "")),
        ]

    def _transition_keys(self) -> list[Any]:
        keys = [key for key in self.values if str(key).startswith("auth:audit:transition:")]
        return ["0", keys]

    def _open_transitions(self, args: tuple[Any, ...]) -> list[str]:
        limit = int(args[0]) if args else 32
        return list(self._open().keys())[:limit]

    def _count_index_mismatches(self, args: tuple[Any, ...]) -> list[int]:
        index = str(args[0]) if args else "open"
        offset = int(args[1]) if len(args) > 1 else 0
        limit = int(args[2]) if len(args) > 2 else 32
        members = list(self._due().keys() if index == "due" else self._open().keys())
        page = members[max(0, offset) : max(0, offset) + max(1, limit)]
        matches = 0
        if index == "due":
            matches = sum(
                1 for tid in page if not isinstance(self.values.get(self._audit_key(tid)), dict)
            )
        else:
            due = self._due()
            for tid in page:
                current = self.values.get(self._audit_key(tid))
                if (
                    isinstance(current, dict)
                    and current.get("state") in {"pending", "writing"}
                    and tid not in due
                ):
                    matches += 1
        return [len(page), matches]

    def _repair_index(self, args: tuple[Any, ...]) -> list[str]:
        transition_id = str(args[0])
        field = self._field_class(transition_id)
        in_due = transition_id in self._due()
        if field:
            if in_due:
                self._mark_orphan(transition_id, field)
                return ["due_to_hash", "orphaned", field]
            return ["hash_to_due", "skipped", field]
        current = self.values.get(self._audit_key(transition_id))
        if isinstance(current, dict) and current.get("state") in {
            "audited",
            "dead",
            "orphaned",
        }:
            self._due().pop(transition_id, None)
            self._open().pop(transition_id, None)
            return ["hash_to_due", "skipped", ""]
        if isinstance(current, dict) and not in_due:
            state = str(current.get("state"))
            if state == "pending":
                score = int(current.get("next_retry_at_ms") or current["created_at_ms"])
            elif state == "writing":
                score = int(current.get("lease_expires_ms") or current["created_at_ms"])
            else:
                score = int(current["created_at_ms"])
            self._due()[transition_id] = score
            self._open()[transition_id] = int(current["created_at_ms"])
            self._persist(self._audit_key(transition_id))
            return ["hash_to_due", "repaired", ""]
        return ["hash_to_due", "skipped", ""]


class RecordingSecurityEvents:
    def __init__(self) -> None:
        self.transitions: list[AuthSecurityTransition] = []
        self.dead_letters: list[object] = []

    async def ensure_transition(self, transition: AuthSecurityTransition) -> None:
        self.transitions.append(transition)

    async def record_dead_letter(self, record: object) -> None:
        self.dead_letters.append(record)
