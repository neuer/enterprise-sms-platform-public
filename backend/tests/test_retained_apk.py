from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT / "deploy/vendor-apk"
sys.path.insert(0, str(ROOT / "scripts"))

BUSYBOX_PACKAGES = ("busybox", "busybox-binsh", "ssl_client")
# Alpine 3.24 的 aarch64 补丁待发布。补齐后恢复整个组件的双架构同版断言。
BUSYBOX_324 = {"x86_64": "1.37.0-r35", "aarch64": "1.37.0-r32"}
SQLITE_324 = {"x86_64": "3.54.1-r1", "aarch64": "3.54.1-r0"}


def test_retained_packages_match_complete_dual_architecture_manifest() -> None:
    manifest = json.loads((ASSETS / "manifest.json").read_text())
    assert manifest["schema_version"] == 1
    expected_pool: set[Path] = set()
    seen_component_entries: set[tuple[str, str, str]] = set()
    components: dict[str, dict[str, set[tuple[str, str]]]] = {}
    checksums: dict[Path, list[str]] = {}
    for record in manifest["packages"]:
        component, architecture = record["component"], record["architecture"]
        assert component in {"web", "postgres", "api", "redis"}
        assert architecture in {"x86_64", "aarch64"}
        assert record["origin"] == "dl-cdn.alpinelinux.org/alpine"
        assert record["repository"] == ("v3.21/main" if component == "redis" else "v3.24/main")
        assert record["license"]
        filename = f"{record['package']}-{record['version']}.apk"
        assert filename == record["filename"]
        entry_key = (component, architecture, record["package"])
        assert entry_key not in seen_component_entries
        seen_component_entries.add(entry_key)
        path = ASSETS / "pool" / architecture / filename
        expected_pool.add(path)
        assert not path.is_symlink()
        assert hashlib.sha256(path.read_bytes()).hexdigest() == record["sha256"]
        checksum_dir = ASSETS / component / architecture
        checksums.setdefault(checksum_dir, []).append(f"{record['sha256']}  {filename}")
        components.setdefault(component, {}).setdefault(architecture, set()).add(
            (record["package"], record["version"])
        )
    assert expected_pool == set(ASSETS.glob("**/*.apk"))
    assert set(components) == {"web", "postgres", "api", "redis"}
    for component, architectures in components.items():
        assert set(architectures) == {"x86_64", "aarch64"}
        common = architectures["x86_64"] & architectures["aarch64"]
        for arch, packages in architectures.items():
            pinned: set[tuple[str, str]] = set()
            if component != "redis":
                pinned.update((name, BUSYBOX_324[arch]) for name in BUSYBOX_PACKAGES)
            if component == "api":
                pinned.add(("sqlite-libs", SQLITE_324[arch]))
            assert packages - common == pinned
    for directory, lines in checksums.items():
        assert sorted((directory / "SHA256SUMS").read_text().splitlines()) == sorted(lines)


@pytest.mark.parametrize("architecture", ["x86_64", "aarch64"])
def test_web_retains_fixed_brotli_decoder_for_each_architecture(architecture: str) -> None:
    """固定 Nginx 基底的 Brotli 解码器必须由双架构安全修复包覆盖。"""
    manifest = json.loads((ASSETS / "manifest.json").read_text())
    versions = [
        record["version"]
        for record in manifest["packages"]
        if record["component"] == "web"
        and record["architecture"] == architecture
        and record["package"] == "brotli-libs"
    ]
    assert versions == ["1.2.1-r0"]


@pytest.mark.parametrize("architecture", ["x86_64", "aarch64"])
@pytest.mark.parametrize("package", ["curl", "libcurl"])
def test_web_retains_fixed_curl_for_each_architecture(architecture: str, package: str) -> None:
    """两架构均覆盖 HTTP/2 upload UAF（CVE-2026-92392）的命令行和共享库。"""
    manifest = json.loads((ASSETS / "manifest.json").read_text())
    versions = [
        record["version"]
        for record in manifest["packages"]
        if record["component"] == "web"
        and record["architecture"] == architecture
        and record["package"] == package
    ]
    assert versions == ["8.23.0-r0"]


@pytest.mark.parametrize("architecture", ["x86_64", "aarch64"])
def test_web_retains_fixed_expat_for_each_architecture(architecture: str) -> None:
    """两架构均覆盖 Expat 2.10.0 修复的四项 XML 解析安全缺陷。"""
    manifest = json.loads((ASSETS / "manifest.json").read_text())
    versions = [
        record["version"]
        for record in manifest["packages"]
        if record["component"] == "web"
        and record["architecture"] == architecture
        and record["package"] == "libexpat"
    ]
    assert versions == ["2.10.0-r0"]


@pytest.mark.parametrize("architecture", ["x86_64", "aarch64"])
def test_python_runtime_images_retain_fixed_sqlite(architecture: str) -> None:
    """API 与 mailer 共用的签名包清单须包含 SQLite 安全更新。"""
    manifest = json.loads((ASSETS / "manifest.json").read_text())
    assert any(
        record["component"] == "api"
        and record["architecture"] == architecture
        and record["package"] == "sqlite-libs"
        and record["version"] == SQLITE_324[architecture]
        for record in manifest["packages"]
    )


@pytest.mark.parametrize("architecture", ["x86_64", "aarch64"])
@pytest.mark.parametrize("component", ["api", "postgres"])
def test_krb5_libs_retained_for_images_that_ship_it(architecture: str, component: str) -> None:
    """API、mailer 和 PostgreSQL 使用与基础镜像同系列的 Kerberos 安全更新。"""
    manifest = json.loads((ASSETS / "manifest.json").read_text())
    versions = [
        record["version"]
        for record in manifest["packages"]
        if record["component"] == component
        and record["architecture"] == architecture
        and record["package"] == "krb5-libs"
    ]
    assert versions == ["1.22.4-r0"]


@pytest.mark.parametrize("architecture", ["x86_64", "aarch64"])
@pytest.mark.parametrize("component", ["web", "postgres"])
@pytest.mark.parametrize(
    ("package", "version"), [("libxslt", "1.1.43-r4"), ("libxml2", "2.13.9-r5")]
)
def test_xml_libraries_retained_for_images_that_ship_them(
    architecture: str, component: str, package: str, version: str
) -> None:
    """Web 与 PostgreSQL 在两种架构上均需覆盖基础层的 XML 库。"""
    manifest = json.loads((ASSETS / "manifest.json").read_text())
    versions = [
        record["version"]
        for record in manifest["packages"]
        if record["component"] == component
        and record["architecture"] == architecture
        and record["package"] == package
    ]
    assert versions == [version]


@pytest.mark.parametrize("architecture", ["x86_64", "aarch64"])
@pytest.mark.parametrize("component", ["api", "web", "postgres"])
@pytest.mark.parametrize("package", ["libcrypto3", "libssl3"])
def test_openssl_libraries_retained_for_alpine_324_images(
    architecture: str, component: str, package: str
) -> None:
    """API/mailer、Web 与 PostgreSQL 均以 3.5.10-r0 覆盖基础层 OpenSSL（CVE-2026-124709）。"""
    manifest = json.loads((ASSETS / "manifest.json").read_text())
    versions = [
        record["version"]
        for record in manifest["packages"]
        if record["component"] == component
        and record["architecture"] == architecture
        and record["package"] == package
    ]
    assert versions == ["3.5.10-r0"]


@pytest.mark.parametrize("architecture", ["x86_64", "aarch64"])
@pytest.mark.parametrize("component", ["api", "web", "postgres", "redis"])
@pytest.mark.parametrize("package", BUSYBOX_PACKAGES)
def test_busybox_packages_retained_for_all_runtime_images(
    architecture: str, component: str, package: str
) -> None:
    """核心四镜像与独立 mailer 均以双架构签名包覆盖基础层 BusyBox（CVE-2026-140044）。"""
    manifest = json.loads((ASSETS / "manifest.json").read_text())
    versions = [
        record["version"]
        for record in manifest["packages"]
        if record["component"] == component
        and record["architecture"] == architecture
        and record["package"] == package
    ]
    assert versions == ["1.37.0-r15" if component == "redis" else BUSYBOX_324[architecture]]


@pytest.mark.parametrize(
    "path",
    ["deploy/vendor-apk/pool/x86_64/libexpat-2.10.0-r0.apk", "deploy/install-retained-apk.sh"],
)
def test_retained_package_changes_require_release_control(path: str) -> None:
    from classify_ci_changes import classify_paths

    classification = classify_paths([path])
    assert classification.g2
    assert classification.security
    assert classification.release_control
