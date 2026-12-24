"""uncertain 保守终态后的双人处置；审批与 effect 分离，禁止改回 pending。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Literal

from sqlalchemy import RowMapping, text
from sqlalchemy.ext.asyncio import AsyncConnection

import app.services.pipeline.factory as pipeline_factory
from app.core.auth.accounts import SecurityPrincipal, UncertainEffectPrincipal
from app.core.sql_repository import SqlRepositoryBase
from app.notify.source import is_bridged
from app.services.category import is_retired_send
from app.services.crypto import CryptoService, EncryptionContext
from app.services.idempotency import IdempotencyScope, uncertain_resend_biz_id
from app.services.pipeline import SendRequest
from app.services.uncertain_resolution.effects import (
    APPROVED_EFFECT_STATES,
    _all_chunks_not_accepted,
    _apply_not_accepted,
    _check_child_context,
    _child_relation,
    _is_retryable_effect_error,
    _legacy_resend_candidates,
    _load_resend_context,
    _load_source_api_app,
    _lock_not_accepted,
    _lock_resolution_source,
    _manual_effect_error,
    _require_active_dual_control,
    _resolution_source_dept,
    bind_uncertain_child,
    load_child_relation,
    lock_uncertain_resend,
    reevaluate_confirmed_unused_batch,
    verify_child_context,
)
from app.services.uncertain_source import prepare_source_proof
from app.services.usage_ledger import (
    request_usage_release_for_batch as request_usage_release_for_batch,
)
from app.services.usage_subject import UsageSubject, require_source_dept
from app.settings import Settings

__all__ = [
    "APPROVED_EFFECT_STATES",
    "RESOLUTION_ACTIONS",
    "ResolutionAction",
    "SourceMessageStateChanged",
    "UncertainResolution",
    "UncertainResolutionConflict",
    "UncertainResolutionForbidden",
    "UncertainResolutionNotFound",
    "UncertainResolutionService",
    "_all_chunks_not_accepted",
    "_apply_not_accepted",
    "_check_child_context",
    "_child_relation",
    "_effect_principal",
    "_is_retryable_effect_error",
    "_legacy_resend_candidates",
    "_load_resend_context",
    "_load_source_api_app",
    "_lock_not_accepted",
    "_lock_resolution_source",
    "_manual_effect_error",
    "_require_active_dual_control",
    "_resolution_source_dept",
    "_row",
    "bind_uncertain_child",
    "load_child_relation",
    "lock_uncertain_resend",
    "reevaluate_confirmed_unused_batch",
    "request_usage_release_for_batch",
    "verify_child_context",
]

ResolutionAction = Literal[
    "confirm_accepted",
    "confirm_not_accepted",
    "keep_unknown",
    "resend_new_batch",
]
RESOLUTION_ACTIONS = frozenset(
    {
        "confirm_accepted",
        "confirm_not_accepted",
        "keep_unknown",
        "resend_new_batch",
    }
)


class UncertainResolutionConflict(RuntimeError):
    """处置状态不允许该操作。"""


class UncertainResolutionNotFound(LookupError):
    """处置单或分片不存在。"""


class UncertainResolutionForbidden(PermissionError):
    """已验证主体不再具备当前管理员授权。"""


class SourceMessageStateChanged(UncertainResolutionConflict):
    """源消息或其接收人证明已变化，需要重新人工判断。"""


@dataclass(frozen=True, slots=True)
class UncertainResolution:
    id: int
    chunk_id: int
    batch_id: int
    action: str
    state: str
    proposer_account_id: int
    confirmer_account_id: int | None
    child_batch_id: int | None
    effect_generation: int = 1
    effect_error: str | None = None
    source_app_id: int | None = None
    source_channel: str | None = None
    source_category: str | None = None
    source_dept: str | None = None


class UncertainResolutionService(SqlRepositoryBase):
    def __init__(
        self,
        crypto: CryptoService,
        settings: Settings | None = None,
    ) -> None:
        super().__init__(settings)
        self.crypto = crypto

    async def propose(
        self,
        chunk_id: int,
        action: str,
        principal: SecurityPrincipal,
        *,
        ip: str = "192.0.2.10",
        security_version: int = 1,
        provider_code: str = "local",
    ) -> UncertainResolution:
        """提案与审计同一事务；授权失效或审计失败都不留下处置单。"""

        from app.services.uncertain_resolution.decision import propose_resolution

        return await propose_resolution(
            self._engine(),
            chunk_id,
            action,
            principal,
            ip=ip,
            security_version=security_version,
            provider_code=provider_code,
        )

    async def confirm(
        self,
        resolution_id: int,
        principal: SecurityPrincipal,
        *,
        ip: str = "192.0.2.10",
        security_version: int = 1,
        provider_code: str = "local",
    ) -> UncertainResolution:
        """确认、effect Outbox 与审计同一事务；失败整体回滚。"""

        from app.services.uncertain_resolution.decision import confirm_resolution

        return await confirm_resolution(
            self._engine(),
            resolution_id,
            principal,
            ip=ip,
            security_version=security_version,
            provider_code=provider_code,
        )

    async def apply_effect(self, resolution_id: int) -> UncertainResolution:
        """由 Outbox worker 幂等执行已批准处置；HTTP 路径不得直接调用 Pipeline。"""

        current = await self._mark_applying(resolution_id)
        if current.state in {"effect_applied", "closed"}:
            if current.action == "confirm_not_accepted":
                # 已确认但整批暂缓时，重复受控 effect 重新结算同一事实。
                await self._run_not_accepted(current)
            return current
        try:
            if current.action == "confirm_not_accepted":
                await self._run_not_accepted(current)
            elif current.action == "resend_new_batch":
                child_id = await self._run_resend(current)
                return await self._close_resend(current, child_id)
            return await self._mark_closed(resolution_id, generation=current.effect_generation)
        except Exception as exc:
            if _is_retryable_effect_error(exc, UncertainResolutionConflict):
                await self._mark_retryable(resolution_id, generation=current.effect_generation)
            else:
                await self._mark_manual(
                    resolution_id,
                    _manual_effect_error(exc),
                    generation=current.effect_generation,
                )
            raise

    async def apply_outbox_effect(self, resolution_id: int) -> UncertainResolution:
        """人工介入是持久业务终态；确认事实后结束投递，暂时故障仍交给 Outbox 重试。"""

        try:
            return await self.apply_effect(resolution_id)
        except Exception:
            engine = self._engine()
            async with engine.connect() as connection:
                row = (
                    (
                        await connection.execute(
                            text("""
                        SELECT * FROM sms_uncertain_resolution
                        WHERE id=:id AND state='manual_intervention_required'
                    """),
                            {"id": resolution_id},
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
            if row is not None:
                return _row(row)
            raise

    async def _mark_applying(self, resolution_id: int) -> UncertainResolution:
        engine = self._engine()
        async with engine.begin() as connection:
            current = (
                (
                    await connection.execute(
                        text(
                            """
                            SELECT id,chunk_id,batch_id,action,state,
                              proposer_account_id,confirmer_account_id,
                              child_batch_id,effect_generation,effect_error,
                              source_app_id,source_channel,source_category,
                              source_dept
                            FROM sms_uncertain_resolution
                            WHERE id=:id FOR UPDATE
                            """
                        ),
                        {"id": resolution_id},
                    )
                )
                .mappings()
                .one_or_none()
            )
            if current is None:
                raise UncertainResolutionNotFound
            if str(current["state"]) in {"effect_applied", "closed"}:
                return _row(current)
            if str(current["state"]) not in APPROVED_EFFECT_STATES:
                raise UncertainResolutionConflict("处置单不可执行")
            updated = (
                (
                    await connection.execute(
                        text(
                            """
                            UPDATE sms_uncertain_resolution
                            SET state='applying', effect_error=NULL
                            WHERE id=:id AND state=ANY(:states)
                            RETURNING id,chunk_id,batch_id,action,state,
                              proposer_account_id,confirmer_account_id,
                              child_batch_id,effect_generation,effect_error
                            """
                        ),
                        {
                            "id": resolution_id,
                            "states": list(APPROVED_EFFECT_STATES),
                        },
                    )
                )
                .mappings()
                .one_or_none()
            )
            if updated is None:
                raise UncertainResolutionConflict("处置单不可执行")
            merged = dict(updated)
            merged["source_app_id"] = current["source_app_id"]
            merged["source_channel"] = current["source_channel"]
            merged["source_category"] = current["source_category"]
            merged["source_dept"] = current["source_dept"]
            return _row(merged)

    async def _run_not_accepted(self, current: UncertainResolution) -> None:
        engine = self._engine()
        async with engine.begin() as connection:
            await _apply_not_accepted(
                connection,
                resolution_id=current.id,
                chunk_id=current.chunk_id,
                batch_id=current.batch_id,
                generation=current.effect_generation,
            )

    async def _run_resend(self, current: UncertainResolution) -> int:
        """只恢复已证明的内部 child；同名或结果不明的旧记录不能触发新发送。"""

        engine = self._engine()
        async with engine.begin() as connection:
            if await is_bridged(connection, current.batch_id):
                raise UncertainResolutionConflict("该来源仅允许核实结果")
            locked, context, app_ctx = await lock_uncertain_resend(
                connection, _effect_principal(current)
            )
            relation = await load_child_relation(connection, locked.id)
            if relation is not None and bool(relation["provenance_verified"]):
                verify_child_context(relation, locked, context)
                return int(relation["child_batch_id"])
            candidates = await _legacy_resend_candidates(connection, locked)
            request = await self._build_resend(
                connection,
                chunk_id=locked.chunk_id,
                resolution_id=locked.id,
                generation=locked.effect_generation,
                actor=_effect_principal(locked),
                usage_subject=context.usage_subject,
            )
            if candidates:
                if len(candidates) != 1:
                    raise UncertainResolutionConflict("重发子批次来源冲突")
                candidate = candidates[0]
                verify_child_context(candidate, locked, context)
                if not bool(candidate["system_audit"]):
                    raise UncertainResolutionConflict("重发子批次来源无法证明")
                pipeline = await pipeline_factory.build_send_pipeline(
                    settings=self.settings,
                    dept=app_ctx.dept,
                    include_acceptance_limiter=True,
                )
                legacy_request = replace(request, biz_id=str(candidate["biz_id"]))
                try:
                    await pipeline.ensure_same_request(
                        IdempotencyScope("uncertain-resend", str(locked.id)),
                        str(candidate["biz_id"]),
                        legacy_request,
                        app_ctx,
                        pipeline.resolve_policy(app_ctx, legacy_request),
                    )
                except Exception as exc:
                    raise UncertainResolutionConflict("重发子批次指纹无法证明") from exc
                child_id = int(candidate["child_batch_id"])
                await bind_uncertain_child(connection, locked, child_id, recovered=True)
                return child_id
            if relation is not None or locked.child_batch_id is not None:
                raise UncertainResolutionConflict("重发子批次来源无法证明")
        pipeline = await pipeline_factory.build_send_pipeline(
            settings=self.settings,
            dept=app_ctx.dept,
            include_acceptance_limiter=True,
        )
        # COMMIT 响应丢失由下一次 effect 读取原子关系，不猜测返回的 batch_no。
        await pipeline.accept(app_ctx, request)
        async with engine.begin() as connection:
            locked, context, _app_ctx = await lock_uncertain_resend(
                connection, _effect_principal(current)
            )
            relation = await load_child_relation(connection, locked.id)
            if relation is None or not bool(relation["provenance_verified"]):
                raise UncertainResolutionConflict("重发子批次缺少可信创建关系")
            verify_child_context(relation, locked, context)
            return int(relation["child_batch_id"])

    async def _close_resend(
        self,
        current: UncertainResolution,
        child_id: int,
    ) -> UncertainResolution:
        """关闭 CAS 绑定已核验 child 和 generation，旧执行者不能关闭新处置。"""

        engine = self._engine()
        async with engine.begin() as connection:
            row = (
                (
                    await connection.execute(
                        text("""
                    UPDATE sms_uncertain_resolution r
                    SET state='closed', effect_applied_at=now(), effect_error=NULL
                    WHERE r.id=:id AND r.effect_generation=:generation
                      AND r.child_batch_id=:child_id
                      AND r.state IN ('applying','effect_applied','closed')
                      AND EXISTS (SELECT 1 FROM sms_uncertain_child c
                        WHERE c.resolution_id=r.id AND c.child_batch_id=:child_id
                          AND c.generation=:generation AND c.provenance_verified)
                    RETURNING r.*
                """),
                        {
                            "id": current.id,
                            "generation": current.effect_generation,
                            "child_id": child_id,
                        },
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise UncertainResolutionConflict("处置 generation 或 child 已变化")
            return _row(row)

    async def _mark_closed(
        self,
        resolution_id: int,
        *,
        generation: int | None = None,
    ) -> UncertainResolution:
        return await self._set_state(
            resolution_id,
            "closed",
            extra="effect_applied_at=now(), effect_error=NULL",
            from_states=("applying", "effect_applied"),
            expected_generation=generation,
        )

    async def _mark_manual(
        self,
        resolution_id: int,
        effect_error: str = "source_context_invalid",
        *,
        generation: int | None = None,
    ) -> None:
        safe_error = (
            "".join(char for char in effect_error if char.isalnum() or char in {"_", "-"})[:128]
            or "source_context_invalid"
        )
        await self._set_state(
            resolution_id,
            "manual_intervention_required",
            extra=f"effect_error='{safe_error}'",
            from_states=("applying",),
            expected_generation=generation,
        )

    async def _mark_retryable(self, resolution_id: int, *, generation: int | None = None) -> None:
        await self._set_state(
            resolution_id,
            "retryable_effect_error",
            extra="effect_error='retryable_effect_error'",
            from_states=("applying",),
            expected_generation=generation,
        )

    async def _set_state(
        self,
        resolution_id: int,
        state: str,
        *,
        extra: str,
        from_states: tuple[str, ...],
        expected_generation: int | None = None,
    ) -> UncertainResolution:
        engine = self._engine()
        async with engine.begin() as connection:
            updated = (
                (
                    await connection.execute(
                        text(
                            f"""
                            UPDATE sms_uncertain_resolution
                            SET state=:state, {extra}
                            WHERE id=:id AND state=ANY(:from_states)
                              AND (CAST(:generation AS integer) IS NULL
                                   OR effect_generation=:generation)
                            RETURNING id,chunk_id,batch_id,action,state,
                              proposer_account_id,confirmer_account_id,
                              child_batch_id,effect_generation,effect_error
                            """
                        ),
                        {
                            "id": resolution_id,
                            "state": state,
                            "from_states": list(from_states),
                            "generation": expected_generation,
                        },
                    )
                )
                .mappings()
                .one_or_none()
            )
            if updated is None:
                current = (
                    (
                        await connection.execute(
                            text(
                                """
                                SELECT id,chunk_id,batch_id,action,state,
                                  proposer_account_id,confirmer_account_id,
                                  child_batch_id,effect_generation,effect_error
                                FROM sms_uncertain_resolution
                                WHERE id=:id
                                """
                            ),
                            {"id": resolution_id},
                        )
                    )
                    .mappings()
                    .one()
                )
                if str(current["state"]) == state:
                    return _row(current)
                raise UncertainResolutionConflict("处置单状态已变化")
            return _row(updated)

    async def _build_resend(
        self,
        connection: AsyncConnection,
        *,
        chunk_id: int,
        resolution_id: int,
        generation: int,
        actor: UncertainEffectPrincipal,
        usage_subject: UsageSubject,
    ) -> SendRequest:
        batch = (
            (
                await connection.execute(
                    text(
                        """
                    SELECT b.id batch_id,trim(b.batch_no) batch_no,b.category,b.channel,b.dept,
                           b.send_content_enc,b.sign_name,b.is_test
                    FROM sms_chunk c
                    JOIN sms_batch b ON b.id=c.batch_id
                    WHERE c.id=:chunk_id AND c.status='unknown_terminal'
                    """
                    ),
                    {"chunk_id": chunk_id},
                )
            )
            .mappings()
            .one()
        )
        if is_retired_send(str(batch["category"]), bool(batch["is_test"])):
            raise UncertainResolutionConflict("历史营销和试发批次不可重发")
        phones = (
            (
                await connection.execute(
                    text(
                        """
                    SELECT id,created_at,batch_id,chunk_id,status,report_status,
                      report_time,report_event_key,phone_enc,trim(phone_hmac) phone_hmac,key_version
                    FROM sms_message
                    WHERE batch_id=:batch_id AND chunk_id=:chunk_id AND status='unknown'
                      AND report_status IS DISTINCT FROM 1
                    ORDER BY id,created_at
                    """
                    ),
                    {"chunk_id": chunk_id, "batch_id": int(batch["batch_id"])},
                )
            )
            .mappings()
            .all()
        )
        mobiles = tuple(
            self.crypto.decrypt_phone(
                bytes(item["phone_enc"]),
                int(item["key_version"]),
                str(item["phone_hmac"]),
            )
            for item in phones
        )
        if not mobiles:
            raise UncertainResolutionConflict("没有可重发的未知号码")
        content = self.crypto.decrypt_bound_packed_text(
            bytes(batch["send_content_enc"]),
            EncryptionContext(
                domain="sms-content",
                table="sms_batch",
                column="send_content_enc",
                object_id=str(batch["batch_no"]),
            ),
        )
        bound = UncertainEffectPrincipal(
            resolution_id=actor.resolution_id,
            proposer_account_id=actor.proposer_account_id,
            confirmer_account_id=actor.confirmer_account_id,
            effect_generation=actor.effect_generation,
            dept=str(batch["dept"])[:128],
        )
        if bound.resolution_id != resolution_id or bound.effect_generation != generation:
            raise UncertainResolutionConflict("处置 generation 已变化")
        return SendRequest(
            category=str(batch["category"]),
            mobiles=mobiles,
            content=content,
            sign_name=str(batch["sign_name"]) if batch["sign_name"] is not None else None,
            channel=str(batch["channel"]),
            actor=bound,
            biz_id=uncertain_resend_biz_id(resolution_id, generation),
            resend_dept=str(batch["dept"]),
            usage_subject=usage_subject,
            uncertain_source_proof=prepare_source_proof(
                self.crypto,
                resolution_id,
                generation,
                phones,
                mobiles,
            ),
        )


def _int_value(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str, bytes, bytearray)):
        raise TypeError("uncertain resolution field must be integer-convertible")
    return int(value)


def _effect_principal(
    current: UncertainResolution | RowMapping | Mapping[str, object],
) -> UncertainEffectPrincipal:
    if isinstance(current, UncertainResolution):
        confirmer: object = current.confirmer_account_id
        proposer: object = current.proposer_account_id
        resolution_id = current.id
        generation = current.effect_generation
        dept: object = current.source_dept
    else:
        confirmer = current.get("confirmer_account_id")
        proposer = current.get("proposer_account_id")
        resolution_id = _int_value(current["id"])
        raw_generation = current.get("effect_generation")
        generation = _int_value(raw_generation) if raw_generation is not None else 1
        dept = current.get("source_dept") or current.get("dept")
    if confirmer is None:
        raise UncertainResolutionConflict("重发缺少确认人")
    try:
        bound_dept = require_source_dept(dept)
    except ValueError as exc:
        raise UncertainResolutionConflict(str(exc)) from exc
    return UncertainEffectPrincipal(
        resolution_id=resolution_id,
        proposer_account_id=_int_value(proposer),
        confirmer_account_id=_int_value(confirmer),
        effect_generation=generation,
        dept=bound_dept,
    )


def _row(row: RowMapping | Mapping[str, object]) -> UncertainResolution:
    source_app = row.get("source_app_id")
    source_channel = row.get("source_channel")
    source_category = row.get("source_category")
    source_dept = row.get("source_dept")
    raw_confirmer = row["confirmer_account_id"]
    raw_child = row["child_batch_id"]
    raw_generation = row.get("effect_generation")
    return UncertainResolution(
        _int_value(row["id"]),
        _int_value(row["chunk_id"]),
        _int_value(row["batch_id"]),
        str(row["action"]),
        str(row["state"]),
        _int_value(row["proposer_account_id"]),
        _int_value(raw_confirmer) if raw_confirmer is not None else None,
        _int_value(raw_child) if raw_child is not None else None,
        _int_value(raw_generation) if raw_generation is not None else 1,
        str(row["effect_error"]) if row.get("effect_error") is not None else None,
        _int_value(source_app) if source_app is not None else None,
        str(source_channel) if source_channel is not None else None,
        str(source_category) if source_category is not None else None,
        str(source_dept) if source_dept is not None else None,
    )
