"""安全域分类的唯一来源：目录默认 FULL，显式降级才回到组件门禁。

CI Job 选择与 CODEOWNERS 共用本模块。不要再把新的安全关键文件名追加到
exact allowlist；新文件落在安全域内即默认 backend-critical 或
frontend-security。只有经过独立审查的低风险文件才能写入
``REVIEWED_ORDINARY_REASONS``。

T5-05 / T7-04 / T8-02：``backend/app/``、``frontend/src/views/``、
``frontend/src/components/`` 与 Frontend 根启动入口 ``frontend/src/*.ts|vue``
默认进入安全域。安全逻辑抽到组件或启动入口后不得脱离动态门禁。反向枚举以
``REQUIRED_TRACKED_SOURCE_TREES`` 与 ``REQUIRED_TRACKED_ROOT_GLOBS`` 为准，
不先用域清单过滤，避免 manifest 漏项被测试跳过。
"""

from __future__ import annotations

from collections.abc import Iterable
from types import MappingProxyType
from typing import Literal

SecurityDomainCategory = Literal["backend-critical", "frontend-security"]

# 后端运行时安全域。backend/app 根模块、models 与域内新文件默认 backend + G2 + security。
BACKEND_CRITICAL_DOMAINS: tuple[str, ...] = ("backend/app/",)

# 前端会话、请求面、敏感视图与可抽离的安全组件。views/components 默认
# frontend-security；新文件 FAIL CLOSED，禁止只把安全文件名追加到 exact 表。
FRONTEND_SECURITY_DOMAINS: tuple[str, ...] = (
    "frontend/src/App.vue",
    "frontend/src/stores/",
    "frontend/src/router/",
    "frontend/src/api/",
    "frontend/src/views/",
    "frontend/src/components/",
    "frontend/src/*.ts",
    "frontend/src/*.vue",
)

# 已审查、必须继续走 backend-critical（含 G2）的前端路径。
# 域默认是 frontend-security；这里只升不降。当前无条目：
# 既有会话文件走域默认 frontend-security（#454），不再升格到 backend job。
BACKEND_CRITICAL_RAISE_EXACT: frozenset[str] = frozenset()

# 安全域内已审查降级为普通组件门禁的路径。新增条目即显式削弱保护，必须
# 写独立结构化理由（allowed_apis / excluded / review），不得多页复用泛化文案。
# 含密码、角色、Raw 重放、队列恢复、解密导出、发送或策略写入的视图不得入表。
REVIEWED_ORDINARY_REASONS: MappingProxyType[str, str] = MappingProxyType(
    {
        "backend/app/services/dashboard.py": (
            "allowed_apis=dashboard_read_aggregate; "
            "excluded=auth,crypto,pii-decrypt,send,replay,resume,retry,trigger,"
            "export-step-up,role,session,config-mutation,blacklist,callback,"
            "vendor-bind; review=display-only"
        ),
        "frontend/src/views/DashboardView.vue": (
            "allowed_apis=getDashboard; "
            "excluded=auth,crypto,pii-decrypt,send,replay,resume,retry,trigger,"
            "export-step-up,role,session,config-mutation,blacklist,callback,"
            "vendor-bind; review=display-only"
        ),
    }
)
REVIEWED_ORDINARY_EXACT: frozenset[str] = frozenset(REVIEWED_ORDINARY_REASONS)

# 反向枚举根：与分类域独立。缩小 BACKEND_CRITICAL_DOMAINS 不能让这些树从扫描中消失。
REQUIRED_TRACKED_SOURCE_TREES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("backend/app/", (".py",)),
    ("frontend/src/views/", (".vue",)),
    ("frontend/src/components/", (".vue",)),
)

# 仅 Frontend 根目录文件（不含子树）。新启动入口默认 FAIL CLOSED。
REQUIRED_TRACKED_ROOT_GLOBS: tuple[str, ...] = (
    "frontend/src/*.ts",
    "frontend/src/*.vue",
)

CODEOWNERS_OWNER = "@neuer"
CODEOWNERS_HEADER = (
    "# 安全敏感边界：评审要求以实际 GitHub 分支保护和 ruleset 为准，"
    "不额外要求独立评审或口头确认。\n"
    "# 路径集合必须与 deploy/scripts/protected_path_policy.py 的安全域及发布面一致。"
    " 不要手写额外安全域规则。\n"
)
_EXTRA_CODEOWNERS_PATTERNS: tuple[str, ...] = (
    "backend/migrations/",
    "schema.sql",
    "deploy/",
    ".github/workflows/",
    "deploy/scripts/protected_path_policy.py",
)


def required_codeowners_patterns() -> tuple[str, ...]:
    """CODEOWNERS 与 manifest 共用的有序去重规则。"""

    seen: list[str] = []
    for pattern in (
        *BACKEND_CRITICAL_DOMAINS,
        *FRONTEND_SECURITY_DOMAINS,
        *_EXTRA_CODEOWNERS_PATTERNS,
    ):
        if pattern not in seen:
            seen.append(pattern)
    return tuple(seen)


REQUIRED_CODEOWNERS_PATTERNS: tuple[str, ...] = required_codeowners_patterns()


def render_codeowners() -> str:
    """由 manifest 生成 CODEOWNERS 正文；合同测试要求文件与此逐字一致。"""

    lines = [CODEOWNERS_HEADER.rstrip("\n")]
    lines.extend(f"{pattern} {CODEOWNERS_OWNER}" for pattern in required_codeowners_patterns())
    return "\n".join(lines) + "\n"


def parse_codeowners_patterns(text: str) -> tuple[str, ...]:
    """解析 CODEOWNERS 中的路径规则；忽略注释与空行。"""

    patterns: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        pattern, owner = line.rsplit(None, 1)
        if owner != CODEOWNERS_OWNER:
            raise ValueError(f"unexpected CODEOWNERS owner: {owner}")
        patterns.append(pattern)
    return tuple(patterns)


def _matches_single_star_glob(path: str, pattern: str) -> bool:
    """只匹配最后一段的单星号，例如 ``frontend/src/*.ts``，不跨目录。"""

    if pattern.count("*") != 1 or "/" in pattern.split("*", 1)[1]:
        return False
    prefix, suffix = pattern.split("*", 1)
    if not path.startswith(prefix) or not path.endswith(suffix):
        return False
    rest = path[len(prefix) : len(path) - len(suffix) if suffix else None]
    return bool(rest) and "/" not in rest


def matches_domain(path: str, domains: tuple[str, ...]) -> bool:
    """判断路径是否落在域规则内；目录以 ``/`` 结尾，``*`` 只匹配单段文件名。"""

    for domain in domains:
        if domain.endswith("/"):
            if path.startswith(domain):
                return True
        elif "*" in domain:
            if _matches_single_star_glob(path, domain):
                return True
        elif path == domain:
            return True
    return False


def is_security_domain_path(path: str) -> bool:
    """路径是否属于安全域（含前端升格 exact）。"""

    return (
        matches_domain(path, BACKEND_CRITICAL_DOMAINS)
        or matches_domain(path, FRONTEND_SECURITY_DOMAINS)
        or path in BACKEND_CRITICAL_RAISE_EXACT
    )


def security_domain_category(path: str) -> SecurityDomainCategory | None:
    """返回安全域类别；显式降级或不在域内则返回 None。"""

    if path in REVIEWED_ORDINARY_EXACT:
        return None
    if path in BACKEND_CRITICAL_RAISE_EXACT or matches_domain(
        path, BACKEND_CRITICAL_DOMAINS
    ):
        return "backend-critical"
    if matches_domain(path, FRONTEND_SECURITY_DOMAINS):
        return "frontend-security"
    return None


ProtectedChangeCategory = Literal["vendor-live", "backend-critical", "frontend-security"]

# 真实厂商链路与测试主机控制面的精确保护路径：命中即走完整 CI（含 vendor-live 安全验收）。
# 已删除文件的条目继续保留，使历史 diff 中的删除仍按 vendor-live 识别。
VENDOR_LIVE_PROTECTED_EXACT: frozenset[str] = frozenset(
    {
        ".dockerignore",
        "backend/app/api/messages.py",
        "backend/app/api/vendor_test.py",
        "backend/app/api/web_messages.py",
        "backend/app/api/web_messages_queries.py",
        "backend/app/api/web_messages_schemas.py",
        "backend/app/cli.py",
        "backend/app/core/auth/runtime.py",
        "backend/app/core/auth/runtime_passwords.py",
        "backend/app/main.py",
        "backend/app/settings.py",
        "backend/app/settings_validators.py",
        "backend/app/services/pipeline.py",
        "backend/app/services/pipeline_acceptance.py",
        "backend/app/services/pipeline_admission.py",
        "backend/app/services/pipeline_commit.py",
        "backend/app/services/pipeline_contracts.py",
        "backend/app/services/pipeline_idempotency.py",
        "backend/app/services/pipeline_sensitive_audit.py",
        "backend/app/services/reconcile_repository.py",
        "backend/app/services/vendor_control_client.py",
        "backend/app/services/vendor_control_state.py",
        "backend/app/vendor/zhihui.py",
        "backend/app/vendor/codes.py",
        "backend/app/tasks/reconcile.py",
        "backend/app/tasks/send.py",
        "backend/app/tasks/send_contracts.py",
        "backend/app/tasks/send_error_handling.py",
        "backend/app/services/billing.py",
        "backend/app/services/vendor_test_guard.py",
        "backend/app/services/vendor_test_budget.py",
        "backend/app/services/vendor_test_operation.py",
        "backend/app/services/vendor_test_operation_repository.py",
        "backend/app/services/vendor_test_pause.py",
        "backend/app/services/vendor_test_recipient.py",
        "backend/app/services/vendor_test_security_audit.py",
        "backend/app/services/vendor_test_recipient_repository.py",
        "backend/app/services/vendor_test_step_up.py",
        "backend/app/services/vendor_test_uat.py",
        "backend/app/tasks/send_repository.py",
        "backend/app/tasks/send_repository_contracts.py",
        "backend/app/tasks/send_repository_attempt.py",
        "backend/app/tasks/send_repository_attempt_records.py",
        "backend/app/tasks/send_repository_failover.py",
        "backend/app/tasks/send_repository_payload.py",
        "backend/app/tasks/send_repository_split.py",
        "backend/migrations/versions/0016_vendor_live_test_budget.py",
        "backend/migrations/versions/0017_vendor_test_web_console.py",
        "backend/migrations/versions/0018_vendor_test_operation_vendor_code.py",
        "backend/migrations/versions/0019_vendor_test_recipient_hmac_alias.py",
        "backend/migrations/versions/0022_vendor_test_reset_operation.py",
        "backend/migrations/versions/0023_vendor_uat_acceptance_lease.py",
        "backend/vendor_control_protocol.py",
        "backend/vendor_control_protocol.pyi",
        "backend/Dockerfile",
        "deploy/docker-compose.yml",
        "deploy/.env.example",
        "deploy/scripts/install_vendor_credentials.py",
        # 已删除的一次性安装器仍会出现在历史 diff 里，必须继续按 vendor-live 识别。
        "deploy/scripts/install_resend_api_key.py",
        "deploy/scripts/send_security_daily_report_resend.py",
        "deploy/scripts/vendor_control_agent.py",
        "deploy/scripts/vendor_control_journal.py",
        "deploy/scripts/vendor_control_protocol.py",
        "deploy/scripts/vendor_credential_store.py",
        "deploy/scripts/vendor_control_reload.py",
        "deploy/scripts/vendor_seal_sessions.py",
        "deploy/scripts/vendor_runtime_reset.py",
        "deploy/systemd/vendor-control-agent.service",
        "deploy/scripts/install_test_secure_access.py",
        "deploy/systemd/sms-platform-test-secure-access.service",
        "deploy/sms-compose",
        "scripts/check_invariants.py",
        "scripts/check_invariants_domains.py",
        "scripts/classify_ci_changes.py",
        "deploy/scripts/protected_path_policy.py",
        "scripts/test_update.sh",
        "scripts/test_rebuild.sh",
        "scripts/verify_vendor_live_test.sh",
        "frontend/src/api/admin.ts",
        "frontend/src/components/VendorCredentialDialog.vue",
        "frontend/src/components/VendorTestConsole.vue",
        "frontend/src/components/VendorTestRecipientDialog.vue",
        "frontend/src/components/VendorTestUatPanel.vue",
        "frontend/src/lib/vendorSeal.ts",
        "frontend/src/views/ConfigView.vue",
        "frontend/src/views/config/ConfigAuthProviderPanel.vue",
        "openapi.yaml",
        "schema.sql",
        # 测试主机 root-owned 控制资产（原快速更新合同的主机控制清单）。
        "deploy/scripts/test_secure_access_contract.py",
        "deploy/scripts/test_secure_access_runtime.py",
        "deploy/scripts/test_secure_access_manager.py",
        "deploy/scripts/cloudflare_tunnel_manager.py",
        "deploy/scripts/render_trusted_proxy_conf.py",
        "deploy/scripts/vendor_test_files.py",
        "deploy/scripts/check_test_update_migration.py",
        "deploy/scripts/run_with_lifecycle_lock.py",
        "deploy/scripts/test_update_apply.py",
        "deploy/scripts/test_update_backup.py",
        "deploy/scripts/test_update_contract.py",
        "deploy/scripts/test_update_manager.py",
        "deploy/scripts/test_update_promote.py",
        "deploy/scripts/test_update_store.py",
        "deploy/scripts/test_update_verify.py",
        "deploy/scripts/writer_cutover.py",
        "scripts/check_public_readiness.py",
        "scripts/export_public_snapshot.py",
        "scripts/verify_web_transport.py",
        "deploy/trusted-proxies.conf",
        "deploy/systemd/sms-platform-cloudflare-tunnel.service",
    }
)
VENDOR_LIVE_PROTECTED_PREFIXES: tuple[str, ...] = (
    "deploy/scripts/vendor_test_",
    "deploy/scripts/test_update_",
    "deploy/scripts/test_secure_access_",
)


def protected_change_category(path: str) -> ProtectedChangeCategory | None:
    """返回 CI 门禁使用的受保护路径类别。"""

    if (
        path in VENDOR_LIVE_PROTECTED_EXACT
        or path.startswith("deploy/security-report/")
        or path.startswith(VENDOR_LIVE_PROTECTED_PREFIXES)
    ):
        return "vendor-live"
    return security_domain_category(path)


def is_required_tracked_source_file(path: str) -> bool:
    """是否属于必须分类的 tracked source 树（不依赖当前域清单）。"""

    for prefix, suffixes in REQUIRED_TRACKED_SOURCE_TREES:
        if path.startswith(prefix) and path.endswith(suffixes):
            return True
    return matches_domain(path, REQUIRED_TRACKED_ROOT_GLOBS)


def unclassified_tracked_source_paths(paths: Iterable[str]) -> tuple[str, ...]:
    """反向枚举 tracked source：报告既不在声明域、也未显式降级的文件。

    扫描输入是调用方给出的全部路径（仓库级 ``git ls-files``），过滤条件是
    ``REQUIRED_TRACKED_SOURCE_TREES`` 或已声明安全域，而不是先调用
    ``is_security_domain_path()``。缩小域清单不能让必扫树从 missing 集合消失。
    """

    missing: list[str] = []
    for path in paths:
        required = is_required_tracked_source_file(path)
        in_declared_domain = is_security_domain_path(path)
        if not required and not in_declared_domain:
            continue
        if path in REVIEWED_ORDINARY_EXACT:
            continue
        if security_domain_category(path) is None:
            missing.append(path)
    return tuple(sorted(missing))


def unclassified_security_domain_paths(paths: Iterable[str]) -> tuple[str, ...]:
    """兼容旧名；实现已改为仓库级反向枚举。"""

    return unclassified_tracked_source_paths(paths)
