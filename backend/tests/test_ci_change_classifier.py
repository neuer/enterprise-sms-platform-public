from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from classify_ci_changes import (  # noqa: E402
    ZERO_SHA,
    ChangeDetectionError,
    Classification,
    classify_event,
    classify_paths,
    main,
    write_github_outputs,
)


def test_every_main_push_forces_full_checks(tmp_path: Path) -> None:
    result = classify_event(repo=tmp_path, event_name="main_push", base_sha="",
                            before_sha="", head_sha="a" * 40)
    assert result.backend and result.frontend and result.security and result.g2
    assert result.release_control


@pytest.mark.parametrize(
    "path",
    [
        "docs/plans/2026-07-16-note.md",
        "docs/TEST-REPORT-probe.md",
        "docs/UAT.md",
        # 文件名内的换行仍属于同一个 Git 路径。
        "docs/plans/line\nbreak.md",
    ],
)
def test_ordinary_documentation_skips_component_jobs(path: str) -> None:
    result = classify_paths([path])
    assert result == Classification(
        backend=False,
        frontend=False,
        g2=False,
        security=False,
        categories=frozenset({"ordinary-doc"}),
        full_fallback=False,
        release_control=False,
    )


@pytest.mark.parametrize(
    "path",
    [
        "MAINTENANCE.md",
        "PUBLICATION.md",
        "PRD.md",
        "docs/ACCEPTANCE.md",
        "docs/PERFORMANCE.md",
        "backend/README.md",
        "deploy/README.md",
        "deploy/storage.md",
        "backend/tests/test_auth.py",
        "backend/scripts_support/check_migration.py",
        "scripts/check_contract.py",
        ".cursor/hooks.json",
        ".githooks/pre-commit",
        ".githooks/pre-push",
        # 经过明确审查的只读面板是后端安全域的例外。
        "backend/app/services/dashboard.py",
    ],
)
def test_backend_checks_without_security_or_release_jobs(path: str) -> None:
    result = classify_paths([path])
    assert result == Classification(
        backend=True,
        frontend=False,
        g2=False,
        security=False,
        categories=frozenset({"backend-check"}),
        full_fallback=False,
        release_control=False,
    )


@pytest.mark.parametrize(
    "path",
    [
        "frontend/tests/app-shell.test.ts",
        # 经过明确审查的只读面板是前端安全域的例外。
        "frontend/src/views/DashboardView.vue",
    ],
)
def test_frontend_tests_and_reviewed_dashboard_stay_ordinary(path: str) -> None:
    result = classify_paths([path])
    assert result == Classification(
        backend=False,
        frontend=True,
        g2=False,
        security=False,
        categories=frozenset({"frontend"}),
        full_fallback=False,
        release_control=False,
    )


@pytest.mark.parametrize(
    "path",
    [
        # 敏感管理视图。
        "frontend/src/views/LoginView.vue",
        "frontend/src/views/PasswordChangeView.vue",
        "frontend/src/views/AppManagementView.vue",
        "frontend/src/views/ApprovalView.vue",
        "frontend/src/views/OpsView.vue",
        "frontend/src/views/UserView.vue",
        "frontend/src/views/SendView.vue",
        "frontend/src/views/AuditView.vue",
        # 回归 #427，会话入口。
        "frontend/src/App.vue",
        "frontend/src/api/auth.ts",
        "frontend/src/api/refreshLock.ts",
        "frontend/src/api/webMessages.ts",
        "frontend/src/stores/session.ts",
        "frontend/src/api/sessionTokens.ts",
        "frontend/src/api/sessionGeneration.ts",
        # 安全域内的新文件默认受保护。
        "frontend/src/stores/new_session_lock.ts",
        "frontend/src/api/new_session_client.ts",
        "frontend/src/router/new_guard.ts",
        "frontend/src/views/BrandNewView.vue",
        "frontend/src/components/BrandNewDialog.vue",
        "frontend/src/components/DailyPasswordChangeDialog.vue",
        "frontend/src/components/ApprovalList.vue",
        "frontend/src/main.ts",
        "frontend/src/brand_new_entry.ts",
        "frontend/src/BrandNewRoot.vue",
        # 前端依赖变更。
        "frontend/package-lock.json",
    ],
)
def test_frontend_security_paths_do_not_start_backend_jobs(path: str) -> None:
    result = classify_paths([path])
    assert result == Classification(
        backend=False,
        frontend=True,
        g2=False,
        security=True,
        categories=frozenset({"frontend-security"}),
        full_fallback=False,
        release_control=False,
    )


def test_mixed_changes_take_union() -> None:
    result = classify_paths(["frontend/src/App.vue", "backend/app/main.py"])

    assert result == Classification(
        backend=True,
        frontend=True,
        g2=True,
        security=True,
        categories=frozenset({"frontend-security", "vendor-live"}),
        full_fallback=False,
    )


def test_progress_is_an_ordinary_doc_without_reducing_mixed_change_risk() -> None:
    progress_only = classify_paths(["PROGRESS.md"])
    mixed = classify_paths(["PROGRESS.md", "backend/app/services/dashboard.py"])
    protected_mixed = classify_paths(
        ["PROGRESS.md", "backend/app/services/crypto.py"]
    )

    assert progress_only == Classification(
        backend=False,
        frontend=False,
        g2=False,
        security=False,
        categories=frozenset({"ordinary-doc"}),
    )
    assert (mixed.backend, mixed.frontend, mixed.g2, mixed.security) == (
        True,
        False,
        False,
        False,
    )
    assert mixed.categories == frozenset({"ordinary-doc", "backend-check"})
    assert (
        protected_mixed.backend,
        protected_mixed.frontend,
        protected_mixed.g2,
        protected_mixed.security,
    ) == (True, False, True, True)
    assert protected_mixed.categories == frozenset(
        {"ordinary-doc", "backend-critical"}
    )


@pytest.mark.parametrize(
    "path",
    [
        "openapi.yaml",
        "schema.sql",
        "backend/app/main.py",
        "backend/app/api/messages.py",
        "backend/app/api/web_messages.py",
        "backend/app/cli.py",
        "backend/app/settings.py",
        "backend/app/services/pipeline.py",
        "backend/app/services/pipeline/__init__.py",
        "backend/app/services/pipeline/contracts.py",
        "backend/app/services/reconcile_repository.py",
        "backend/app/vendor/zhihui.py",
        "backend/app/vendor/codes.py",
        "backend/app/tasks/send.py",
        "backend/app/tasks/send/__init__.py",
        "backend/app/tasks/send_repository.py",
        "backend/app/tasks/send_repository/__init__.py",
        "backend/app/services/billing.py",
        "deploy/scripts/vendor_test_files.py",
        "deploy/scripts/vendor_test_manager.py",
        "deploy/scripts/test_update_manager.py",
        "scripts/test_rebuild.sh",
        "scripts/classify_ci_changes.py",
        "deploy/scripts/protected_path_policy.py",
    ],
)
def test_vendor_live_high_risk_paths_always_select_full_ci_and_g2(path: str) -> None:
    result = classify_paths([path])
    assert result == Classification(
        backend=True,
        frontend=True,
        g2=True,
        security=True,
        categories=frozenset({"vendor-live"}),
        full_fallback=False,
        release_control=False,
    )


@pytest.mark.parametrize(
    "path",
    [
        "backend/Dockerfile",
        "deploy/docker-compose.yml",
        "deploy/scripts/api_upstream.py",
    ],
)
def test_vendor_live_release_inputs_require_full_ci_and_release_control(path: str) -> None:
    result = classify_paths([path])
    assert result == Classification(
        backend=True,
        frontend=True,
        g2=True,
        security=True,
        categories=frozenset({"vendor-live"}),
        full_fallback=False,
        release_control=True,
    )


@pytest.mark.parametrize(
    "path",
    [
        "backend/app/api/admin.py",
        "backend/app/api/approvals.py",
        "backend/app/api/auth.py",
        "backend/app/core/apikey.py",
        "backend/app/core/audit.py",
        "backend/app/core/auth/jwt.py",
        "backend/app/core/ratelimit.py",
        "backend/app/services/approval.py",
        "backend/app/services/callback_worker.py",
        "backend/app/services/crypto.py",
        "backend/app/services/export_file.py",
        "backend/app/services/freq.py",
        "backend/app/services/import_repository.py",
        "backend/app/services/masking.py",
        "backend/app/services/pipeline_repository.py",
        "backend/app/services/raw_replay.py",
        # 回归 #427，两个回放入口都必须实际命中保护规则。
        "backend/app/services/raw_spill.py",
        "backend/app/services/ops_repository.py",
        "backend/app/outbox_dispatcher.py",
        "backend/app/models/__init__.py",
        "backend/app/healthcheck.py",
        "backend/app/build_info.py",
        "backend/app/services/usage_ledger.py",
        "backend/app/tasks/poll_report.py",
        "backend/app/vendor/mock_server.py",
        # 新增后端模块在没有逐文件登记时也必须受保护。
        "backend/app/services/new_replay_guard.py",
        "backend/app/api/new_privileged_ops.py",
        "backend/app/core/new_origin_guard.py",
        "backend/app/brand_new_root.py",
        "backend/app/models/brand_new_model.py",
    ],
)
def test_backend_security_and_pii_paths_select_backend_and_g2(path: str) -> None:
    result = classify_paths([path])
    assert result == Classification(
        backend=True,
        frontend=False,
        g2=True,
        security=True,
        categories=frozenset({"backend-critical"}),
        full_fallback=False,
        release_control=False,
    )


@pytest.mark.parametrize(
    "path",
    [
        "backend/uv.lock",
        "backend/migrations/versions/0002_example.py",
        "scripts/perf_smoke.py",
        "scripts/verify_all.sh",
    ],
)
def test_backend_runtime_and_migrations_require_g2(path: str) -> None:
    result = classify_paths([path])
    assert result == Classification(
        backend=True,
        frontend=False,
        g2=True,
        security=True,
        categories=frozenset({"backend-production"}),
        full_fallback=False,
        release_control=False,
    )


def test_nginx_change_selects_frontend_runtime() -> None:
    result = classify_paths(["deploy/nginx.conf"])
    assert result == Classification(
        backend=False,
        frontend=True,
        g2=True,
        security=True,
        categories=frozenset({"frontend-runtime"}),
        full_fallback=False,
        release_control=False,
    )


def test_frontend_image_requires_release_control() -> None:
    result = classify_paths(["frontend/Dockerfile"])
    assert result == Classification(
        backend=False,
        frontend=True,
        g2=True,
        security=True,
        categories=frozenset({"frontend-runtime"}),
        full_fallback=False,
        release_control=True,
    )


@pytest.mark.parametrize(
    "path",
    [
        "deploy/postgres.Dockerfile",
        "deploy/redis.Dockerfile",
        "deploy/docker-compose.init-admin.yml",
        "deploy/docker-compose.production-restart.yml",
        "deploy/scripts/release_manager.py",
        "deploy/scripts/legacy_handover.py",
        "deploy/scripts/release_handover.py",
        "deploy/scripts/compatible_rolling.py",
        "deploy/scripts/rolling_service.py",
        "deploy/redis-domain-entrypoint.sh",
        "deploy/redis-domain-healthcheck.sh",
        "deploy/redis-acl-apply.sh",
        "scripts/verify_data_images.sh",
        "scripts/verify_image_security.py",
        "scripts/release_builder.sh",
        "scripts/canonicalize_sbom.py",
    ],
)
def test_release_and_data_image_changes_select_release_control(path: str) -> None:
    result = classify_paths([path])
    assert result == Classification(
        backend=True,
        frontend=False,
        g2=True,
        security=True,
        categories=frozenset({"backend-production"}),
        full_fallback=False,
        release_control=True,
    )


@pytest.mark.parametrize(
    "path",
    [
        "scripts/verify_ci_results.py",
        ".github/workflows/ci.yml",
    ],
)
def test_ci_controls_force_full_checks_without_fallback(path: str) -> None:
    result = classify_paths([path])
    assert result == Classification(
        backend=True,
        frontend=True,
        g2=True,
        security=True,
        categories=frozenset({"unknown"}),
        full_fallback=False,
        release_control=False,
    )


def test_release_workflow_also_selects_release_control() -> None:
    result = classify_paths([".github/workflows/release-gate.yml"])
    assert result == Classification(
        backend=True,
        frontend=True,
        g2=True,
        security=True,
        categories=frozenset({"unknown"}),
        full_fallback=False,
        release_control=True,
    )


@pytest.mark.parametrize(
    "path",
    [
        "new-top-level/unknown.txt",
        "new-top-level/file.txt",
        # 非法输入和未识别路径都必须触发完整兜底。
        "",
        "/absolute/path",
        "docs/../secret",
    ],
)
def test_unknown_or_invalid_paths_fail_closed(path: str) -> None:
    result = classify_paths([path])
    assert result == Classification(
        backend=True,
        frontend=True,
        g2=True,
        security=True,
        categories=frozenset({"unknown"}),
        full_fallback=True,
        release_control=True,
    )


def test_empty_changes_fail_closed() -> None:
    assert classify_paths([]) == Classification(
        backend=True,
        frontend=True,
        g2=True,
        security=True,
        categories=frozenset({"empty-diff"}),
        full_fallback=True,
        release_control=True,
    )


def git(repo: Path, *args: str) -> str:
    env = os.environ.copy()
    for key in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_PREFIX",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_QUARANTINE_PATH",
    ):
        env.pop(key, None)
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        text=True,
        capture_output=True,
        env=env,
    )
    return result.stdout.strip()


def init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "CI Test")
    git(repo, "config", "user.email", "ci-test@example.invalid")
    return repo


def commit_file(repo: Path, path: str, content: str) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    git(repo, "add", "--", path)
    git(repo, "-c", f"core.hooksPath={os.devnull}", "commit", "-m", "test commit")
    return git(repo, "rev-parse", "HEAD")


def classify_pull_request(repo: Path, *, base_sha: str, head_sha: str) -> Classification:
    return classify_event(
        repo=repo,
        event_name="pull_request",
        base_sha=base_sha,
        before_sha="",
        head_sha=head_sha,
    )


def classify_push(repo: Path, *, before_sha: str, head_sha: str) -> Classification:
    return classify_event(
        repo=repo,
        event_name="push",
        base_sha="",
        before_sha=before_sha,
        head_sha=head_sha,
    )


def test_pull_request_uses_three_dot_diff_and_excludes_base_only_changes(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    commit_file(repo, "docs/plans/base.md", "base")
    git(repo, "checkout", "-b", "feature")
    feature_sha = commit_file(repo, "frontend/src/views/DashboardView.vue", "feature")
    git(repo, "checkout", "main")
    base_sha = commit_file(repo, "backend/app/base_only.py", "base only")

    result = classify_pull_request(repo, base_sha=base_sha, head_sha=feature_sha)

    assert result == Classification(
        False,
        True,
        False,
        False,
        frozenset({"frontend"}),
        False,
    )


def test_push_uses_two_dot_diff_for_the_exact_push_range(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    before_sha = commit_file(repo, "docs/plans/base.md", "base")
    head_sha = commit_file(repo, "backend/tests/test_probe.py", "test")

    result = classify_push(repo, before_sha=before_sha, head_sha=head_sha)

    assert result == Classification(
        True,
        False,
        False,
        False,
        frozenset({"backend-check"}),
        False,
    )


def test_push_selects_g2_for_protected_changes(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    before_sha = commit_file(repo, "docs/plans/base.md", "base")
    head_sha = commit_file(repo, "backend/app/core/audit.py", "audit")

    result = classify_push(repo, before_sha=before_sha, head_sha=head_sha)

    assert result == Classification(
        True,
        False,
        True,
        True,
        frozenset({"backend-critical"}),
        False,
        False,
    )


def test_high_risk_pull_request_requires_g2(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    base_sha = commit_file(repo, "docs/plans/base.md", "base")
    git(repo, "checkout", "-b", "feature")
    head_sha = commit_file(repo, "backend/app/core/audit.py", "audit")

    result = classify_pull_request(repo, base_sha=base_sha, head_sha=head_sha)

    assert result == Classification(
        True,
        False,
        True,
        True,
        frozenset({"backend-critical"}),
        False,
        False,
    )


def test_pull_request_keeps_release_control(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    base_sha = commit_file(repo, "docs/plans/base.md", "base")
    git(repo, "checkout", "-b", "feature")
    head_sha = commit_file(repo, "backend/Dockerfile", "FROM scratch")

    result = classify_pull_request(repo, base_sha=base_sha, head_sha=head_sha)

    assert result == Classification(
        True,
        True,
        True,
        True,
        frozenset({"vendor-live"}),
        False,
        True,
    )


def test_ordinary_backend_pull_request_uses_fast_backend_only(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    base_sha = commit_file(repo, "docs/plans/base.md", "base")
    git(repo, "checkout", "-b", "feature")
    head_sha = commit_file(repo, "backend/app/services/dashboard.py", "dashboard")

    result = classify_pull_request(repo, base_sha=base_sha, head_sha=head_sha)

    assert result == Classification(
        True,
        False,
        False,
        False,
        frozenset({"backend-check"}),
        False,
    )


def test_deleting_protected_domain_file_keeps_g2(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    before_sha = commit_file(repo, "backend/app/services/raw_spill.py", "old")
    git(repo, "rm", "--", "backend/app/services/raw_spill.py")
    git(repo, "commit", "-m", "delete")
    head_sha = git(repo, "rev-parse", "HEAD")

    result = classify_push(repo, before_sha=before_sha, head_sha=head_sha)

    assert (result.backend, result.frontend, result.g2, result.security) == (
        True,
        False,
        True,
        True,
    )
    assert result.categories == frozenset({"backend-critical"})
    assert result.full_fallback is False


def test_copying_protected_file_to_ordinary_path_keeps_security(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    before_sha = commit_file(repo, "backend/app/outbox_dispatcher.py", "protected")
    target = repo / "docs" / "copied-outbox.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("protected", encoding="utf-8")
    git(repo, "add", "--", "docs/copied-outbox.py")
    git(repo, "commit", "-m", "copy")
    head_sha = git(repo, "rev-parse", "HEAD")

    result = classify_push(repo, before_sha=before_sha, head_sha=head_sha)

    assert result.security is True
    assert result.g2 is True
    assert result.backend is True
    assert "backend-critical" in result.categories


def test_renaming_security_file_to_ordinary_path_keeps_both_sides(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    before_sha = commit_file(repo, "frontend/src/views/LoginView.vue", "login")
    (repo / "docs").mkdir(exist_ok=True)
    git(repo, "mv", "frontend/src/views/LoginView.vue", "docs/login-moved.md")
    git(repo, "commit", "-m", "rename-escape")
    head_sha = git(repo, "rev-parse", "HEAD")

    result = classify_push(repo, before_sha=before_sha, head_sha=head_sha)

    assert result.frontend is True
    assert result.security is True
    assert "frontend-security" in result.categories


def test_renaming_sensitive_component_to_ordinary_path_keeps_security(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    before_sha = commit_file(
        repo, "frontend/src/components/DailyPasswordChangeDialog.vue", "password"
    )
    (repo / "docs").mkdir(exist_ok=True)
    git(
        repo,
        "mv",
        "frontend/src/components/DailyPasswordChangeDialog.vue",
        "docs/password-moved.md",
    )
    git(repo, "commit", "-m", "rename-component-escape")
    head_sha = git(repo, "rev-parse", "HEAD")

    result = classify_push(repo, before_sha=before_sha, head_sha=head_sha)

    assert result.frontend is True
    assert result.security is True
    assert "frontend-security" in result.categories


def test_copying_sensitive_component_to_ordinary_path_keeps_security(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    before_sha = commit_file(
        repo, "frontend/src/components/ApprovalList.vue", "approval"
    )
    target = repo / "docs" / "copied-approval.vue"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("approval", encoding="utf-8")
    git(repo, "add", "--", "docs/copied-approval.vue")
    git(repo, "commit", "-m", "copy-component")
    head_sha = git(repo, "rev-parse", "HEAD")

    result = classify_push(repo, before_sha=before_sha, head_sha=head_sha)

    assert result.security is True
    assert result.frontend is True
    assert "frontend-security" in result.categories


def test_renaming_frontend_root_entry_to_ordinary_path_keeps_security(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    before_sha = commit_file(repo, "frontend/src/main.ts", "bootstrap")
    (repo / "docs").mkdir(exist_ok=True)
    git(repo, "mv", "frontend/src/main.ts", "docs/main-moved.md")
    git(repo, "commit", "-m", "rename-root-entry-escape")
    head_sha = git(repo, "rev-parse", "HEAD")

    result = classify_push(repo, before_sha=before_sha, head_sha=head_sha)

    assert result.frontend is True
    assert result.security is True
    assert "frontend-security" in result.categories


def test_copying_frontend_root_entry_to_ordinary_path_keeps_security(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    before_sha = commit_file(repo, "frontend/src/main.ts", "bootstrap")
    target = repo / "docs" / "copied-main.ts"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("bootstrap", encoding="utf-8")
    git(repo, "add", "--", "docs/copied-main.ts")
    git(repo, "commit", "-m", "copy-root-entry")
    head_sha = git(repo, "rev-parse", "HEAD")

    result = classify_push(repo, before_sha=before_sha, head_sha=head_sha)

    assert result.security is True
    assert result.frontend is True
    assert "frontend-security" in result.categories


def test_new_frontend_root_entry_defaults_to_security(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    before_sha = commit_file(repo, "docs/note.md", "note")
    head_sha = commit_file(repo, "frontend/src/bootstrap.ts", "createPinia()")

    result = classify_push(repo, before_sha=before_sha, head_sha=head_sha)

    assert result.frontend is True
    assert result.security is True
    assert "frontend-security" in result.categories


def test_renaming_protected_lifeline_keeps_g2_without_forcing_full(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    before_sha = commit_file(repo, "backend/app/services/usage_ledger.py", "old")
    git(
        repo,
        "mv",
        "backend/app/services/usage_ledger.py",
        "backend/app/services/usage_ledger_renamed.py",
    )
    git(repo, "commit", "-m", "rename")
    head_sha = git(repo, "rev-parse", "HEAD")

    result = classify_push(repo, before_sha=before_sha, head_sha=head_sha)

    assert (result.backend, result.frontend, result.g2, result.security) == (
        True,
        False,
        True,
        True,
    )
    assert result.full_fallback is False
    assert result.categories == frozenset({"backend-critical"})


def test_rename_classifies_both_old_and_new_paths(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    before_sha = commit_file(repo, "frontend/src/Old.vue", "old")
    (repo / "new-top-level").mkdir()
    git(repo, "mv", "frontend/src/Old.vue", "new-top-level/renamed.txt")
    git(repo, "commit", "-m", "rename")
    head_sha = git(repo, "rev-parse", "HEAD")

    result = classify_push(repo, before_sha=before_sha, head_sha=head_sha)

    assert (result.backend, result.frontend, result.g2) == (True, True, True)
    assert result.full_fallback is True
    assert result.categories == frozenset({"frontend-security", "unknown"})


def test_nul_diff_preserves_spaces_and_newlines_in_filename(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    before_sha = commit_file(repo, "docs/plans/base.md", "base")
    head_sha = commit_file(repo, "docs/plans/line with space\nand break.md", "probe")

    result = classify_push(repo, before_sha=before_sha, head_sha=head_sha)

    assert result == Classification(
        False,
        False,
        False,
        False,
        frozenset({"ordinary-doc"}),
        False,
    )


@pytest.mark.parametrize("event_name", ["workflow_dispatch", "schedule"])
def test_manual_and_scheduled_events_force_all_without_git(
    tmp_path: Path,
    event_name: str,
) -> None:
    result = classify_event(
        repo=tmp_path / "missing-repo",
        event_name=event_name,
        base_sha="",
        before_sha="",
        head_sha="",
    )

    assert result == Classification(
        True,
        True,
        True,
        True,
        frozenset({f"forced-{event_name}"}),
        True,
        True,
    )


@pytest.mark.parametrize(
    ("event_name", "base_sha", "before_sha", "head_sha", "reason"),
    [
        ("pull_request", "", "", "head", "missing-pr-sha"),
        ("push", "", ZERO_SHA, "head", "missing-push-sha"),
        ("push", "", "before", "", "missing-push-sha"),
        ("repository_dispatch", "", "", "", "unsupported-event"),
        ("post_merge", "", "", "", "unsupported-event"),
    ],
)
def test_unreliable_event_metadata_fails_closed(
    tmp_path: Path,
    event_name: str,
    base_sha: str,
    before_sha: str,
    head_sha: str,
    reason: str,
) -> None:
    result = classify_event(
        repo=tmp_path / "missing-repo",
        event_name=event_name,
        base_sha=base_sha,
        before_sha=before_sha,
        head_sha=head_sha,
    )

    assert result == Classification(
        True,
        True,
        True,
        True,
        frozenset({reason}),
        True,
        True,
    )


def test_reliable_but_empty_diff_forces_all(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    head_sha = commit_file(repo, "docs/plans/base.md", "base")

    result = classify_push(repo, before_sha=head_sha, head_sha=head_sha)

    assert result == Classification(
        True,
        True,
        True,
        True,
        frozenset({"empty-diff"}),
        True,
        True,
    )


def test_git_failure_is_not_converted_to_successful_outputs(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    commit_file(repo, "docs/plans/base.md", "base")

    with pytest.raises(ChangeDetectionError, match="git diff failed"):
        classify_push(repo, before_sha="missing-before", head_sha="missing-head")


def test_github_outputs_contain_only_boolean_job_flags(tmp_path: Path) -> None:
    output = tmp_path / "github-output"
    result = Classification(
        False,
        True,
        False,
        False,
        frozenset({"frontend"}),
        False,
    )

    write_github_outputs(output, result)

    assert output.read_text(encoding="utf-8").splitlines() == [
        "backend=false",
        "frontend=true",
        "g2=false",
        "security=false",
        "release_control=false",
    ]


def test_cli_writes_forced_outputs_without_echoing_paths(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = tmp_path / "github-output"

    exit_code = main(
        [
            "--event-name",
            "schedule",
            "--github-output",
            str(output),
            "--repo",
            str(tmp_path / "missing-repo"),
        ]
    )

    assert exit_code == 0
    assert output.read_text(encoding="utf-8").splitlines() == [
        "backend=true",
        "frontend=true",
        "g2=true",
        "security=true",
        "release_control=true",
    ]
    captured = capsys.readouterr()
    assert "changed_files=0" in captured.out
    assert "missing-repo" not in captured.out + captured.err


def test_cli_rejects_retired_evidence_override(tmp_path: Path) -> None:
    output = tmp_path / "outputs"
    with pytest.raises(SystemExit) as error:
        main([
            "--event-name", "workflow_dispatch",
            "--github-output", str(output),
            "--trusted-pr-evidence", "true",
        ])
    assert error.value.code == 2
    assert not output.exists()
