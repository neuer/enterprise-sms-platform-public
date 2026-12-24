"""业务安全域（Outbox/用量账本/租约围栏/厂商事件/退役发送）静态不变量检查。"""

from __future__ import annotations

import ast
import re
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
        ctx.root / "schema.sql",
        "ck_outbox_args_scalar_refs",
        "ck_outbox_args_no_pii",
        "ck_outbox_refs_no_pii",
        "'app.tasks.outbox.deliver_alert'",
    )
    compose = ctx.require_fragments(
        ctx.root / "deploy/docker-compose.yml",
        "outbox-dispatcher:",
        "command: python -m app.outbox_dispatcher",
        "migrate: { condition: service_completed_successfully }",
    )
    dispatcher_section = re.split(
        r"(?m)^  [a-zA-Z0-9_-]+:\s*$",
        compose.split("\n  outbox-dispatcher:", maxsplit=1)[-1],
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
        ctx.app / "core/transaction_locks.py",
        "pg_advisory_xact_lock_shared(",
        "pg_advisory_xact_lock(CAST(:namespace AS integer), 0)",
        "pg_advisory_xact_lock(hashtextextended(",
        "ORDER BY item",
    )
    ctx.require_fragments(
        ctx.app / "services/dispatch_blacklist.py",
        "await lock_transaction_keys(",
        "await lock_blacklist_subjects(",
    )
    ctx.require_fragments(
        ctx.app / "services/usage_ledger.py",
        "INSERT INTO usage_reservation",
        "await lock_transaction_keys(",
        "await _lock_projection_keys(",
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
        len(realtime) < 2 or actor not in realtime[1].split("context_domain='bulk'", maxsplit=1)[0]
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
    ctx.require_fragments(ctx.app / "services/pipeline/factory.py", "UsageLedgerService(")
    for relative in ("api/messages.py", "api/web_messages.py"):
        ctx.require_fragments(ctx.app / relative, "build_send_pipeline(")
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
        ctx.root / "schema.sql",
        "usage_projection_version_seq",
        "uk_usage_reservation_active_request",
        "ck_usage_request_key_no_pii",
        "release_event_id VARCHAR(192) UNIQUE",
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
        ctx.app / "services/export_reconcile.py",
        "mark_unreadable",
        "list_root_artifacts",
        "clear_file",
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


def check_retired_send_invariants(ctx: InvariantContext) -> None:
    """禁止恢复旧发送入口和调度，历史消费绑定与数据约束继续保留。"""

    for path, forbidden in (
        (ctx.root / "openapi.yaml", ("/api/v1/web/messages/import", "allow_market_api_bulk:")),
        (ctx.root / "deploy/docker-compose.yml", ("importdata", "/var/lib/sms/imports")),
        (ctx.app / "api/web_messages.py", ("UploadFile", "import_id:", "consent_confirmed:")),
        (ctx.app / "tasks/scheduler.py", ("dispatch_imports",)),
        (ctx.app / "core/broker_authorization.py", ("process_import", "dispatch_imports")),
        (ctx.app / "services/outbox.py", ("process_import", "dispatch_imports")),
        (
            ctx.app / "services/pipeline/contracts.py",
            (
                "import_reservation_id",
                "is_test:",
                "consent_confirmed:",
                "market_approval_threshold",
            ),
        ),
    ):
        if not path.is_file():
            ctx.fail(path, "退役边界文件缺失")
        elif any(fragment in path.read_text(encoding="utf-8") for fragment in forbidden):
            ctx.fail(path, "不得恢复号码包导入、试发或营销发送入口")
    ctx.require_fragments(
        ctx.root / "schema.sql",
        "CONSTRAINT ck_import_task_reservation_state",
        "CONSTRAINT uk_import_reservation_id",
        "CONSTRAINT uk_import_consumed_batch",
        "CONSTRAINT ck_import_parse_status",
        "CONSTRAINT ck_import_parse_source",
        "CONSTRAINT ck_import_parse_lease",
        "payload_purged_at TIMESTAMPTZ",
        "CONSTRAINT ck_outbox_retired_import_closed",
        "CONSTRAINT ck_batch_retired_send_terminal",
        "CONSTRAINT ck_sys_config_retired_send",
    )


def invalid_http_import(path: Path, text: str) -> bool:
    """通道 HTTP 统一经 transport，旧短信和回调白名单不扩域。"""
    if path.as_posix() in {
        "backend/app/vendor/zhihui.py",
        "backend/app/services/callback.py",
        "backend/app/services/alert.py",
        "backend/app/channels/transport.py",
    }:
        return False
    notify = path.as_posix().startswith(("backend/app/channels/", "backend/app/notify/"))
    blocked = {"httpx"}
    if notify:
        blocked.update(("urllib.request", "http.client", "aiohttp", "requests", "urllib3"))
    if not any(module.split(".")[0] in text for module in blocked):
        return False
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules = [node.module, *(f"{node.module}.{alias.name}" for alias in node.names)]
        else:
            continue
        if any(m == b or m.startswith(b + ".") for b in blocked for m in modules):
            return True
    return False


def phone_table_errors(schema: str) -> list[str]:
    """检查限定和未限定表名下的实际列，外键名和字符串不能代替列。"""
    errors: list[str] = []
    text = re.sub(r"/\*.*?\*/|--[^\n]*", "", schema, flags=re.S)
    text = re.sub(r"'(?:''|[^'])*'", "''", text)
    pattern = (
        r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
        r'(?:"?public"?\s*\.\s*)?"?(\w+)"?\s*\(([^;]+)\)'
    )
    for table, body in re.findall(pattern, text, re.I):
        fields = set(
            re.findall(
                r'(?:^|,)\s*"?(phone_enc|phone_hmac|phone_mask|key_version)"?\s+[\w"]',
                body.lower(),
            )
        )
        expected = {"phone_enc", "phone_hmac", "phone_mask", "key_version"}
        if table.lower() == "raw_vendor_log":
            if fields != {"key_version"} or not re.search(r"\bpayload_enc\s+bytea", body, re.I):
                errors.append("厂商原始响应只允许密文与版本，禁止另存手机号")
        elif table.lower() == "usage_frequency_alias":
            if fields != {"phone_hmac", "key_version"}:
                errors.append("频控 HMAC alias 只能保存不可逆索引与版本")
        elif (fields or table.lower() == "notify_sms_slot") and fields != expected:
            errors.append(f"表 {table} 的手机号四列不完整: {sorted(fields)}")
    return errors
