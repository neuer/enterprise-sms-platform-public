from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, cast

import yaml

ROOT = Path(__file__).resolve().parents[2]


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def route_paths(source: str) -> set[str]:
    return set(re.findall(r'path:\s*"(/[^"]*)"', source))


def test_qingluan_is_the_only_root_spa() -> None:
    for path in (
        "frontend/index.html",
        "frontend/src/main.ts",
        "frontend/vite.config.ts",
        "frontend/tsconfig.json",
    ):
        assert (ROOT / path).is_file(), path

    assert not (ROOT / "frontend/legacy").exists()
    vite = read("frontend/vite.config.ts")
    router = read("frontend/src/router/index.ts")

    assert 'base: "/"' in vite
    assert "createWebHistory(import.meta.env.BASE_URL)" in router
    assert route_paths(router) == {
        "/",
        "/login",
        "/change-password",
        "/dashboard",
        "/reports",
        "/users",
        "/configs",
        "/audit",
        "/send",
        "/approvals",
        "/notify-orders",
        "/replies",
        "/batches",
        "/messages",
        "/callbacks",
        "/ops",
        "/templates",
        "/signs",
        "/apps",
        "/blacklist",
        "/sensitive-words",
        "/:pathMatch(.*)*",
    }
    notification = router.split('path: "/notify-orders",', 1)[1].split("path:", 1)[0]
    assert 'import("../views/NotifyOrdersView.vue")' in notification
    assert 'roles: ["operator", "approver", "admin"]' in notification
    assert '{ path: "/:pathMatch(.*)*", redirect: "/dashboard" }' in router


SESSION_GENERATION_API_NAMES = (
    "getSessionGeneration",
    "isCurrentSessionGeneration",
    "invalidateSessionGeneration",
    "withSessionGeneration",
)


def has_session_generation_api(source: str) -> bool:
    return all(name in source for name in SESSION_GENERATION_API_NAMES)


def has_browser_session_generation_surface(
    web_messages: str,
    session_generation: str | None,
) -> bool:
    """代际面：当前 main 的 sessionEpoch，或 #442 的 sessionGeneration API，任一即可。"""
    generation_ok = session_generation is not None and has_session_generation_api(
        session_generation
    )
    return generation_ok or "sessionEpoch" in web_messages


def read_optional(path: str) -> str | None:
    target = ROOT / path
    if not target.is_file():
        return None
    return target.read_text(encoding="utf-8")


def test_browser_session_generation_surface_accepts_epoch_or_generation_api() -> None:
    generation = "\n".join(
        f"export function {name}(): void {{}}" for name in SESSION_GENERATION_API_NAMES
    )
    assert has_browser_session_generation_surface("let sessionEpoch = 0", None)
    assert has_browser_session_generation_surface("/* no epoch */", generation)
    assert has_browser_session_generation_surface("let sessionEpoch = 0", generation)
    assert not has_browser_session_generation_surface("/* neither */", None)
    assert not has_browser_session_generation_surface(
        "/* no epoch */",
        "export function getSessionGeneration(): number { return 0 }",
    )


ROOT_ENTRY_FORBIDDEN_PERSISTENCE = (
    "localStorage",
    "sessionStorage",
    "indexedDB",
    "document.cookie",
    "persist(",
)


def test_main_entry_restores_session_before_installing_auth_guard() -> None:
    source = read("frontend/src/main.ts")
    pinia = source.index("createPinia()")
    restore = source.index("useSessionStore(pinia).restore()")
    cookie = source.index("restoreFromCookie()")
    guard = source.index("installAuthGuard(router, pinia, sessionReady)")
    mount = source.index('application.mount("#app")')
    assert pinia < restore < cookie < guard < mount
    assert source.index("const sessionReady") < guard


def test_frontend_root_entry_rejects_storage_token_session_persistence_apis() -> None:
    for relative in ("frontend/src/main.ts", "frontend/src/env.d.ts"):
        source = read(relative)
        hits = [name for name in ROOT_ENTRY_FORBIDDEN_PERSISTENCE if name in source]
        assert hits == [], f"{relative} 根入口不得新增持久化 API: {hits}"


def test_single_spa_keeps_the_browser_session_contract() -> None:
    session = read("frontend/src/stores/session.ts")
    signals = read("frontend/src/api/sessionSignals.ts")

    assert 'const CHANGE_TOKEN_KEY = "sms_change_token"' in session
    assert 'export const SESSION_CLEAR_SIGNAL_KEY = "sms_session_clear"' in signals
    assert "SESSION_CLEAR_SIGNAL_KEY" in session
    assert "clearIfCurrent(" in session
    assert "sessionInstanceId" in session

    assert "sessionStorage.setItem(TOKEN_KEY" not in session
    assert "sessionStorage.setItem(USER_KEY" not in session
    assert "sessionStorage.setItem(CHANGE_TOKEN_KEY" not in session
    assert "localStorage.setItem(TOKEN_KEY" not in session
    assert "localStorage.setItem(REFRESH_TOKEN_KEY" not in session
    assert "localStorage.setItem(USER_KEY" not in session
    assert "localStorage.setItem(SESSION_CLEAR_SIGNAL_KEY" not in session
    assert "function readStorage(" in session
    assert "storage.setItem(SESSION_CLEAR_SIGNAL_KEY" in signals
    assert "this.resetIdentity()" in session

    session_tokens = read("frontend/src/api/sessionTokens.ts")
    assert "setAccessSession" in session_tokens
    assert "clearAccessSession" in session_tokens
    assert "revalidateOnResume" in session
    refresh_lock = read("frontend/src/api/refreshLock.ts")
    assert "detectSessionMode" in refresh_lock
    assert "ACCESS_ONLY_SESSION_MESSAGE" in refresh_lock
    assert "isAccessOnlySessionMode" in refresh_lock
    auth_api = read("frontend/src/api/auth.ts")
    assert 'session_mode: "access_only"' in auth_api
    assert 'session_mode: "refresh"' in auth_api

    web_messages = read("frontend/src/api/webMessages.ts")
    assert "apiRequest" in web_messages

    # 请求基建（刷新锁/会话代际/会话取消）单点在 api/client.ts（自 webMessages 迁出）。
    client = read("frontend/src/api/client.ts")
    assert "withRefreshLock" in client
    assert has_browser_session_generation_surface(
        client,
        read_optional("frontend/src/api/sessionGeneration.ts"),
    ), (
        "browser session must expose sessionEpoch or the sessionGeneration API "
        "(getSessionGeneration / isCurrentSessionGeneration / "
        "invalidateSessionGeneration / withSessionGeneration)"
    )
    assert "BroadcastChannel" not in client

    shell = read("frontend/src/App.vue")
    assert "pageshow" in shell
    assert "revalidateOnResume" in shell


def test_authenticated_shell_has_no_frontend_version_switch() -> None:
    shell = read("frontend/src/App.vue")

    assert "返回经典版" not in shell
    assert "体验青鸾版" not in shell
    assert "goToClassic" not in shell
    assert "goToQingluan" not in shell
    assert 'data-testid="change-password"' in shell
    assert "DailyPasswordChangeDialog" in shell


def test_single_spa_covers_account_and_ops_security_workflows() -> None:
    auth_api = read("frontend/src/api/auth.ts")
    admin_api = read("frontend/src/api/admin.ts")
    callback_api = read("frontend/src/api/callbacks.ts")
    ops_api = read("frontend/src/api/ops.ts")
    reports_api = read("frontend/src/api/reports.ts")
    types_gen = read("frontend/src/api/types.gen.ts")
    export_task = read("frontend/src/composables/useExportTask.ts")
    export_dialog = read("frontend/src/components/ExportPasswordDialog.vue")
    report_view = read("frontend/src/views/ReportView.vue")
    ops_unmatched = read("frontend/src/views/ops/OpsUnmatchedTab.vue")

    assert '"/api/v1/web/auth/password/change"' in auth_api
    for field in ("page_size", "alert_type", "processed", "phone"):
        assert field in ops_api
    # 导出入口挂载及实际下载由 ops-view/report-view 的组件行为测试覆盖。
    assert "getExportTask" in export_task
    assert "downloadExport" in export_task
    assert "issueExportStepUp" in reports_api
    assert '"X-Export-Step-Up"' in reports_api
    assert "issueExportStepUp" in export_task
    assert "ElMessageBox" not in export_task
    assert 'type="password"' in export_dialog
    assert "destroy-on-close" in export_dialog
    assert "ExportPasswordDialog" in report_view
    assert "ExportPasswordDialog" in ops_unmatched
    # 操作类型枚举与审计字段经 types.gen.ts 生成类型承载（批次 K 迁移后字面量不再出现在手写 API 层）
    assert "correlation_id" in admin_api or "correlation_id" in types_gen
    assert "correlation_id" in callback_api or "correlation_id" in types_gen
    # 真实联调已下线：控制台组件与凭据封装不得恢复。
    assert not (ROOT / "frontend/src/components/VendorTestConsole.vue").exists()
    assert not (ROOT / "frontend/src/lib/vendorSeal.ts").exists()
    assert "vendor-test" not in admin_api


def test_single_spa_consumes_required_runtime_and_approval_facts() -> None:
    approval_api = read("frontend/src/api/approvals.ts")
    dashboard = read("frontend/src/views/DashboardView.vue")
    send = read("frontend/src/views/SendView.vue")
    apps = read("frontend/src/views/AppManagementView.vue")

    generated = read("frontend/src/api/types.gen.ts")
    for model in ("ApprovalListItem", "ApprovalDetail"):
        assert f'export type {model} = components["schemas"]["{model}"]' in approval_api
        fields = re.search(rf"\b{model}:\s*\{{(.*?)\n\s*\}};", generated, re.S)
        assert fields is not None, model
        for field in (
            "segments",
            "estimated_segments",
            "scheduled_at",
            "trigger_threshold",
            "trigger_threshold_source",
        ):
            assert re.search(rf"\b{field}\s*:", fields[1]), (model, field)
    # 审批规则展示由 approval-view 组件用例验证，不绑定函数或文件位置。

    assert "channel_monitor" in dashboard
    assert "operations" in dashboard
    assert "ui_policy" not in send
    assert "approval_required" in send
    assert "ChannelMonitor" in dashboard
    for retired in ("test_send_max", "consent_confirmed", "import_id", "dispatch_imports"):
        assert retired not in send and retired not in generated
    assert "key_grace_hours" in apps


def test_frontend_package_exposes_one_canonical_gate_set() -> None:
    package = cast(dict[str, Any], json.loads(read("frontend/package.json")))
    scripts = cast(dict[str, str], package["scripts"])

    assert scripts == {
        "dev": "vite --host 0.0.0.0",
        "build": "npm run typecheck && npm run build:g2",
        "build:g2": "vite build",
        "typecheck": "vue-tsc --noEmit",
        "gen:api-types": "openapi-typescript ../openapi.yaml -o src/api/types.gen.ts"
        " && node scripts/stamp-api-types.mjs",
        "test": "vitest run",
        "test:coverage": "python3 ../scripts/check_frontend_coverage.py run",
        "lint": "eslint .",
        "lint:fix": "eslint . --fix",
        "format:check": "prettier --check .",
    }
    assert all("legacy" not in name and "qingluan" not in name for name in scripts)


def test_single_web_image_serves_qingluan_at_root() -> None:
    dockerfile = read("frontend/Dockerfile")
    nginx = read("deploy/nginx.conf")
    compose = cast(
        dict[str, Any],
        yaml.safe_load(read("deploy/docker-compose.yml")),
    )

    assert "COPY --from=build /app/dist /usr/share/nginx/html" in dockerfile
    assert "/app/dist/classic" not in dockerfile
    assert "/app/dist/next" not in dockerfile
    assert (
        "COPY deploy/nginx-security-headers.conf /etc/nginx/browser-security-headers.conf"
    ) in dockerfile
    assert "location ~ ^/next(?:/|$)" in nginx
    assert "return 410;" in nginx
    assert "try_files $uri $uri/ /next/index.html" not in nginx
    assert nginx.count('add_header Cache-Control "no-cache";') == 1
    assert nginx.count('add_header Cache-Control "public, immutable";') == 1
    assert "location /api/" in nginx
    assert "try_files $uri $uri/ /index.html" in nginx

    services = cast(dict[str, Any], compose["services"])
    assert "web" in services
    assert services["web"]["healthcheck"]["test"] == [
        "CMD-SHELL",
        "wget -q --spider http://127.0.0.1:8080/",
    ]


def test_single_frontend_entrypoint_and_rollback_are_documented() -> None:
    root_readme = read("README.md")
    frontend_readme = read("frontend/README.md")
    deploy_runbook = read("deploy/README.md")

    assert "双前端" not in root_readme
    assert "青鸾单一前端" in frontend_readme
    assert "唯一入口：`/`" in frontend_readme
    assert "单前端入口与回退" in deploy_runbook
    assert "`/next`" in deploy_runbook and "`410 Gone`" in deploy_runbook
    assert "整个上一版 Web 镜像" in deploy_runbook
