"""本地与 CI 共用的测试分区、静态检查及廉价合同清单。"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

CRITICAL_MARKERS = ("property", "concurrency", "fault_injection", "authorization", "idempotency")
ISOLATED_EXTRA_NODES = frozenset(
    f"tests/test_auth_transition_integrity.py::{name}"
    for name in (
        "test_real_redis_wrong_type_does_not_block_pending_hash_tail",
        "test_real_redis_due_only_orphan_never_writes_lock_audit",
        "test_real_redis_pending_hash_persists_until_ack",
    )
)
# 实测占用整片的大用例独占 runner；其余用例仍自动分配，新增测试不会遗漏。
UNIT_COSTLY_NODES = frozenset({
    "tests/test_raw_spill_frames.py::test_fragmented_64mib_is_complete_too_large_not_truncated[1]",
})
POSTGRES_COSTLY_MODULES = frozenset({"tests/integration/test_idempotency_claim_lease_postgres.py"})
FRONTEND_CONTRACT_TESTS = ("tests/test_frontend_contract.py",)
GATE_CONTRACT_TESTS = (
    *FRONTEND_CONTRACT_TESTS,
    "tests/test_ci_workflows.py",
    "tests/test_ci_change_classifier.py",
    "tests/test_pre_vcs_gates.py",
    "tests/test_gate_execution.py",
    "tests/test_gate_evidence.py",
    "tests/test_coverage_gates.py",
    "tests/test_frontend_coverage_gates.py",
    "tests/test_operations_coverage.py",
    "tests/test_call_order.py",
    "tests/test_single_implementation.py",
    "tests/test_size_budget.py",
    "tests/test_any_budget.py",
    "tests/test_gate_scripts.py",
)
ORDINARY_ROOT_DOCS = frozenset({"README.md", "CONTRIBUTING.md"})
# 按职责拆分的大模块：逻辑模块 = 入口文件 + 登记的拆出文件（相对 backend/app）。
# 不变量片段、pipeline 覆盖率组与 vendor-live 受保护路径都按逻辑模块整体生效。
# 拆分时必须在此登记新文件；check_invariants 会拒绝未登记的同前缀新文件。
SPLIT_MODULE_PARTS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "api/web_messages.py": (
            "api/web_messages_queries.py",
            "api/web_messages_schemas.py",
        ),
        "core/auth/jwt.py": (
            "core/auth/jwt_codec.py",
            "core/auth/jwt_revocation.py",
            "core/auth/jwt_tokens.py",
        ),
        "core/auth/runtime.py": (
            "core/auth/runtime_passwords.py",
        ),
        "core/auth/service.py": (
            "core/auth/service_lua.py",
        ),
        "core/auth/users.py": (
            "core/auth/users_external.py",
            "core/auth/users_password_tokens.py",
        ),
        "services/callback_repository.py": (
            "services/callback_repository_admin.py",
            "services/callback_repository_delivery.py",
        ),
        "services/export_file.py": (
            "services/export_file_contracts.py",
        ),
        "services/import_repository.py": (
            "services/import_repository_contracts.py",
        ),
        "services/metrics.py": (
            "services/metrics_contracts.py",
        ),
        "services/ops_repository.py": (
            "services/ops_repository_queries.py",
        ),
        "services/pipeline.py": (
            "services/pipeline_acceptance.py",
            "services/pipeline_admission.py",
            "services/pipeline_commit.py",
            "services/pipeline_contracts.py",
            "services/pipeline_idempotency.py",
            "services/pipeline_sensitive_audit.py",
        ),
        "services/pipeline_repository.py": (
            "services/pipeline_repository_insert.py",
        ),
        "services/reply_ingest.py": (
            "services/reply_ingest_contracts.py",
        ),
        "services/report_ingest.py": (
            "services/report_ingest_alerts.py",
            "services/report_ingest_contracts.py",
        ),
        "services/report_repository.py": (
            "services/report_repository_apply.py",
            "services/report_repository_timeout.py",
        ),
        "services/security_daily_repository.py": (
            "services/security_daily_repository_delivery.py",
            "services/security_daily_repository_queries.py",
        ),
        "services/send_admission.py": (
            "services/send_admission_contracts.py",
        ),
        "services/send_inflight.py": (
            "services/send_inflight_reconcile.py",
        ),
        "services/uncertain_resolution.py": (
            "services/uncertain_resolution_decision.py",
            "services/uncertain_resolution_effects.py",
        ),
        "services/usage_ledger.py": (
            "services/usage_ledger_common.py",
            "services/usage_ledger_frequency.py",
            "services/usage_ledger_frequency_merge.py",
            "services/usage_ledger_frequency_subjects.py",
            "services/usage_ledger_projection.py",
            "services/usage_ledger_release.py",
        ),
        "settings.py": (
            "settings_validators.py",
        ),
        "tasks/send.py": (
            "tasks/send_contracts.py",
            "tasks/send_error_handling.py",
        ),
        "tasks/send_repository.py": (
            "tasks/send_repository_contracts.py",
            "tasks/send_repository_attempt.py",
            "tasks/send_repository_attempt_records.py",
            "tasks/send_repository_failover.py",
            "tasks/send_repository_payload.py",
            "tasks/send_repository_split.py",
        ),
    }
)
# 与入口同前缀、但早于拆分就独立存在的模块，不属于对应逻辑模块。
SPLIT_MODULE_UNRELATED = frozenset(
    {
        "services/metrics_repository.py",
        "services/pipeline_repository.py",
        "services/send_admission_repository.py",
    }
)

# 受控源码与运维脚本体积预算例外（size_budget.py）：新文件 .vue ≤600 行、其余 ≤800 行。
# 存量超限文件按 max(1000, D122 当时行数) 或纳管当时精确行数封顶；上限只许下调，
# 文件回到默认上限内时必须删除条目。新增条目需要写明理由并经评审。
_CSS_LAYER_CONTRACT = "样式分层契约：每页一个分片，跨页共享组只在 shared.css"
_OPS_SCRIPT_OVERSIZE = "运维控制脚本存量超限，只许下调、回落即删"
SIZE_BUDGET_EXCEPTIONS: Mapping[str, tuple[int, str]] = MappingProxyType(
    {
        "deploy/scripts/lifecycle_manager.py": (2163, _OPS_SCRIPT_OVERSIZE),
        "deploy/scripts/release_manager_activation.py": (2084, _OPS_SCRIPT_OVERSIZE),
        "deploy/scripts/release_manager_recovery.py": (2080, _OPS_SCRIPT_OVERSIZE),
        "deploy/scripts/release_manager_bundle.py": (2033, _OPS_SCRIPT_OVERSIZE),
        "deploy/scripts/storage_preflight.py": (1752, _OPS_SCRIPT_OVERSIZE),
        "deploy/scripts/install_production_host_assets.py": (1657, _OPS_SCRIPT_OVERSIZE),
        "frontend/src/styles/workspace/shared.css": (1612, _CSS_LAYER_CONTRACT),
        "deploy/scripts/sync_standby.py": (1365, _OPS_SCRIPT_OVERSIZE),
        "deploy/scripts/prepare_runtime_secrets.py": (1290, _OPS_SCRIPT_OVERSIZE),
        "deploy/scripts/production_control_snapshot.py": (1222, _OPS_SCRIPT_OVERSIZE),
        "frontend/src/styles/theme/public-shell.css": (1216, _CSS_LAYER_CONTRACT),
        "deploy/scripts/collect_security_daily_evidence.py": (1197, _OPS_SCRIPT_OVERSIZE),
        "frontend/src/styles/workspace/send.css": (1000, _CSS_LAYER_CONTRACT),
        "frontend/src/styles/workspace/message-batch.css": (1000, _CSS_LAYER_CONTRACT),
        "deploy/scripts/restore_drill.py": (872, _OPS_SCRIPT_OVERSIZE),
        "deploy/scripts/production_host_preflight.py": (860, _OPS_SCRIPT_OVERSIZE),
        "deploy/scripts/release_manager.py": (841, _OPS_SCRIPT_OVERSIZE),
        "deploy/scripts/continuity_manager.py": (821, _OPS_SCRIPT_OVERSIZE),
    }
)

# backend/app 显式 Any 棘轮（any_budget.py，D123）：登记值必须等于当前计数，只许下调；
# 清零即删除条目。新文件不得使用显式 Any，新增条目或上调需经评审并写明理由。
EXPLICIT_ANY_BUDGET: Mapping[str, int] = MappingProxyType(
    {
        "backend/app/api/admin.py": 2,
        "backend/app/api/admin_step_up.py": 1,
        "backend/app/api/apps.py": 1,
        "backend/app/api/messages.py": 3,
        "backend/app/api/ops.py": 3,
        "backend/app/api/web_messages.py": 3,
        "backend/app/cli.py": 3,
        "backend/app/core/apikey.py": 2,
        "backend/app/core/audit.py": 4,
        "backend/app/core/auth/admin_authorization.py": 3,
        "backend/app/core/auth/admission.py": 1,
        "backend/app/core/auth/jwt_revocation.py": 2,
        "backend/app/core/auth/ldap_real.py": 7,
        "backend/app/core/auth/service.py": 9,
        "backend/app/core/auth/session_policy.py": 6,
        "backend/app/core/auth/session_policy_sync.py": 7,
        "backend/app/core/bounded_executor.py": 3,
        "backend/app/core/broker_authorization.py": 2,
        "backend/app/core/jobtrack.py": 2,
        "backend/app/core/redis_eval.py": 1,  # Lua EVAL 返回形状由各脚本决定
        "backend/app/core/runtime_resources.py": 3,
        "backend/app/core/worker_probe.py": 4,
        "backend/app/main.py": 1,
        "backend/app/services/admin_step_up.py": 1,
        "backend/app/services/anomaly_repository.py": 2,
        "backend/app/services/app_ratelimit_cutover.py": 2,
        "backend/app/services/auth_provider_repository.py": 2,
        "backend/app/services/blacklist.py": 4,
        "backend/app/services/callback_batch_event.py": 1,
        "backend/app/services/dashboard_repository.py": 1,
        "backend/app/services/dispatch_blacklist.py": 5,
        "backend/app/services/export.py": 1,
        "backend/app/services/ops_repository.py": 2,
        "backend/app/services/pipeline_acceptance.py": 1,
        "backend/app/services/pipeline_admission.py": 1,
        "backend/app/services/pipeline_idempotency.py": 2,
        "backend/app/services/raw_lease.py": 2,
        "backend/app/services/reconcile_repository.py": 1,
        "backend/app/services/reply_ingest.py": 1,
        "backend/app/services/reply_repository.py": 1,
        "backend/app/services/report_repository.py": 2,
        "backend/app/services/send_locks.py": 2,
        "backend/app/services/sensitive.py": 2,
        "backend/app/services/sign_management.py": 1,
        "backend/app/services/template_management.py": 1,
        "backend/app/services/uncertain_resolution.py": 2,
        "backend/app/services/vendor_review.py": 1,
        "backend/app/tasks/__init__.py": 1,
        "backend/app/tasks/anomaly.py": 1,
        "backend/app/tasks/imports.py": 3,
        "backend/app/tasks/send.py": 5,
        "backend/app/tasks/send_repository.py": 4,
        "backend/app/tasks/send_repository_attempt.py": 4,
        "backend/app/tasks/worker_probe.py": 1,
        "backend/app/vendor/zhihui.py": 22,
    }
)


def logical_module_files(entry: str) -> tuple[str, ...]:
    """返回逻辑模块的全部文件（相对 backend/app），入口在前。"""
    return (entry, *SPLIT_MODULE_PARTS.get(entry, ()))


def unregistered_split_siblings(
    app_files: frozenset[str],
    parts_map: Mapping[str, tuple[str, ...]] = SPLIT_MODULE_PARTS,
    unrelated: frozenset[str] = SPLIT_MODULE_UNRELATED,
) -> list[tuple[str, str]]:
    """返回 (sibling_rel, entry)：检测同目录同前缀但未登记进任何逻辑模块的拆分文件。"""
    all_registered = {
        item
        for other_entry, other_parts in parts_map.items()
        for item in (other_entry, *other_parts)
    } | set(unrelated)
    violations: list[tuple[str, str]] = []
    for entry in parts_map:
        parent = Path(entry).parent.as_posix()
        prefix = f"{Path(entry).stem}_"
        for candidate in sorted(app_files):
            cand_path = Path(candidate)
            if cand_path.parent.as_posix() != parent:
                continue
            if cand_path.name.startswith(prefix) and candidate not in all_registered:
                violations.append((candidate, entry))
    return violations


def isolated_node(nodeid: str) -> bool:
    """所有 integration 用例及显式真实 Redis 用例必须进入隔离依赖分区。"""
    return nodeid.startswith("tests/integration/") or nodeid in ISOLATED_EXTRA_NODES


def partition_name(kind: str, index: int, count: int) -> str:
    """单机入口保留原名，多机证据显式绑定分片编号与总数。"""
    if kind not in {"unit", "postgres"} or not 1 <= index <= count <= 16:
        raise ValueError("invalid backend partition")
    return kind if count == 1 else f"{kind}-{index}-of-{count}"


def partition_index(nodeid: str, kind: str, count: int) -> int:
    """数据库用例按模块隔离，普通用例按 nodeid 均分，新增测试自动入片。"""
    partition_name(kind, 1, count)
    key = nodeid.split("::", 1)[0] if kind == "postgres" else nodeid
    if kind == "unit" and count == 5:
        if nodeid in UNIT_COSTLY_NODES:
            return 5
        count = 4
    elif kind == "postgres" and count == 4:
        if key in POSTGRES_COSTLY_MODULES:
            return 4
        count = 3
    return int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big") % count + 1


def isolated_paths(root: Path) -> frozenset[str]:
    """从测试源树收集隔离文件，不依赖 shell 中易遗漏的文件枚举。"""
    return frozenset(
        [
            str(path.relative_to(root))
            for path in (root / "backend/tests/integration").glob("test_*.py")
        ]
        + [f"backend/{node.split('::')[0]}" for node in ISOLATED_EXTRA_NODES]
    )
