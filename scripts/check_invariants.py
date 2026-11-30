#!/usr/bin/env python3
"""对可静态判定的工程硬规则做失败即退出检查。"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import check_invariants_domains as _domains  # noqa: E402
from any_budget import ANY_ROOT, any_budget_violations, collect_any_counts  # noqa: E402
from gate_policy import (  # noqa: E402
    EXPLICIT_ANY_BUDGET,
    SIZE_BUDGET_EXCEPTIONS,
    SPLIT_MODULE_PARTS,
    logical_module_files,
    unregistered_split_siblings,
)
from single_implementation import (  # noqa: E402
    billing_literal_lines,
    celery_task_tracking,
    scheduled_task_names,
    success_rate_lines,
    template_placeholder_lines,
    untracked_scheduled_tasks,
)
from size_budget import BUDGET_ROOTS, collect_sizes, size_budget_violations  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"
errors: list[str] = []

_DEPLOY_LOGICAL_GLOBS: dict[str, str] = {
    "release_manager.py": "release_manager_*.py",
    "initialize_production_storage.py": "initialize_production_storage_*.py",
    "prepare_runtime_secrets.py": "prepare_runtime_secrets_*.py",
    "restore_drill.py": "restore_drill_*.py",
}


def fail(path: Path, message: str, line: int | None = None) -> None:
    rel = path.relative_to(ROOT)
    suffix = f":{line}" if line else ""
    errors.append(f"{rel}{suffix}: {message}")


def dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = dotted_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Call):
        return dotted_name(node.func)
    return ""


def read_logical_module(path: Path) -> str:
    """读取逻辑模块全文：已登记拆分的入口按入口 + 拆出文件拼接。"""

    deploy_scripts = ROOT / "deploy" / "scripts"
    if path.parent == deploy_scripts and path.name in _DEPLOY_LOGICAL_GLOBS:
        parts = [path, *sorted(deploy_scripts.glob(_DEPLOY_LOGICAL_GLOBS[path.name]))]
        return "\n".join(part.read_text(encoding="utf-8") for part in parts if part.is_file())
    if not path.is_relative_to(APP):
        return path.read_text(encoding="utf-8")
    entry = path.relative_to(APP).as_posix()
    return "\n".join(
        (APP / part).read_text(encoding="utf-8") for part in logical_module_files(entry)
    )


def require_fragments(path: Path, *fragments: str) -> str:
    """要求关键安全边界继续保留，返回源文本供顺序检查。"""

    try:
        source = read_logical_module(path)
    except OSError:
        fail(path, "关键边界文件缺失")
        return ""
    for fragment in fragments:
        if fragment not in source:
            fail(path, f"关键边界不变量缺失: {fragment}")
    return source


def literal_string(path: Path, name: str) -> str | None:
    """读取模块级字符串常量；禁止动态拼接。已登记拆分的入口在逻辑模块内唯一定义。"""

    parts = (
        [APP / part for part in logical_module_files(path.relative_to(APP).as_posix())]
        if path.is_relative_to(APP)
        else [path]
    )
    found: list[ast.expr | None] = []
    for part in parts:
        try:
            tree = ast.parse(part.read_text(encoding="utf-8"), filename=str(part))
        except (OSError, SyntaxError) as exc:
            fail(path, f"无法读取字符串常量定义: {type(exc).__name__}")
            return None
        for node in tree.body:
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id == name for target in targets):
                found.append(node.value)
    if not found:
        fail(path, f"缺少字符串常量 {name}")
        return None
    if len(found) > 1:
        fail(path, f"{name} 在逻辑模块内只能定义一次")
        return None
    value = found[0]
    if isinstance(value, ast.Constant) and type(value.value) is str:
        return value.value
    fail(path, f"{name} 必须是模块级字符串常量")
    return None


def check_vendor_live_invariants() -> None:
    """真实联调已下线：锁定厂商调用边界，并防止联调入口、挂载与契约被恢复。"""

    settings = require_fragments(
        APP / "settings.py",
        "development/test requires VENDOR_MOCK=1",
        "production requires DEBUG=0, AUTH_MOCK=0 and VENDOR_MOCK=0",
    )
    if "vendor_secret_name:" in settings or "vendor_secret_key:" in settings:
        fail(APP / "settings.py", "厂商凭据不得成为环境变量值字段")
    if "def vendor_live_test(" in settings:
        fail(APP / "settings.py", "真实联调模式已下线，不得恢复非生产环境直连真实厂商的开关")
    for retired in (
        "api/vendor_test.py",
        "api/vendor_control_ready.py",
        "services/vendor_control_client.py",
        "services/vendor_control_state.py",
        "services/vendor_test_budget.py",
        "services/vendor_test_guard.py",
        "services/vendor_test_operation.py",
        "services/vendor_test_operation_repository.py",
        "services/vendor_test_recipient.py",
        "services/vendor_test_recipient_repository.py",
        "services/vendor_test_uat.py",
    ):
        if (APP / retired).exists():
            fail(APP / retired, "真实联调功能已下线，不得恢复该模块")
    for relative in ("main.py", "api/messages.py"):
        source = require_fragments(APP / relative)
        for forbidden in ("vendor_test", "uat-send"):
            if forbidden in source:
                fail(APP / relative, f"真实联调入口已下线，不得恢复 {forbidden}")

    worker = require_fragments(
        APP / "tasks/send.py",
        "_preflight_before_invoke(chunk, lane, vendor_id)",
        "_token(lane, vendor_id)",
        "claim_submission(",
        "_gateway_for(vendor_id)",
        "gateway.send(",
    )
    if worker and not (
        worker.index("_token(lane, vendor_id)") < worker.index("gateway.send(")
    ):
        fail(APP / "tasks/send.py", "worker 必须先取令牌并完成预检再调用厂商")

    billing_path = APP / "services/billing.py"
    for path in APP.rglob("*.py"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name in {"calculate_segments", "calculate_quota_cost"}
                and path != billing_path
            ):
                fail(path, "计费条计算只能在 services/billing.py 定义", node.lineno)
    require_fragments(APP / "services/pipeline.py", "from app.services.billing import")

    require_fragments(
        APP / "vendor/codes.py",
        '1010: _policy("IP 校验未通过", alert_level="crit")',
        "pause_queues=True",
        'alert_level="crit"',
    )

    schema_source = (ROOT / "schema.sql").read_text(encoding="utf-8")
    if re.search(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?vendor_test_", schema_source, re.I):
        fail(ROOT / "schema.sql", "真实联调专用表已退役，禁止恢复 vendor_test_* 库表")

    compose = require_fragments(
        ROOT / "deploy/docker-compose.yml",
        "mock-vendor:",
        "profiles: [dev]",
    )
    if compose.count("profiles: [dev]") < 1:
        fail(ROOT / "deploy/docker-compose.yml", "mock-vendor 只允许出现在 dev profile")
    if "docker.sock" in compose:
        fail(ROOT / "deploy/docker-compose.yml", "API/worker 禁止挂载宿主 Docker Socket")
    for retired_mount in ("/run/vendor-test", "/run/vendor-control"):
        if retired_mount in compose:
            fail(ROOT / "deploy/docker-compose.yml", f"已下线的联调挂载不得恢复: {retired_mount}")
    if re.search(
        r"^\s*-\s+.*?/run/sms-platform/secrets",
        compose,
        flags=re.MULTILINE,
    ):
        fail(ROOT / "deploy/docker-compose.yml", "API/worker 禁止挂载宿主运行密钥目录")

    openapi = require_fragments(ROOT / "openapi.yaml")
    for forbidden in ("/vendor-test/", "/messages/uat-send", "CredentialEnvelopeModel"):
        if forbidden in openapi:
            fail(ROOT / "openapi.yaml", f"真实联调接口已下线，契约不得恢复 {forbidden}")

    update_contract = require_fragments(
        ROOT / "deploy/scripts/protected_path_policy.py",
        "VENDOR_LIVE_PROTECTED_EXACT",
        "deploy/scripts/vendor_test_",
        "deploy/scripts/test_update_",
        "deploy/scripts/test_secure_access_",
    )
    for high_risk_path in (
        "backend/app/api/messages.py",
        "backend/app/api/vendor_test.py",
        "backend/app/api/web_messages.py",
        "backend/app/cli.py",
        "backend/app/main.py",
        "backend/app/settings.py",
        "backend/app/services/pipeline.py",
        "backend/app/services/reconcile_repository.py",
        "backend/app/services/vendor_control_client.py",
        "backend/app/services/vendor_control_state.py",
        "backend/app/vendor/zhihui.py",
        "backend/app/vendor/codes.py",
        "backend/app/tasks/send.py",
        "backend/app/tasks/reconcile.py",
        "backend/app/services/billing.py",
        "backend/app/services/vendor_test_guard.py",
        "backend/app/services/vendor_test_budget.py",
        "backend/app/services/vendor_test_operation.py",
        "backend/app/services/vendor_test_operation_repository.py",
        "backend/app/services/vendor_test_pause.py",
        "backend/app/services/vendor_test_recipient.py",
        "backend/app/services/vendor_test_recipient_repository.py",
        "backend/app/services/vendor_test_step_up.py",
        "backend/app/services/vendor_test_uat.py",
        "backend/app/tasks/send_repository.py",
        "backend/migrations/versions/0016_vendor_live_test_budget.py",
        "backend/migrations/versions/0017_vendor_test_web_console.py",
        "backend/migrations/versions/0018_vendor_test_operation_vendor_code.py",
        "backend/migrations/versions/0019_vendor_test_recipient_hmac_alias.py",
        "backend/vendor_control_protocol.py",
        "backend/vendor_control_protocol.pyi",
        "deploy/scripts/install_vendor_credentials.py",
        "deploy/scripts/vendor_control_agent.py",
        "deploy/scripts/vendor_control_journal.py",
        "deploy/scripts/vendor_control_protocol.py",
        "deploy/scripts/vendor_credential_store.py",
        "deploy/scripts/vendor_control_reload.py",
        "deploy/scripts/vendor_seal_sessions.py",
        "deploy/systemd/vendor-control-agent.service",
        "deploy/scripts/install_test_secure_access.py",
        "deploy/scripts/test_secure_access_contract.py",
        "deploy/scripts/test_secure_access_manager.py",
        "deploy/scripts/test_secure_access_runtime.py",
        "deploy/scripts/cloudflare_tunnel_manager.py",
        "deploy/systemd/sms-platform-test-secure-access.service",
        "deploy/systemd/sms-platform-cloudflare-tunnel.service",
        "deploy/sms-compose",
        "scripts/check_invariants.py",
        "scripts/check_invariants_domains.py",
        "scripts/classify_ci_changes.py",
        "frontend/src/api/admin.ts",
        "frontend/src/components/VendorCredentialDialog.vue",
        "frontend/src/components/VendorTestConsole.vue",
        "frontend/src/components/VendorTestRecipientDialog.vue",
        "frontend/src/components/VendorTestUatPanel.vue",
        "frontend/src/lib/vendorSeal.ts",
        "frontend/src/views/ConfigView.vue",
        "openapi.yaml",
        "schema.sql",
        "deploy/docker-compose.yml",
    ):
        covered_by_secure_prefix = (
            high_risk_path.startswith("deploy/scripts/test_secure_access_")
            and "deploy/scripts/test_secure_access_" in update_contract
        )
        if high_risk_path not in update_contract and not covered_by_secure_prefix:
            fail(
                ROOT / "deploy/scripts/protected_path_policy.py",
                f"vendor-live 保护清单缺少高风险路径 {high_risk_path}",
            )

    wrapper = require_fragments(
        ROOT / "deploy/sms-compose",
        "validate_production_launch()",
        '"$seen_debug" != 1 || "$env_debug" != 0',
        '"$seen_auth_mock" != 1 || "$env_auth_mock" != 0',
        '"$seen_vendor_mock" != 1 || "$env_vendor_mock" != 0',
        "reject_production_control_plane test-update",
    )
    for retired in ("vendor-test", "secure-access", "cloudflare-tunnel", "vendor-agent-preflight"):
        if retired in wrapper:
            fail(ROOT / "deploy/sms-compose", f"已退役的测试主机控制入口不得恢复: {retired}")
    update_dispatch = wrapper.split("dispatch_test_update()", maxsplit=1)[-1].split(
        "run_locked_operation()", maxsplit=1
    )[0]
    for forbidden in ("restore", "rollback", "mock-vendor", "reset --hard", "down -v"):
        if forbidden in update_dispatch:
            fail(ROOT / "deploy/sms-compose", f"快速更新包装器禁止 {forbidden}")
    require_fragments(
        ROOT / "scripts/classify_ci_changes.py",
        "protected_change_category",
        'VENDOR_LIVE: RuleResult = (True, True, True, True, "vendor-live")',
        'FRONTEND_SECURITY: RuleResult = (False, True, False, True, "frontend-security")',
        "--name-status",
        "--find-renames",
        "--find-copies-harder",
    )
    require_fragments(
        ROOT / "deploy/scripts/protected_path_policy.py",
        "VENDOR_LIVE_PROTECTED_EXACT",
        "def protected_change_category(",
        "BACKEND_CRITICAL_DOMAINS",
        "FRONTEND_SECURITY_DOMAINS",
        "REVIEWED_ORDINARY_EXACT",
        "REVIEWED_ORDINARY_REASONS",
        "REQUIRED_TRACKED_SOURCE_TREES",
        "REQUIRED_TRACKED_ROOT_GLOBS",
        "def security_domain_category(",
        "def unclassified_tracked_source_paths(",
        "def render_codeowners(",
    )
    require_fragments(
        ROOT / "scripts/verify_release.sh",
        "--severity HIGH,CRITICAL",
        "--exit-code 1",
    )


_CTX = _domains.InvariantContext(
    root=ROOT,
    app=APP,
    fail=fail,
    require_fragments=require_fragments,
    literal_string=literal_string,
)


def check_outbox_invariants() -> None:
    _domains.check_outbox_invariants(_CTX)


def check_usage_ledger_invariants() -> None:
    _domains.check_usage_ledger_invariants(_CTX)


def check_worker_fencing_invariants() -> None:
    _domains.check_worker_fencing_invariants(_CTX)


def check_vendor_event_invariants() -> None:
    _domains.check_vendor_event_invariants(_CTX)


def check_import_reservation_invariants() -> None:
    _domains.check_import_reservation_invariants(_CTX)


def check_async_import_invariants() -> None:
    _domains.check_async_import_invariants(_CTX)


def check_size_budget() -> None:
    """受控源码与脚本体积预算：新文件不得超限，登记的存量超限文件只许缩小。"""

    paths = [
        path.relative_to(ROOT).as_posix()
        for prefix, suffixes in BUDGET_ROOTS
        for path in (ROOT / prefix).rglob("*")
        if path.is_file() and path.name.endswith(suffixes)
    ]
    for path, message in size_budget_violations(
        collect_sizes(ROOT, paths), SIZE_BUDGET_EXCEPTIONS
    ):
        fail(ROOT / path, message)


def check_any_budget() -> None:
    """backend/app 显式 Any 棘轮：新文件不得使用，登记的存量计数只许下调。"""

    paths = [path.relative_to(ROOT).as_posix() for path in (ROOT / ANY_ROOT).rglob("*.py")]
    for path, message in any_budget_violations(
        collect_any_counts(ROOT, paths), EXPLICIT_ANY_BUDGET
    ):
        fail(ROOT / path, message)


def check_split_module_registry() -> None:
    """拆分模块的登记表必须与磁盘一致，且拆出文件继承入口的 vendor-live 保护。"""

    sys.path.insert(0, str(ROOT / "deploy" / "scripts"))
    from protected_path_policy import protected_change_category  # noqa: E402

    registry = ROOT / "scripts" / "gate_policy.py"
    app_files = frozenset(p.relative_to(APP).as_posix() for p in APP.rglob("*.py"))
    for entry, parts in SPLIT_MODULE_PARTS.items():
        entry_path = APP / entry
        if not entry_path.is_file():
            fail(registry, f"拆分模块入口不存在: {entry}")
            continue
        prefix = f"{entry_path.stem}_"
        for part in parts:
            part_path = APP / part
            if part_path.parent != entry_path.parent or not part_path.name.startswith(prefix):
                fail(registry, f"拆出文件必须与入口同目录且以 {prefix} 开头: {part}")
            if not part_path.is_file():
                fail(registry, f"登记的拆出文件不存在: {part}")
        if protected_change_category(f"backend/app/{entry}") == "vendor-live":
            for part in parts:
                if protected_change_category(f"backend/app/{part}") != "vendor-live":
                    fail(
                        ROOT / "deploy/scripts/protected_path_policy.py",
                        f"vendor-live 入口拆出的文件未进入 vendor-live 保护: {part}",
                    )
    for relative, entry in unregistered_split_siblings(app_files):
        fail(APP / relative, f"拆分文件未登记到 gate_policy.SPLIT_MODULE_PARTS[{entry!r}]")


def check_protected_path_policy_invariants() -> None:
    """安全域 manifest 必须是分类与 CODEOWNERS 的同一来源。"""

    import subprocess

    sys.path.insert(0, str(ROOT / "deploy" / "scripts"))
    from protected_path_policy import (  # noqa: E402
        BACKEND_CRITICAL_DOMAINS,
        FRONTEND_SECURITY_DOMAINS,
        REQUIRED_TRACKED_ROOT_GLOBS,
        REQUIRED_TRACKED_SOURCE_TREES,
        REVIEWED_ORDINARY_EXACT,
        REVIEWED_ORDINARY_REASONS,
        parse_codeowners_patterns,
        render_codeowners,
        required_codeowners_patterns,
        unclassified_tracked_source_paths,
    )

    codeowners_path = ROOT / ".github" / "CODEOWNERS"
    codeowners = require_fragments(codeowners_path, *required_codeowners_patterns())
    if codeowners != render_codeowners():
        fail(codeowners_path, "CODEOWNERS 必须由 protected_path_policy.render_codeowners 逐字生成")
    try:
        parsed = parse_codeowners_patterns(codeowners)
    except ValueError as exc:
        fail(codeowners_path, str(exc))
        parsed = ()
    if parsed != required_codeowners_patterns():
        fail(codeowners_path, "CODEOWNERS 规则与安全域 manifest 双向不一致")
    if "backend/app/" not in BACKEND_CRITICAL_DOMAINS:
        fail(
            ROOT / "deploy" / "scripts" / "protected_path_policy.py",
            "backend/app/ 必须是 backend-critical 默认域",
        )
    if "frontend/src/views/" not in FRONTEND_SECURITY_DOMAINS:
        fail(
            ROOT / "deploy" / "scripts" / "protected_path_policy.py",
            "frontend/src/views/ 必须是 frontend-security 默认域",
        )
    if "frontend/src/components/" not in FRONTEND_SECURITY_DOMAINS:
        fail(
            ROOT / "deploy" / "scripts" / "protected_path_policy.py",
            "frontend/src/components/ 必须是 frontend-security 默认域",
        )
    if "frontend/src/*.ts" not in FRONTEND_SECURITY_DOMAINS:
        fail(
            ROOT / "deploy" / "scripts" / "protected_path_policy.py",
            "frontend/src/*.ts 必须是 frontend-security 默认域",
        )
    if "frontend/src/*.vue" not in FRONTEND_SECURITY_DOMAINS:
        fail(
            ROOT / "deploy" / "scripts" / "protected_path_policy.py",
            "frontend/src/*.vue 必须是 frontend-security 默认域",
        )
    if REQUIRED_TRACKED_ROOT_GLOBS != ("frontend/src/*.ts", "frontend/src/*.vue"):
        fail(
            ROOT / "deploy" / "scripts" / "protected_path_policy.py",
            "反向枚举必须独立覆盖 Frontend 根目录 *.ts 与 *.vue",
        )
    required_prefixes = {prefix for prefix, _suffixes in REQUIRED_TRACKED_SOURCE_TREES}
    if required_prefixes != {
        "backend/app/",
        "frontend/src/views/",
        "frontend/src/components/",
    }:
        fail(
            ROOT / "deploy" / "scripts" / "protected_path_policy.py",
            "反向枚举树必须独立覆盖 backend/app/、frontend/src/views/ 与 frontend/src/components/",
        )
    policy_source = (ROOT / "deploy" / "scripts" / "protected_path_policy.py").read_text(
        encoding="utf-8"
    )
    if "_BACKEND_CRITICAL_PROTECTED_EXACT" in policy_source:
        fail(
            ROOT / "deploy" / "scripts" / "protected_path_policy.py",
            "禁止继续用 exact allowlist 作为 backend-critical 分类来源",
        )
    try:
        completed = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "-z"],
            check=True,
            capture_output=True,
        )
        tracked = [item.decode("utf-8") for item in completed.stdout.split(b"\0") if item]
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        fail(ROOT / "deploy" / "scripts" / "protected_path_policy.py", "无法枚举受跟踪文件")
        return
    missing = unclassified_tracked_source_paths(tracked)
    if missing:
        fail(
            ROOT / "deploy" / "scripts" / "protected_path_policy.py",
            f"tracked source 存在未归类路径: {missing[:8]}",
        )
    for relative, reason in REVIEWED_ORDINARY_REASONS.items():
        if relative not in tracked:
            fail(
                ROOT / "deploy" / "scripts" / "protected_path_policy.py",
                f"显式降级路径已不存在: {relative}",
            )
        if not reason.strip():
            fail(
                ROOT / "deploy" / "scripts" / "protected_path_policy.py",
                f"显式降级缺少理由: {relative}",
            )
    if frozenset(REVIEWED_ORDINARY_REASONS) != REVIEWED_ORDINARY_EXACT:
        fail(
            ROOT / "deploy" / "scripts" / "protected_path_policy.py",
            "REVIEWED_ORDINARY_EXACT 必须与理由表同源",
        )


def check_single_implementation_invariants() -> None:
    """计费、成功率、模板占位只允许单点实现；调度表中的每个 beat 任务都必须被追踪。"""

    single_homes = (
        (billing_literal_lines, APP / "services" / "billing.py", "计费条口径只允许在 billing.py"),
        (success_rate_lines, APP / "services" / "stats.py", "成功率口径只允许在 stats.py"),
        (
            template_placeholder_lines,
            APP / "services" / "template.py",
            "平台占位 {n} 解析只允许在 template.py",
        ),
    )
    tasks: dict[str, tuple[int, bool]] = {}
    for path in sorted(APP.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        try:
            for finder, home, message in single_homes:
                if path != home:
                    for line in finder(source):
                        fail(path, message, line)
            if path.parent == APP / "tasks":
                tasks.update(celery_task_tracking(source))
        except SyntaxError:
            continue
    scheduler = APP / "tasks" / "scheduler.py"
    scheduled = scheduled_task_names(scheduler.read_text(encoding="utf-8"))
    if not scheduled:
        fail(scheduler, "无法从 beat 启动调度表解析任务名")
    missing, untracked = untracked_scheduled_tasks(scheduled, tasks)
    for name in missing:
        fail(scheduler, f"beat 调度任务 {name} 找不到显式命名的 Celery 定义")
    for name in untracked:
        fail(scheduler, f"beat 调度任务 {name} 缺少 @tracked_job")


check_vendor_live_invariants()
check_single_implementation_invariants()
check_protected_path_policy_invariants()
check_split_module_registry()
check_size_budget()
check_any_budget()
check_outbox_invariants()
check_usage_ledger_invariants()
check_import_reservation_invariants()
check_async_import_invariants()
check_worker_fencing_invariants()
check_vendor_event_invariants()


if APP.exists():
    allowed_httpx = {
        Path("backend/app/vendor/zhihui.py"),
        Path("backend/app/services/callback.py"),
        Path("backend/app/services/alert.py"),
    }
    beat_modules = {
        "poll_report.py",
        "poll_reply.py",
        "poll_balance.py",
        "anomaly.py",
        "reconcile.py",
        "housekeeping.py",
        "stats.py",
        "scheduler.py",
        "usage_projection.py",
    }

    for path in APP.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(ROOT)

        if re.search(r"(?is)\b(?:UPDATE|DELETE\s+FROM|TRUNCATE)\s+audit_log\b", text):
            fail(path, "应用代码禁止修改、删除或截断 audit_log")
        if re.search(r"\bdatetime\.utcnow\s*\(", text) or re.search(
            r"\bdatetime\.now\s*\(\s*\)", text
        ):
            fail(path, "禁止 naive datetime；必须显式时区")
        if (
            re.search(r"(^|\n)\s*(?:import\s+httpx|from\s+httpx\s+import)", text)
            and rel not in allowed_httpx
        ):
            fail(path, "厂商/回调之外的业务代码禁止直接使用 httpx")
        for line_no, line in enumerate(text.splitlines(), start=1):
            lowered = line.lower()
            if (
                "redis" in lowered
                and ("phone" in lowered or "mobile" in lowered)
                and "phone_hmac" not in lowered
            ):
                fail(
                    path,
                    "Redis key/value 不得使用 phone/mobile 明文字段；应使用 phone_hmac",
                    line_no,
                )

        try:
            tree = ast.parse(text, filename=str(path))
        except SyntaxError as exc:
            fail(path, f"Python语法错误: {exc.msg}", exc.lineno)
            continue

        if path.name in beat_modules:
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                decorators = {dotted_name(item) for item in node.decorator_list}
                is_celery_task = any(
                    name.endswith(".task") or name == "shared_task" for name in decorators
                )
                is_tracked = any(
                    name.endswith("tracked_job") or name == "tracked_job" for name in decorators
                )
                if is_celery_task and not is_tracked:
                    fail(path, f"beat任务 {node.name} 缺少 @tracked_job", node.lineno)

frontend = ROOT / "frontend" / "src"
if frontend.exists():
    for path in frontend.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in {
            ".vue",
            ".ts",
            ".js",
            ".css",
            ".scss",
            ".html",
        }:
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"https?://(?:fonts\.|[^/]*cdn\.)", text, flags=re.IGNORECASE):
            fail(path, "前端运行时禁止外部字体/CDN")
        if "Math.ceil(" in text and ("/67" in text or "70" in text):
            fail(path, "前端禁止重复实现计费公式，必须调用 /billing/preview")

schema_path = ROOT / "schema.sql"
schema = schema_path.read_text(encoding="utf-8")
for match in re.finditer(r"CREATE TABLE\s+(\w+)\s*\((.*?)\n\);", schema, flags=re.DOTALL):
    table, body = match.groups()
    body_without_comments = re.sub(r"--[^\n]*", "", body)
    body_without_literals = re.sub(r"'(?:''|[^'])*'", "''", body_without_comments)
    phone_tokens = {
        token
        for token in ("phone_enc", "phone_hmac", "phone_mask", "key_version")
        if re.search(rf"\b{token}\b", body_without_literals)
    }
    if table == "usage_frequency_alias":
        if phone_tokens != {"phone_hmac", "key_version"}:
            fail(schema_path, "频控 HMAC alias 只能保存不可逆索引与版本")
        continue
    if phone_tokens and phone_tokens != {"phone_enc", "phone_hmac", "phone_mask", "key_version"}:
        fail(schema_path, f"表 {table} 的手机号四列不完整: {sorted(phone_tokens)}")

if re.search(r"raw_vendor_log\s*\([^;]*\bpayload\s+JSONB", schema, flags=re.DOTALL):
    fail(schema_path, "raw_vendor_log 禁止明文 JSONB payload")
if re.search(r"callback_task\s*\([^;]*\bpayload(?:_ref)?\s+JSONB", schema, flags=re.DOTALL):
    fail(schema_path, "callback_task 只能保存消息引用，不得保存 JSONB body")
if "ck_audit_payload_no_pii" not in schema:
    fail(schema_path, "audit_log 缺少数据库级 PII 载荷约束")
for token in ("phone_hmac", "phone_enc", "phone_list", "mobile_list"):
    if token not in schema.split("ck_audit_payload_no_pii", 1)[1]:
        fail(schema_path, f"audit_log PII 约束未覆盖 {token}")

if errors:
    for error in errors:
        print(f"FAIL: {error}", file=sys.stderr)
    print(f"硬规则静态检查失败: {len(errors)} 项", file=sys.stderr)
    raise SystemExit(1)

scope = "backend/frontend尚未创建，仅校验schema" if not APP.exists() else "backend/frontend/schema"
print(f"硬规则静态检查通过: {scope}；厂商调用边界已锁定")
