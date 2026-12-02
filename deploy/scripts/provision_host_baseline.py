#!/usr/bin/python3 -I
"""零外部依赖原生宿主 IaC 基线编排器（nftables 防火墙隔离 + Nginx 外部 TLS 终结）。

采用 CommandRunner 协议注入设计，支持 plan / apply / verify / status 子命令：
- 严格拒绝 manifest 控制字符、引号、分号、花括号、换行等模板注入向量；
- 严格校验 allowed_vpn_cidrs 必须为私网网段，拒绝 0.0.0.0/0、::/0 或公网地址；
- apply 先在暂存文件完成 nft -c -f 与 nginx -t -c 预检，通过后才原子替换目标文件并落盘状态。
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, Protocol, TextIO
from urllib.parse import urlsplit

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from render_trusted_proxy_conf import parse_trusted_proxy_cidrs  # noqa: E402
from secret_primitives import (  # noqa: E402
    LockFileNotRegularError,
    acquire_exclusive_lock,
    fsync_directory,
    inspect_safe_absolute_path,
    lstat_optional,
    release_exclusive_lock,
    stat_mode,
    write_all_bytes,
)

ROOT: Final = Path(__file__).resolve().parents[2]
DEFAULT_TEMPLATE_DIR: Final = ROOT / "deploy" / "host-baseline"
DEFAULT_MANIFEST_PATH: Final = Path("/etc/sms-platform/host-baseline-manifest.json")
DEFAULT_ETC_DIR: Final = Path("/etc/sms-platform")
DEFAULT_NFT_TARGET: Final = Path("/etc/nftables.d/sms-platform.nft")
DEFAULT_NGINX_TARGET: Final = Path("/etc/nginx/conf.d/sms-platform-tls.conf")

STATE_FILE_NAME: Final = "host-baseline-state.json"
LOCK_FILE_NAME: Final = ".host-baseline.lock"
NFT_BINARY: Final = "/usr/sbin/nft"
NGINX_BINARY: Final = "/usr/sbin/nginx"

SCHEMA_VERSION: Final = 1
COMMAND_TIMEOUT_SECONDS: Final = 30
MAX_MANIFEST_BYTES: Final = 64 * 1024
MAX_STATE_BYTES: Final = 64 * 1024
MAX_COMMAND_OUTPUT_BYTES: Final = 1024 * 1024

FORBIDDEN_INJECTION_CHARS: Final = frozenset({"'", '"', "`", ";", "{", "}", "$", "\\", "#"})
SAFE_HOSTNAME_RE: Final = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
SAFE_POSIX_PATH_RE: Final = re.compile(r"^/[A-Za-z0-9._/-]{1,511}$")
FORBIDDEN_SERVICE_PORTS: Final = frozenset({8000, 8080, 9028})
EXPECTED_MANIFEST_KEYS: Final = frozenset(
    {
        "allowed_vpn_cidrs",
        "http_redirect_port",
        "https_listen_port",
        "https_origin",
        "schema_version",
        "ssh_port",
        "tls_cert_path",
        "tls_key_path",
        "topology_profile",
        "upstream_http",
    }
)

TopologyProfile = Literal["enterprise-5vmdk", "single-disk-standard"]
BaselineAction = Literal["plan", "apply", "verify", "status"]


class HostBaselineError(RuntimeError):
    """宿主 IaC 基线校验、预检或原子安装失败。"""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass(frozen=True, slots=True)
class CommandResult:
    """受控外部命令调用返回结果。"""

    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""


class CommandRunner(Protocol):
    """宿主命令执行协议，供离线单元测试确定性注入。"""

    def run(self, argv: Sequence[str], *, timeout_seconds: int = 30) -> CommandResult: ...


class SubprocessRunner:
    """仅执行绝对路径固定参数数组的受控子进程运行器。"""

    def run(
        self, argv: Sequence[str], *, timeout_seconds: int = COMMAND_TIMEOUT_SECONDS,
    ) -> CommandResult:
        if not argv or not Path(argv[0]).is_absolute():
            return CommandResult(126)
        try:
            completed = subprocess.run(
                list(argv),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
                shell=False,
                timeout=timeout_seconds,
                env={
                    "LANG": "C",
                    "LC_ALL": "C",
                    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                    "PYTHONNOUSERSITE": "1",
                },
            )
        except FileNotFoundError:
            return CommandResult(127)
        except subprocess.TimeoutExpired:
            return CommandResult(124)
        except OSError:
            return CommandResult(126)
        if len(completed.stdout) + len(completed.stderr) > MAX_COMMAND_OUTPUT_BYTES:
            return CommandResult(125)
        return CommandResult(completed.returncode, completed.stdout, completed.stderr)


@dataclass(frozen=True, slots=True)
class HostBaselineManifest:
    """经严格注入与网络边界校验后的宿主基线清单。"""

    topology_profile: TopologyProfile
    https_origin: str
    server_name: str
    http_redirect_port: int
    https_listen_port: int
    upstream_http: str
    upstream_port: int
    tls_cert_path: str
    tls_key_path: str
    allowed_vpn_cidrs: tuple[str, ...]
    ssh_port: int
    sha256: str


def _require_safe_scalar(raw: object, field: str) -> str:
    """拒绝空白、控制字符及任何模板或守护进程配置注入字符。"""

    if not isinstance(raw, str) or not raw:
        raise HostBaselineError("manifest_field_type_invalid", field)
    for char in raw:
        codepoint = ord(char)
        if codepoint <= 0x20 or codepoint >= 0x7F or char in FORBIDDEN_INJECTION_CHARS:
            raise HostBaselineError("manifest_injection_rejected", field)
    return raw


def _require_port(raw: object, field: str) -> int:
    if type(raw) is not int or not 1 <= raw <= 65535:
        raise HostBaselineError("manifest_port_invalid", field)
    if raw in FORBIDDEN_SERVICE_PORTS:
        raise HostBaselineError("manifest_port_reserved", field)
    return raw


def _parse_strict_json_object(raw_bytes: bytes) -> dict[str, object]:
    if not raw_bytes or len(raw_bytes) > MAX_MANIFEST_BYTES:
        raise HostBaselineError("manifest_size_invalid")

    def reject_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise HostBaselineError("manifest_duplicate_key", key)
            result[key] = value
        return result

    try:
        parsed = json.loads(raw_bytes.decode("utf-8"), object_pairs_hook=reject_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HostBaselineError("manifest_json_invalid") from exc
    if not isinstance(parsed, dict):
        raise HostBaselineError("manifest_not_object")
    return parsed


def parse_manifest(raw_bytes: bytes) -> HostBaselineManifest:
    """解析并校验宿主基线 manifest 全部字段与安全约束。"""

    data = _parse_strict_json_object(raw_bytes)
    if frozenset(data) != EXPECTED_MANIFEST_KEYS:
        raise HostBaselineError("manifest_keys_invalid")
    if type(data["schema_version"]) is not int or data["schema_version"] != SCHEMA_VERSION:
        raise HostBaselineError("manifest_schema_version_invalid")

    profile_raw = _require_safe_scalar(data["topology_profile"], "topology_profile")
    if profile_raw not in ("enterprise-5vmdk", "single-disk-standard"):
        raise HostBaselineError("manifest_topology_invalid")
    topology: TopologyProfile = (
        "enterprise-5vmdk" if profile_raw == "enterprise-5vmdk" else "single-disk-standard"
    )

    http_redirect_port = _require_port(data["http_redirect_port"], "http_redirect_port")
    https_listen_port = _require_port(data["https_listen_port"], "https_listen_port")
    ssh_port = _require_port(data["ssh_port"], "ssh_port")
    if len({http_redirect_port, https_listen_port, ssh_port}) != 3:
        raise HostBaselineError("manifest_ports_collide")

    https_origin = _require_safe_scalar(data["https_origin"], "https_origin")
    parsed_origin = urlsplit(https_origin)
    if (
        parsed_origin.scheme != "https"
        or not parsed_origin.hostname
        or parsed_origin.username is not None
        or parsed_origin.password is not None
        or parsed_origin.path not in ("", "/")
        or parsed_origin.query
        or parsed_origin.fragment
        or https_origin.endswith("/")
    ):
        raise HostBaselineError("manifest_https_origin_invalid")
    origin_port = parsed_origin.port or 443
    if origin_port != https_listen_port:
        raise HostBaselineError("manifest_origin_port_mismatch")
    hostname = parsed_origin.hostname
    try:
        host_ip = ipaddress.ip_address(hostname)
        if host_ip.is_unspecified or host_ip.is_global:
            raise HostBaselineError("manifest_origin_host_unsafe")
    except ValueError as exc:
        if SAFE_HOSTNAME_RE.fullmatch(hostname) is None:
            raise HostBaselineError("manifest_origin_host_invalid") from exc

    upstream_http = _require_safe_scalar(data["upstream_http"], "upstream_http")
    up_host_raw, sep, up_port_raw = upstream_http.rpartition(":")
    if not sep or not up_host_raw or not up_port_raw.isdigit():
        raise HostBaselineError("manifest_upstream_invalid")
    up_port = int(up_port_raw, 10)
    if (
        not 1 <= up_port <= 65535
        or up_port in FORBIDDEN_SERVICE_PORTS
        or up_port in {http_redirect_port, https_listen_port, ssh_port}
    ):
        raise HostBaselineError("manifest_upstream_port_invalid")
    unwrapped_host = (
        up_host_raw[1:-1]
        if up_host_raw.startswith("[") and up_host_raw.endswith("]")
        else up_host_raw
    )
    try:
        up_ip = ipaddress.ip_address(unwrapped_host)
    except ValueError as exc:
        raise HostBaselineError("manifest_upstream_ip_invalid") from exc
    if up_ip.is_unspecified or not (up_ip.is_loopback or up_ip.is_private):
        raise HostBaselineError("manifest_upstream_ip_unsafe")

    tls_cert = _require_safe_scalar(data["tls_cert_path"], "tls_cert_path")
    tls_key = _require_safe_scalar(data["tls_key_path"], "tls_key_path")
    for field_name, path_str in (("tls_cert_path", tls_cert), ("tls_key_path", tls_key)):
        candidate = Path(path_str)
        if (
            SAFE_POSIX_PATH_RE.fullmatch(path_str) is None
            or ".." in candidate.parts
            or str(candidate) != path_str
        ):
            raise HostBaselineError("manifest_tls_path_invalid", field_name)
    if tls_cert == tls_key:
        raise HostBaselineError("manifest_tls_paths_identical")

    cidrs_raw = data["allowed_vpn_cidrs"]
    if not isinstance(cidrs_raw, list) or not 1 <= len(cidrs_raw) <= 64:
        raise HostBaselineError("manifest_vpn_cidrs_invalid")
    seen_cidrs: list[str] = []
    for item in cidrs_raw:
        cidr_text = _require_safe_scalar(item, "allowed_vpn_cidrs")
        try:
            network = ipaddress.ip_network(cidr_text, strict=True)
        except ValueError as exc:
            raise HostBaselineError("manifest_cidr_invalid", cidr_text) from exc
        if network.prefixlen == 0 or network.is_unspecified:
            raise HostBaselineError("wildcard_cidr_rejected", cidr_text)
        if (
            not network.is_private
            or network.is_global
            or network.is_loopback
            or network.is_multicast
            or network.is_link_local
        ):
            raise HostBaselineError("non_private_cidr_rejected", cidr_text)
        canonical_cidr = str(network)
        if canonical_cidr in seen_cidrs:
            raise HostBaselineError("duplicate_cidr_rejected", canonical_cidr)
        seen_cidrs.append(canonical_cidr)

    canonical_manifest = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("ascii")
    return HostBaselineManifest(
        topology_profile=topology,
        https_origin=https_origin,
        server_name=hostname,
        http_redirect_port=http_redirect_port,
        https_listen_port=https_listen_port,
        upstream_http=upstream_http,
        upstream_port=up_port,
        tls_cert_path=tls_cert,
        tls_key_path=tls_key,
        allowed_vpn_cidrs=tuple(seen_cidrs),
        ssh_port=ssh_port,
        sha256=hashlib.sha256(canonical_manifest).hexdigest(),
    )


def _parse_env_value(raw_val: str) -> str:
    """解析 .env 标量值：引号包裹值去引号，未加引号值先截断空白后紧跟的 # 行内注释。"""

    trimmed = raw_val.strip()
    if not trimmed or trimmed.startswith("#"):
        return ""
    if trimmed[0] in {"'", '"'}:
        quote = trimmed[0]
        end_idx = trimmed.find(quote, 1)
        if end_idx != -1:
            tail = trimmed[end_idx + 1 :].strip()
            if not tail or tail.startswith("#"):
                return trimmed[1:end_idx]
    comment_match = re.search(r"\s+#", trimmed)
    if comment_match is not None:
        trimmed = trimmed[: comment_match.start()]
    return trimmed.strip()


def _lstat_optional(path: Path) -> os.stat_result | None:
    try:
        return lstat_optional(path)
    except OSError as exc:
        raise HostBaselineError("path_inspect_failed") from exc


def _validate_no_symlink_ancestors(path: Path, label: str) -> None:
    try:
        safety = inspect_safe_absolute_path(path)
    except OSError as exc:
        raise HostBaselineError("path_inspect_failed") from exc
    if safety == "not_normalized":
        raise HostBaselineError("invalid_path", label)
    if safety == "symlink_ancestor":
        raise HostBaselineError("symlink_forbidden", label)


_fsync_directory = fsync_directory


def _atomic_write_file(
    target: Path, payload: bytes, mode: int, owner: tuple[int, int], *, allow_current_owner: bool,
) -> None:
    _validate_no_symlink_ancestors(target, target.name)
    target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    existing = _lstat_optional(target)
    if existing is not None and (
        not stat.S_ISREG(existing.st_mode) or stat.S_ISLNK(existing.st_mode)
    ):
        raise HostBaselineError("target_not_regular", target.name)
    temp_path = target.parent / f".tmp-{target.name}-{secrets.token_hex(8)}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(temp_path, flags, mode)
    try:
        try:
            write_all_bytes(fd, payload)
            if not allow_current_owner:
                os.fchown(fd, owner[0], owner[1])
            os.fchmod(fd, mode)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp_path, target)
        fsync_directory(target.parent)
    finally:
        with contextlib.suppress(FileNotFoundError):
            temp_path.unlink()


@dataclass(slots=True)
class HostBaselineProvisioner:
    """原生声明式宿主防火墙与外部 TLS 终结编排器。"""

    manifest_path: Path = DEFAULT_MANIFEST_PATH
    etc_dir: Path = DEFAULT_ETC_DIR
    nft_target: Path = DEFAULT_NFT_TARGET
    nginx_target: Path = DEFAULT_NGINX_TARGET
    template_dir: Path = DEFAULT_TEMPLATE_DIR
    allow_current_owner: bool = False
    runner: CommandRunner = SubprocessRunner()

    @property
    def state_path(self) -> Path:
        return self.etc_dir / STATE_FILE_NAME

    def _expected_owner(self) -> tuple[int, int]:
        return (os.geteuid(), os.getegid()) if self.allow_current_owner else (0, 0)

    def _load_manifest(self) -> HostBaselineManifest:
        _validate_no_symlink_ancestors(self.manifest_path, "manifest")
        meta = _lstat_optional(self.manifest_path)
        if meta is None or not stat.S_ISREG(meta.st_mode) or stat.S_ISLNK(meta.st_mode):
            raise HostBaselineError("manifest_missing")
        try:
            raw_bytes = self.manifest_path.read_bytes()
        except OSError as exc:
            raise HostBaselineError("manifest_read_failed") from exc
        manifest = parse_manifest(raw_bytes)
        self._check_topology_fence(manifest.topology_profile)
        self._check_platform_env_proxy_contract()
        return manifest

    def _read_storage_state_profile(self) -> str | None:
        prod_state_path = self.etc_dir / "production-storage-state.json"
        if _lstat_optional(prod_state_path) is None:
            return None
        try:
            doc = json.loads(prod_state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HostBaselineError("storage_state_invalid") from exc
        if not isinstance(doc, dict):
            raise HostBaselineError("storage_state_invalid")
        raw_profile = doc.get("topology_profile", "enterprise-5vmdk")
        if raw_profile not in ("enterprise-5vmdk", "single-disk-standard"):
            raise HostBaselineError("storage_state_invalid")
        return str(raw_profile)

    def _check_topology_fence(self, profile: TopologyProfile) -> None:
        _validate_no_symlink_ancestors(self.etc_dir, "etc_dir")
        stored_profile = self._read_storage_state_profile()
        has_prod_assets = _lstat_optional(self.etc_dir / "production-host-assets.json") is not None
        has_single_disk = _lstat_optional(self.etc_dir / "standard-storage-state.json") is not None
        if profile == "single-disk-standard" and (
            has_prod_assets
            or (stored_profile is not None and stored_profile != "single-disk-standard")
        ):
            raise HostBaselineError("topology_conflict_production_five_vmdk")
        if profile == "enterprise-5vmdk" and (
            has_single_disk or stored_profile == "single-disk-standard"
        ):
            raise HostBaselineError("topology_conflict_single_disk_state")

    def _check_platform_env_proxy_contract(self) -> None:
        env_path = self.etc_dir / "platform.env"
        meta = _lstat_optional(env_path)
        if meta is None:
            return
        if not stat.S_ISREG(meta.st_mode) or stat.S_ISLNK(meta.st_mode):
            raise HostBaselineError("platform_env_invalid")
        try:
            lines = env_path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as exc:
            raise HostBaselineError("platform_env_invalid") from exc
        kv: dict[str, str] = {}
        for line in lines:
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, _, val = stripped.partition("=")
            kv[key.strip()] = _parse_env_value(val)
        if kv.get("SMS_EXTERNAL_TLS_MODE") != "1":
            raise HostBaselineError("platform_env_tls_mode_mismatch")
        raw_cidrs_text = kv.get("SMS_TRUSTED_PROXY_CIDRS", "")
        if not any(part.strip() for part in raw_cidrs_text.split(",")):
            raise HostBaselineError("platform_env_trusted_proxy_missing")
        try:
            nets = parse_trusted_proxy_cidrs(raw_cidrs_text)
        except ValueError as exc:
            raise HostBaselineError("platform_env_trusted_proxy_invalid") from exc
        required_ip = ipaddress.ip_address("172.31.250.1")
        if not any(required_ip.version == net.version and required_ip in net for net in nets):
            raise HostBaselineError("platform_env_trusted_proxy_missing", str(required_ip))

    def render_configs(self, manifest: HostBaselineManifest) -> tuple[bytes, bytes]:
        """渲染 nftables 与 Nginx TLS 配置文件并确保无残留占位符。"""

        nft_tmpl_path = self.template_dir / "nftables" / "sms-platform.nft.tmpl"
        nginx_tmpl_path = self.template_dir / "nginx-tls" / "sms-platform-tls.conf.tmpl"
        try:
            nft_tmpl = nft_tmpl_path.read_text(encoding="utf-8")
            nginx_tmpl = nginx_tmpl_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise HostBaselineError("template_missing") from exc

        ports_expr = (
            f"{{ {manifest.ssh_port}, {manifest.http_redirect_port}, "
            f"{manifest.https_listen_port} }}"
        )
        vpn_lines: list[str] = []
        for cidr in manifest.allowed_vpn_cidrs:
            family = "ip6" if ":" in cidr else "ip"
            vpn_lines.append(f"        {family} saddr {cidr} tcp dport {ports_expr} accept")

        blocked_ports = [80, 443, 8080, 8443, 8000, 9028]
        if manifest.upstream_port not in blocked_ports:
            blocked_ports.append(manifest.upstream_port)

        replacements = {
            "{{BLOCKED_HOST_PORTS}}": ", ".join(str(p) for p in blocked_ports),
            "{{HTTP_REDIRECT_PORT}}": str(manifest.http_redirect_port),
            "{{HTTPS_LISTEN_PORT}}": str(manifest.https_listen_port),
            "{{HTTPS_ORIGIN}}": manifest.https_origin,
            "{{SERVER_NAME}}": manifest.server_name,
            "{{SSH_PORT}}": str(manifest.ssh_port),
            "{{TLS_CERT_PATH}}": manifest.tls_cert_path,
            "{{TLS_KEY_PATH}}": manifest.tls_key_path,
            "{{UPSTREAM_HTTP}}": manifest.upstream_http,
            "{{UPSTREAM_PORT}}": str(manifest.upstream_port),
            "{{VPN_ALLOW_RULES}}": "\n".join(vpn_lines),
        }
        nft_rendered = nft_tmpl
        nginx_rendered = nginx_tmpl
        for token, value in replacements.items():
            nft_rendered = nft_rendered.replace(token, value)
            nginx_rendered = nginx_rendered.replace(token, value)
        open_brace = "{" + "{"
        close_brace = "}" + "}"
        if (
            open_brace in nft_rendered
            or close_brace in nft_rendered
            or open_brace in nginx_rendered
            or close_brace in nginx_rendered
        ):
            raise HostBaselineError("template_unresolved_placeholder")
        return nft_rendered.encode("utf-8"), nginx_rendered.encode("utf-8")

    @contextlib.contextmanager
    def _lock(self) -> Iterator[None]:
        _validate_no_symlink_ancestors(self.etc_dir, "etc_dir")
        self.etc_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        try:
            fd = acquire_exclusive_lock(self.etc_dir / LOCK_FILE_NAME)
        except BlockingIOError as exc:
            raise HostBaselineError("lock_already_held") from exc
        except LockFileNotRegularError as exc:
            raise HostBaselineError("lock_not_regular") from exc
        try:
            yield
        finally:
            release_exclusive_lock(fd)

    def plan(self) -> dict[str, object]:
        """只读校验 manifest 并输出目标配置 SHA-256 计划。"""

        manifest = self._load_manifest()
        nft_bytes, nginx_bytes = self.render_configs(manifest)
        return {
            "action": "plan",
            "allowed_vpn_cidrs": list(manifest.allowed_vpn_cidrs),
            "files": {
                "nftables": {
                    "path": str(self.nft_target),
                    "sha256": hashlib.sha256(nft_bytes).hexdigest(),
                },
                "nginx_tls": {
                    "path": str(self.nginx_target),
                    "sha256": hashlib.sha256(nginx_bytes).hexdigest(),
                },
            },
            "https_origin": manifest.https_origin,
            "manifest_sha256": manifest.sha256,
            "status": "ready",
            "topology_profile": manifest.topology_profile,
        }

    def apply(self, *, skip_daemon_syntax_check: bool = False) -> dict[str, object]:
        """预检渲染配置语法后原子写入目标文件与 host-baseline-state.json。"""

        if not self.allow_current_owner and (os.geteuid() != 0 or os.getegid() != 0):
            raise HostBaselineError("root_required")
        manifest = self._load_manifest()
        nft_bytes, nginx_bytes = self.render_configs(manifest)
        owner = self._expected_owner()

        with self._lock():
            self._check_topology_fence(manifest.topology_profile)
            staging_dir = self.etc_dir / f".staging-host-baseline-{secrets.token_hex(8)}"
            staging_dir.mkdir(mode=0o700)
            try:
                staged_nft = staging_dir / "sms-platform.nft"
                staged_nginx = staging_dir / "sms-platform-tls.conf"
                staged_nft.write_bytes(nft_bytes)
                staged_nginx.write_bytes(nginx_bytes)

                if not skip_daemon_syntax_check:
                    nft_res = self.runner.run([NFT_BINARY, "-c", "-f", str(staged_nft)])
                    if nft_res.returncode != 0:
                        raise HostBaselineError("nft_syntax_check_failed")
                    wrapper_conf = staging_dir / "nginx-syntax-check.conf"
                    wrapper_conf.write_text(
                        f"pid {staging_dir / 'nginx.pid'};\n"
                        "events { worker_connections 64; }\n"
                        f"http {{ include {staged_nginx}; }}\n",
                        encoding="utf-8",
                    )
                    nginx_res = self.runner.run([NGINX_BINARY, "-t", "-c", str(wrapper_conf)])
                    if nginx_res.returncode != 0:
                        raise HostBaselineError("nginx_syntax_check_failed")

                prior_nft = (
                    self.nft_target.read_bytes()
                    if _lstat_optional(self.nft_target) is not None
                    else None
                )
                _atomic_write_file(
                    self.nft_target, nft_bytes, 0o600, owner,
                    allow_current_owner=self.allow_current_owner,
                )
                try:
                    _atomic_write_file(
                        self.nginx_target, nginx_bytes, 0o644, owner,
                        allow_current_owner=self.allow_current_owner,
                    )
                except (OSError, HostBaselineError):
                    if prior_nft is None:
                        with contextlib.suppress(FileNotFoundError):
                            self.nft_target.unlink()
                    else:
                        _atomic_write_file(
                            self.nft_target, prior_nft, 0o600, owner,
                            allow_current_owner=self.allow_current_owner,
                        )
                    raise

                nft_sha = hashlib.sha256(nft_bytes).hexdigest()
                nginx_sha = hashlib.sha256(nginx_bytes).hexdigest()
                state_doc: dict[str, object] = {
                    "applied_at": datetime.now(UTC).isoformat(),
                    "daemon_syntax_checked": not skip_daemon_syntax_check,
                    "files": {
                        "nftables": {
                            "mode": "0600",
                            "path": str(self.nft_target),
                            "sha256": nft_sha,
                        },
                        "nginx_tls": {
                            "mode": "0644",
                            "path": str(self.nginx_target),
                            "sha256": nginx_sha,
                        },
                    },
                    "manifest_sha256": manifest.sha256,
                    "schema_version": SCHEMA_VERSION,
                    "topology_profile": manifest.topology_profile,
                }
                state_bytes = (
                    json.dumps(state_doc, sort_keys=True, separators=(",", ":")) + "\n"
                ).encode("ascii")
                _atomic_write_file(
                    self.state_path, state_bytes, 0o600, owner,
                    allow_current_owner=self.allow_current_owner,
                )
            finally:
                shutil.rmtree(staging_dir, ignore_errors=True)

        return {
            "action": "apply",
            "daemon_syntax_checked": not skip_daemon_syntax_check,
            "files": {
                "nftables": {"path": str(self.nft_target), "sha256": nft_sha},
                "nginx_tls": {"path": str(self.nginx_target), "sha256": nginx_sha},
            },
            "manifest_sha256": manifest.sha256,
            "state_path": str(self.state_path),
            "status": "applied",
            "topology_profile": manifest.topology_profile,
        }

    def verify(self) -> dict[str, object]:
        """核验宿主基线状态文件、目标配置权限/属主与逐文件 SHA-256。"""

        _validate_no_symlink_ancestors(self.etc_dir, "etc_dir")
        state_meta = _lstat_optional(self.state_path)
        owner = self._expected_owner()
        if (
            state_meta is None
            or not stat.S_ISREG(state_meta.st_mode)
            or stat.S_ISLNK(state_meta.st_mode)
            or stat_mode(state_meta) != 0o600
            or state_meta.st_size <= 0
            or state_meta.st_size > MAX_STATE_BYTES
            or (state_meta.st_uid, state_meta.st_gid) != owner
        ):
            raise HostBaselineError("state_missing_or_invalid")
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HostBaselineError("state_json_invalid") from exc
        if (
            not isinstance(state, dict)
            or state.get("schema_version") != SCHEMA_VERSION
            or state.get("topology_profile") not in ("enterprise-5vmdk", "single-disk-standard")
            or not isinstance(state.get("files"), dict)
        ):
            raise HostBaselineError("state_contract_invalid")

        profile: TopologyProfile = (
            "enterprise-5vmdk"
            if state["topology_profile"] == "enterprise-5vmdk"
            else "single-disk-standard"
        )
        self._check_topology_fence(profile)

        files_map = state["files"]
        for key, target, expected_mode in (
            ("nftables", self.nft_target, 0o600),
            ("nginx_tls", self.nginx_target, 0o644),
        ):
            entry = files_map.get(key)
            if not isinstance(entry, dict) or entry.get("path") != str(target):
                raise HostBaselineError("state_file_entry_invalid", key)
            meta = _lstat_optional(target)
            if (
                meta is None
                or not stat.S_ISREG(meta.st_mode)
                or stat.S_ISLNK(meta.st_mode)
                or stat_mode(meta) != expected_mode
                or (meta.st_uid, meta.st_gid) != owner
            ):
                raise HostBaselineError("target_metadata_drift", key)
            actual_sha = hashlib.sha256(target.read_bytes()).hexdigest()
            if actual_sha != entry.get("sha256"):
                raise HostBaselineError("target_sha256_drift", key)

        if _lstat_optional(self.manifest_path) is not None:
            manifest = self._load_manifest()
            nft_bytes, nginx_bytes = self.render_configs(manifest)
            if (
                manifest.sha256 != state.get("manifest_sha256")
                or manifest.topology_profile != profile
                or hashlib.sha256(nft_bytes).hexdigest() != files_map["nftables"]["sha256"]
                or hashlib.sha256(nginx_bytes).hexdigest() != files_map["nginx_tls"]["sha256"]
            ):
                raise HostBaselineError("manifest_state_drift")

        return {
            "action": "verify",
            "daemon_syntax_checked": bool(state.get("daemon_syntax_checked")),
            "manifest_sha256": state.get("manifest_sha256"),
            "status": "verified",
            "topology_profile": profile,
        }

    def status(self) -> dict[str, object]:
        """只读返回宿主基线当前状态摘要。"""

        if _lstat_optional(self.state_path) is None:
            return {"action": "status", "status": "absent"}
        try:
            verified = self.verify()
        except HostBaselineError as exc:
            return {"action": "status", "reason": exc.code, "status": "drifted"}
        return {**verified, "action": "status", "status": "verified"}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH)
    parser.add_argument("--etc-dir", type=Path, default=DEFAULT_ETC_DIR)
    parser.add_argument("--nft-target", type=Path, default=DEFAULT_NFT_TARGET)
    parser.add_argument("--nginx-target", type=Path, default=DEFAULT_NGINX_TARGET)
    parser.add_argument("--template-dir", type=Path, default=DEFAULT_TEMPLATE_DIR)
    parser.add_argument("--allow-current-owner", action="store_true")

    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--manifest", type=Path, default=argparse.SUPPRESS)
    shared.add_argument("--etc-dir", type=Path, default=argparse.SUPPRESS)
    shared.add_argument("--nft-target", type=Path, default=argparse.SUPPRESS)
    shared.add_argument("--nginx-target", type=Path, default=argparse.SUPPRESS)
    shared.add_argument("--template-dir", type=Path, default=argparse.SUPPRESS)
    shared.add_argument("--allow-current-owner", action="store_true", default=argparse.SUPPRESS)

    subparsers = parser.add_subparsers(dest="action", required=True)
    subparsers.add_parser("plan", parents=[shared])
    apply_parser = subparsers.add_parser("apply", parents=[shared])
    apply_parser.add_argument("--skip-daemon-syntax-check", action="store_true")
    subparsers.add_parser("verify", parents=[shared])
    subparsers.add_parser("status", parents=[shared])
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO = sys.stdout,
    stderr: TextIO = sys.stderr,
    runner: CommandRunner | None = None,
) -> int:
    """CLI 入口：输出确定性 JSON 并按状态返回 0/1。"""

    args = _build_parser().parse_args(argv)
    provisioner = HostBaselineProvisioner(
        manifest_path=args.manifest,
        etc_dir=args.etc_dir,
        nft_target=args.nft_target,
        nginx_target=args.nginx_target,
        template_dir=args.template_dir,
        allow_current_owner=args.allow_current_owner,
        runner=runner if runner is not None else SubprocessRunner(),
    )
    action: BaselineAction = args.action
    try:
        if action == "plan":
            report: Mapping[str, object] = provisioner.plan()
        elif action == "apply":
            report = provisioner.apply(skip_daemon_syntax_check=args.skip_daemon_syntax_check)
        elif action == "verify":
            report = provisioner.verify()
        else:
            report = provisioner.status()
    except HostBaselineError as exc:
        print(
            json.dumps(
                {"action": action, "safe_code": exc.code, "status": "blocked"},
                sort_keys=True,
            ),
            file=stderr,
        )
        return 1

    print(json.dumps(report, sort_keys=True), file=stdout)
    return 0 if report.get("status") in {"ready", "applied", "verified"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
