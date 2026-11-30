"""业务安全域（Outbox/用量账本/租约围栏/厂商事件/异步导入）静态不变量检查。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


class FailFn(Protocol):
    def __call__(self, path: Path, message: str, line: int | None = None) -> None: ...


class RequireFragmentsFn(Protocol):
    def __call__(self, path: Path, *fragments: str) -> str: ...


class LiteralStringFn(Protocol):
    def __call__(self, path: Path, name: str) -> str | None: ...


@dataclass(frozen=True)
class InvariantContext:
    root: Path
    app: Path
    fail: FailFn
    require_fragments: RequireFragmentsFn
    literal_string: LiteralStringFn


def check_outbox_invariants(ctx: InvariantContext) -> None:
    """锁定事务性 Outbox 的原子写、租约、无 PII 与发布生命周期。"""

    ctx.require_fragments(
        ctx.app / "services/outbox.py",
        "spec.task_name not in TASK_NAMES",
        '"app.tasks.outbox.deliver_alert"',
        "asyncio.create_task(maintain_lease())",
        'raise OutboxLeaseLost("outbox execution lease was lost")',
    )
    ctx.require_fragments(
        ctx.app / "services/outbox_repository.py",
        "FOR UPDATE SKIP LOCKED",
        "failure_count=failure_count+1",
        'state not in {"processing", "completed"}',
        "'outbox_retry','outbox_event'",
    )
    ctx.require_fragments(
        ctx.app / "services/outbox_queue.py",
        "task_id=str(event.event_id)",
        "args=[*event.args, str(event.event_id)]",
    )
    for relative in (
        "services/pipeline_repository.py",
        "services/approval_repository.py",
        "services/scheduling_repository.py",
        "services/callback_repository.py",
        "services/alert_repository.py",
    ):
        ctx.require_fragments(
            ctx.app / relative,
            "OutboxEventSpec",
            "enqueue_outbox(",
        )
    ctx.require_fragments(
        ctx.app / "api/ops.py",
        '"/outbox"',
        '"/outbox/{event_id}/retry"',
        "principal=claims.principal",
    )
    ctx.require_fragments(
        ctx.root / "backend/migrations/versions/0027_transactional_outbox.py",
        "ck_outbox_args_scalar_refs",
        "ck_outbox_args_no_pii",
        "ck_outbox_refs_no_pii",
        "'app.tasks.outbox.deliver_alert'",
        "REVOKE DELETE,TRUNCATE ON outbox_event FROM sms_app",
        "cannot downgrade transactional outbox with unfinished events",
    )
    compose = ctx.require_fragments(
        ctx.root / "deploy/docker-compose.yml",
        "outbox-dispatcher:",
        "command: python -m app.outbox_dispatcher",
        "migrate: { condition: service_completed_successfully }",
    )
    dispatcher_section = compose.split("  outbox-dispatcher:", maxsplit=1)[-1].split(
        "\n  mock-vendor:",
        maxsplit=1,
    )[0]
    if "redis:" in dispatcher_section:
        ctx.fail(
            ctx.root / "deploy/docker-compose.yml",
            "Outbox dispatcher 不得依赖 broker 才能启动",
        )
    for relative in (
        "deploy/sms-compose",
        "deploy/scripts/release_manager.py",
    ):
        ctx.require_fragments(ctx.root / relative, "outbox-dispatcher")


def check_usage_ledger_invariants(ctx: InvariantContext) -> None:
    """锁定用量事实、唯一释放、失败关闭和无 PII 恢复入口。"""

    ctx.require_fragments(
        ctx.app / "services/usage_ledger.py",
        "INSERT INTO usage_reservation",
        "pg_advisory_xact_lock",
        "state='release_requested'",
        "APPLY_PROJECTION_LUA",
        "current_version > incoming_version",
        "usage_frequency_alias",
        "'usage_projection_rebuild'",
        '"subject_id": str(row["subject_id"])',
        "_list_active_frequency_entry_refs",
        "_write_expired_canonical_tombstone",
        "_apply_release_projection_changes",
        "if drift.mismatches:",
        "RECONCILE_REBUILD_ACTOR",
        "recover_orphans()",
        "measure_drift()",
    )
    actor = ctx.literal_string(ctx.app / "services/usage_ledger.py", "RECONCILE_REBUILD_ACTOR")
    schema = ctx.require_fragments(ctx.root / "schema.sql", "enforce_live_audit_principal")
    start = schema.find("CREATE OR REPLACE FUNCTION enforce_live_audit_principal()")
    end = schema.find("REVOKE ALL ON FUNCTION enforce_live_audit_principal()")
    function = schema[start:end] if start >= 0 and end > start else ""
    realtime = function.split("context_domain='realtime'", maxsplit=1)
    bulk = function.split("context_domain='bulk'", maxsplit=1)
    if actor and (
        len(realtime) < 2
        or actor not in realtime[1].split("context_domain='bulk'", maxsplit=1)[0]
    ):
        ctx.fail(
            ctx.root / "schema.sql",
            "用量巡检重建 actor 未进入 realtime/sms_send 系统审计白名单",
        )
    if actor and (len(bulk) < 2 or actor not in bulk[1]):
        ctx.fail(
            ctx.root / "schema.sql",
            "用量巡检重建 actor 未进入 bulk/sms_send 系统审计白名单",
        )
    ctx.require_fragments(
        ctx.app / "services/pipeline.py",
        "UsageLedgerPort",
        "usage_reservation_id=acceptance.usage_reservation_id",
        "hmac_aliases=frequency_aliases_by_active",
        'await self._release_usage(acceptance, "idempotent-reuse")',
    )
    for relative in ("api/messages.py", "api/web_messages.py"):
        ctx.require_fragments(ctx.app / relative, "UsageLedgerService(")
    ctx.require_fragments(
        ctx.app / "services/pipeline_repository.py",
        "commit_usage_reservation(",
        "usage_reservation_id",
    )
    for relative in ("services/approval_repository.py", "services/scheduling_repository.py"):
        ctx.require_fragments(ctx.app / relative, "request_usage_release_for_batch(")
    ctx.require_fragments(
        ctx.app / "tasks/usage_projection.py",
        '@tracked_job("reconcile_usage_projection", expect_interval_s=300)',
        "reconcile_usage_facts(",
    )
    ctx.require_fragments(
        ctx.root / "backend/migrations/versions/0028_usage_fact_ledger.py",
        "usage_projection_version_seq",
        "uk_usage_reservation_active_request",
        "ck_usage_request_key_no_pii",
        "release_event_id VARCHAR(192) UNIQUE",
        "cannot downgrade usage fact ledger with active reservations",
    )
    ctx.require_fragments(ctx.root / "openapi.yaml", "USAGE_PROJECTION_UNAVAILABLE")
    ctx.require_fragments(
        ctx.root / "docs/runbooks/usage-ledger-recovery.md",
        "usage-projection-rebuild",
        "不得扩展为手机号、密文、HMAC",
        "确认漂移后按事实表执行版本化绝对覆盖",
    )


def check_worker_fencing_invariants(ctx: InvariantContext) -> None:
    """callback/export 长任务必须由 UUID 租约和 CAS 保护。"""

    ctx.require_fragments(
        ctx.root / "schema.sql",
        "CREATE TABLE worker_lease_event",
        "CONSTRAINT chk_cb_lease_pair",
        "CONSTRAINT chk_export_lease_pair",
        "uk_callback_task_event_id",
    )
    ctx.require_fragments(
        ctx.app / "services/callback_repository.py",
        "lease_id=:lease_id AND lease_expires_at>now()",
        '"heartbeat_lost"',
        '"fencing_miss"',
    )
    ctx.require_fragments(
        ctx.app / "services/callback.py",
        '"event_id": str(material.task.event_id)',
        '"X-Sms-Event-Id": str(material.task.event_id)',
    )
    ctx.require_fragments(
        ctx.app / "services/export_repository.py",
        "lease_id=:lease_id",
        "lease_expires_at>now()",
        "raise ExportLeaseLost",
    )
    ctx.require_fragments(
        ctx.app / "services/export_file.py",
        'f"export-{task_id}-{token}.part"',
        'f"export-{task_id}-{token}.smsx"',
        "fsync_directory",
        "verify_ready",
    )
    ctx.require_fragments(
        ctx.app / "services/file_durability.py",
        "def fsync_directory",
        "os.fsync",
        "os.replace",
        "mark_done",
    )
    ctx.require_fragments(
        ctx.app / "services/import_file.py",
        "fsync_directory",
    )
    ctx.require_fragments(
        ctx.app / "services/export_reconcile.py",
        "mark_unreadable",
        "list_root_artifacts",
        "clear_file",
    )
    ctx.require_fragments(
        ctx.root / "backend/migrations/versions/0029_worker_fencing_leases.py",
        'revision = "0029_worker_fencing_leases"',
        "cannot downgrade worker fencing with lease evidence",
    )


def check_vendor_event_invariants(ctx: InvariantContext) -> None:
    """report/reply 事实必须由数据库去重且报告投影单调。"""

    ctx.require_fragments(
        ctx.root / "schema.sql",
        "CREATE TABLE report_event (",
        "CREATE TABLE report_event_projection (",
        "CREATE TABLE reply_event (",
        "report_event, reply_event, worker_lease_event, audit_log",
        "GRANT INSERT, DELETE ON callback_report_event TO sms_send",
        "GRANT INSERT, UPDATE, DELETE ON callback_task TO sms_send",
    )
    ctx.require_fragments(
        ctx.app / "services/report_repository.py",
        "ON CONFLICT(event_key) DO NOTHING",
        "report_event_projection",
        "report_event_key=CAST(:event_key AS char(64))",
        "if not changed:",
    )
    ctx.require_fragments(
        ctx.app / "services/reply_repository.py",
        "INSERT INTO reply_event",
        "ON CONFLICT(event_key) DO NOTHING",
        "FROM event_insert",
    )
    ctx.require_fragments(
        ctx.app / "services/reply_ingest.py",
        "hmac_candidates[min(hmac_candidates)]",
        "reply_time.astimezone(UTC)",
    )
    ctx.require_fragments(
        ctx.root / "backend/migrations/versions/0030_vendor_event_facts.py",
        'revision = "0030_vendor_event_facts"',
        "cannot downgrade vendor event facts with ingested evidence",
    )
    ctx.require_fragments(
        ctx.app / "services/vendor_event_audit.py",
        "find_legacy_reply_duplicates",
        "raw_id IS NULL",
        "phone_masks",
    )
    ctx.require_fragments(
        ctx.root / "docs/runbooks/vendor-event-dedup-repair.md",
        "vendor-event-duplicate-audit",
        "DELETE FROM sms_reply",
        "reply_event",
        "ROLLBACK",
    )


def check_import_reservation_invariants(ctx: InvariantContext) -> None:
    """导入包必须先预留，并在批次事务内固化唯一消费批次。"""

    ctx.require_fragments(
        ctx.app / "services/import_repository.py",
        "class ImportReservation",
        "FOR UPDATE OF t",
        "state='reserved'",
        "reservation_expires_at>now()",
        "state='consumed'",
        "consumed_batch_id=:batch_id",
    )
    ctx.require_fragments(
        ctx.app / "services/pipeline_repository.py",
        "consume_import_reservation",
        "command.import_reservation_id",
    )
    ctx.require_fragments(
        ctx.root / "backend/migrations/versions/0031_import_reservation_state.py",
        'revision = "0031_import_reservation_state"',
        "cannot downgrade import reservation state with active evidence",
    )
    ctx.require_fragments(
        ctx.root / "schema.sql",
        "CONSTRAINT ck_import_task_reservation_state",
        "CONSTRAINT uk_import_reservation_id",
        "CONSTRAINT uk_import_consumed_batch",
        "idx_import_reservation_expiry",
        "payload_purged_at TIMESTAMPTZ",
    )


def check_async_import_invariants(ctx: InvariantContext) -> None:
    """上传只登记密文源，worker 以租约分块解析且可崩溃恢复。"""

    ctx.require_fragments(
        ctx.app / "api/web_messages.py",
        "status_code=202",
        "parser.preflight",
        "codec.stage",
        "repository.attach_source",
    )
    ctx.require_fragments(
        ctx.app / "services/import_repository.py",
        "parse_status='processing'",
        "parse_lease_id=:lease_id",
        "parse_lease_expires_at>now()",
        "ON CONFLICT(import_task_id,phone_hmac) DO NOTHING",
    )
    ctx.require_fragments(
        ctx.app / "tasks/imports.py",
        "run_bounded",
        "append_parse_batch",
        "release_parse",
        'tracked_job("dispatch_imports", expect_interval_s=30)',
    )
    ctx.require_fragments(
        ctx.root / "backend/migrations/versions/0032_async_import_runtime.py",
        'revision = "0032_async_import_runtime"',
        "cannot downgrade async import runtime with staged evidence",
    )
    ctx.require_fragments(
        ctx.root / "schema.sql",
        "CONSTRAINT ck_import_parse_status",
        "CONSTRAINT ck_import_parse_source",
        "CONSTRAINT ck_import_parse_lease",
        "idx_import_parse_due",
    )
