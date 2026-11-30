#!/usr/bin/env python3
"""在隔离 mock Compose 栈执行完整 API UAT 或穷尽互斥的 CI 分片。"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time as time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

if __name__ in sys.modules:
    sys.modules.setdefault("e2e_api", sys.modules[__name__])

from admin_write_client import (  # noqa: E402
    AUTH_MAX_ATTEMPTS,
    AUTH_MAX_RETRY_AFTER_S,
    AUTH_MAX_TOTAL_WAIT_S,
    AdminWriteClient,
)
from e2e_api_cases_ops import _UatOpsCasesMixin  # noqa: E402
from e2e_api_cases_send import _UatSendCasesMixin  # noqa: E402
from e2e_api_contracts import (  # noqa: E402
    CASE_IDS,
    REQUIRED_APPS,
    SAFE_DATABASE_VALUE,
    SAFE_VARIABLE,
    SHANGHAI,
    TAB_ID,
    CommandFailure,
    CommandRunner,
    ComposeProbe,
    HttpClient,
    HttpResponse,
    HttpTransport,
    RollbackStack,
    Runner,
    UatFailure,
    closed_market_window,
    load_keys,
    parse_stat_snapshot,
    verify_callback_signature,
    wait_for_freq_minute_slack,
    wait_until,
)
from runtime_credentials import read_secret_file  # noqa: E402

__all__ = [
    "AUTH_MAX_ATTEMPTS",
    "AUTH_MAX_RETRY_AFTER_S",
    "AUTH_MAX_TOTAL_WAIT_S",
    "CASE_IDS",
    "REQUIRED_APPS",
    "SAFE_DATABASE_VALUE",
    "SAFE_VARIABLE",
    "SHANGHAI",
    "TAB_ID",
    "AdminWriteClient",
    "CommandFailure",
    "CommandRunner",
    "ComposeProbe",
    "HttpClient",
    "HttpResponse",
    "HttpTransport",
    "RollbackStack",
    "Runner",
    "UatFailure",
    "UatSuite",
    "ci_case_partition",
    "closed_market_window",
    "load_keys",
    "main",
    "parse_stat_snapshot",
    "read_secret_file",
    "uuid4",
    "verify_callback_signature",
    "wait_for_freq_minute_slack",
    "wait_until",
]


def ci_case_partition(index: int) -> tuple[str, ...]:
    """按实测等待成本拆分，保留每个用例原有真实计时与全部断言。"""
    if index not in (0, 1, 2, 3):
        raise ValueError("invalid API UAT partition")
    if index == 0:
        return CASE_IDS
    slow = ("11", "12", "27")
    groups = (("11", "12"), ("27",), tuple(case for case in CASE_IDS if case not in slow))
    flattened = tuple(case for group in groups for case in group)
    if len(flattened) != len(set(flattened)) or set(flattened) != set(CASE_IDS):
        raise ValueError("API UAT partitions must be disjoint and exhaustive")
    return groups[index - 1]


class UatSuite(_UatSendCasesMixin, _UatOpsCasesMixin):
    def __init__(
        self,
        api: HttpTransport | None,
        mock: HttpTransport | None,
        keys: Mapping[str, str],
        *,
        mock_password: str = "",
        probe: ComposeProbe | None = None,
        run_id: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.api = api
        self.mock = mock
        self.keys = dict(keys)
        self.mock_password = mock_password
        self.probe = probe
        self.run_id = run_id or uuid4().hex[:10]
        self.clock = clock
        digest = hashlib.sha256(self.run_id.encode("utf-8")).digest()
        self._phone_bucket = int.from_bytes(digest[:2], "big") % 90_000
        self.rollback = RollbackStack()
        self._tokens: dict[str, str] = {}
        self._account_ids: dict[str, int] = {}
        self.admission_snapshot_ttl_s = 5.1

    @classmethod
    def stub(cls, *, run_id: str) -> UatSuite:
        return cls(None, None, {}, run_id=run_id)

    def case_27(self) -> None:
        job_name = "dispatch_callbacks"
        initial_runs = self._probe().psql_count(
            "SELECT count(*) FROM job_run WHERE job_name='dispatch_callbacks' AND status='success'"
        )
        self._trigger_job("27", job_name)
        wait_until(
            "27",
            lambda: (
                True
                if self._probe().psql_count(
                    "SELECT count(*) FROM job_run "
                    "WHERE job_name='dispatch_callbacks' AND status='success'"
                )
                > initial_runs
                else None
            ),
            timeout_s=20,
            interval_s=0.5,
        )
        previous_alert_ids = {
            item["id"]
            for item in self._alerts("27", "job_stalled")
            if isinstance(item.get("id"), int)
        }
        self._probe().stop_beat(self.rollback)

        def stalled_alert() -> dict[str, Any] | None:
            for alert in self._alerts("27", "job_stalled"):
                detail = alert.get("detail")
                if (
                    alert.get("id") not in previous_alert_ids
                    and isinstance(detail, dict)
                    and detail.get("job_name") == job_name
                ):
                    return alert
            return None

        wait_until("27", stalled_alert, timeout_s=130, interval_s=1)
        jobs_response = self._request(
            self.api,
            "GET",
            "/api/v1/web/admin/jobs",
            headers=self._bearer("admin01"),
        )
        if jobs_response.status != 200 or not isinstance(jobs_response.data, list):
            raise UatFailure("UAT-27 jobs response missing")
        if not any(
            isinstance(item, dict)
            and item.get("job_name") == job_name
            and item.get("stalled") is True
            for item in jobs_response.data
        ):
            raise UatFailure("UAT-27 stalled job was not visible")
        self._probe().start_beat()
        restored_runs = self._probe().psql_count(
            "SELECT count(*) FROM job_run WHERE job_name='dispatch_callbacks' AND status='success'"
        )
        self._trigger_job("27", job_name)

        def healthy_job() -> dict[str, Any] | None:
            if (
                self._probe().psql_count(
                    "SELECT count(*) FROM job_run "
                    "WHERE job_name='dispatch_callbacks' AND status='success'"
                )
                <= restored_runs
            ):
                return None
            response = self._request(
                self.api,
                "GET",
                "/api/v1/web/admin/jobs",
                headers=self._bearer("admin01"),
            )
            if response.status != 200 or not isinstance(response.data, list):
                return None
            for item in response.data:
                if (
                    isinstance(item, dict)
                    and item.get("job_name") == job_name
                    and item.get("last_status") == "success"
                    and item.get("stalled") is False
                ):
                    return item
            return None

        wait_until("27", healthy_job, timeout_s=20, interval_s=0.5)
        audit = self._expect(
            "27",
            self._request(
                self.api,
                "GET",
                "/api/v1/web/admin/audit-logs?"
                + urllib.parse.urlencode(
                    {
                        "actor": "admin01",
                        "action": "job_trigger",
                        "object_type": "job",
                        "page": 1,
                        "page_size": 100,
                    }
                ),
                headers=self._bearer("admin01"),
            ),
            200,
        )
        audit_items = audit.get("items")
        if not isinstance(audit_items, list) or not any(
            isinstance(item, dict) and item.get("object_id") == job_name
            for item in audit_items
        ):
            raise UatFailure("UAT-27 manual trigger audit missing")

    def case_29(self) -> None:
        created = self._expect(
            "29",
            self._admin_writes().create_app(
                {
                    "name": f"uat-ipallow-{self.run_id}",
                    "dept": "平台技术部",
                    "allowed_categories": ["notice"],
                    "daily_quota": 0,
                    "rate_limit_per_min": 100,
                    "blacklist_check": False,
                    "allowed_ips": ["198.51.100.0/24"],
                }
            ),
            200,
        )
        app_id = created.get("id")
        api_key = created.get("api_key")
        if not isinstance(app_id, int) or not isinstance(api_key, str):
            raise UatFailure("UAT-29 app credentials missing")
        self.rollback.defer(lambda: self._disable_app("29", app_id))
        denied = self._request(
            self.api,
            "POST",
            "/api/v1/messages/send",
            payload={
                "category": "notice",
                "mobiles": [self.phone(29, 0)],
                "content": "IP白名单拒绝验收",
                "biz_id": f"u29-{self.run_id}-denied",
            },
            headers={"X-Api-Key": api_key},
        )
        self._expect("29", denied, 403, code="IP_NOT_ALLOWED")

        updated = self._expect(
            "29",
            self._admin_writes().update_app(
                app_id,
                {
                    "dept": "平台技术部",
                    "allowed_categories": ["notice"],
                    "daily_quota": 0,
                    "rate_limit_per_min": 100,
                    "blacklist_check": False,
                    "freq_override": None,
                    "allowed_ips": ["0.0.0.0/0", "::/0"],
                    "callback_url": None,
                    "callback_report_enabled": False,
                    "status": 1,
                },
            ),
            200,
        )
        if updated.get("allowed_ips") != ["0.0.0.0/0", "::/0"]:
            raise UatFailure("UAT-29 allowlist update mismatch")

        allowed = self._request(
            self.api,
            "POST",
            "/api/v1/messages/send",
            payload={
                "category": "notice",
                "mobiles": [self.phone(29, 1)],
                "content": "IP白名单放行验收",
                "biz_id": f"u29-{self.run_id}-allowed",
            },
            headers={"X-Api-Key": api_key},
        )
        data = self._expect("29", allowed, 200)
        batch_no = data.get("batch_no")
        if not isinstance(batch_no, str):
            raise UatFailure("UAT-29 batch missing")
        self.wait_send("29", batch_no)

    def run(self, case_ids: Sequence[str]) -> list[str]:
        completed: list[str] = []
        for case_id in case_ids:
            if case_id not in CASE_IDS:
                raise ValueError("unknown UAT case")
            function = getattr(self, f"case_{case_id}", None)
            if not callable(function):
                raise UatFailure(f"UAT-{case_id} is not implemented")
            function()
            completed.append(case_id)
            print(
                json.dumps({"case": case_id, "status": "success"}, ensure_ascii=False),
                flush=True,
            )
        return completed


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="http://localhost:8000")
    parser.add_argument("--mock-base", default="http://localhost:9028")
    parser.add_argument("--keys", type=Path, required=True)
    parser.add_argument(
        "--mock-password-file",
        type=Path,
        default=Path(__file__).resolve().parents[1]
        / "deploy/secrets/ldap_bind_password",
    )
    parser.add_argument(
        "--compose-file",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "deploy/docker-compose.yml",
    )
    parser.add_argument("--cases", default=",".join(CASE_IDS))
    parser.add_argument("--ci-shard", type=int, choices=(0, 1, 2, 3), default=0)
    args = parser.parse_args(argv)
    selected = tuple(item.strip() for item in args.cases.split(",") if item.strip())
    if args.ci_shard:
        if selected != CASE_IDS:
            parser.error("--ci-shard cannot narrow the complete case registry")
        selected = ci_case_partition(args.ci_shard)
    repository_root = Path(__file__).resolve().parents[1]
    suite = UatSuite(
        HttpClient(args.base),
        HttpClient(args.mock_base),
        load_keys(args.keys),
        mock_password=read_secret_file(
            args.mock_password_file,
            label="mock password",
        ),
        probe=ComposeProbe(
            CommandRunner(),
            compose_file=args.compose_file,
            repository_root=repository_root,
        ),
    )
    failure: Exception | None = None
    completed: list[str] = []
    try:
        completed = suite.run(selected)
    except Exception as error:
        failure = error
    cleanup_errors = suite.rollback.restore()
    if failure is not None:
        if isinstance(failure, (UatFailure, ValueError)):
            raise failure
        raise UatFailure(f"UAT failed: {type(failure).__name__}") from None
    if cleanup_errors:
        raise UatFailure(f"UAT cleanup failed: {','.join(cleanup_errors)}")
    print(json.dumps({"status": "success", "cases": completed}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (UatFailure, ValueError) as error:
        print(json.dumps({"status": "failed", "error": str(error)}, ensure_ascii=False))
        raise SystemExit(1) from None
