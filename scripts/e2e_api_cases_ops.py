"""API UAT 重发、模板、回调、密文打码、未匹配回执与异常检测用例（UAT-18..26）。"""

from __future__ import annotations

import json
import re
import sys
import time
import urllib.parse
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from e2e_api_client import _UatClientMixin  # noqa: E402
from e2e_api_contracts import (  # noqa: E402
    UatFailure,
    _e2e,
    parse_stat_snapshot,
    verify_callback_signature,
)


class _UatOpsCasesMixin(_UatClientMixin):
    """承载 UAT-18 至 UAT-26 回调、隐私保护与异常告警用例。"""

    def case_18(self) -> None:
        self._wait_send_pipeline_idle("18/precondition")
        self._force_resume_and_verify_unpaused("18")
        suffix = self._phone_bucket % 10_000
        failed_phone = f"1990000{suffix:04d}"
        data = self._expect(
            "18",
            self.api_send(
                "18",
                app="app-oa",
                category="notice",
                mobiles=[failed_phone],
                content="失败重发验收",
                biz_suffix="failed",
            ),
            200,
        )
        batch_no = data.get("batch_no")
        if not isinstance(batch_no, str):
            raise UatFailure("UAT-18 batch missing")
        self.wait_send("18", batch_no)
        time.sleep(2.2)
        self._trigger_job("18", "poll_report")

        def failed() -> dict[str, Any] | None:
            batch = self._batch("18", batch_no, app="app-oa")
            return batch if batch.get("failed") == 1 else None

        _e2e().wait_until("18", failed, timeout_s=15, interval_s=0.5)
        app_id_raw = self._probe().psql_value("SELECT id FROM app WHERE name='app-oa'")
        if not app_id_raw.isdecimal():
            raise UatFailure("UAT-18 app id unavailable")
        quota_key = self._quota_key(int(app_id_raw), self._today())
        quota_before_resend = self._probe().redis_int(quota_key)
        resent = self._expect(
            "18",
            self._request(
                self.api,
                "POST",
                f"/api/v1/messages/batches/{urllib.parse.quote(batch_no)}/resend-failed",
                headers=self._api_key("app-oa"),
            ),
            200,
        )
        resent_batch_no = resent.get("batch_no")
        if (
            resent.get("resend_of") != batch_no
            or not isinstance(resent_batch_no, str)
            or resent_batch_no == batch_no
            or resent.get("accepted") != 1
            or resent.get("status") != "queued"
        ):
            raise UatFailure("UAT-18 resend linkage mismatch")
        if self._probe().redis_int(quota_key) - quota_before_resend != 1:
            raise UatFailure("UAT-18 resend quota mismatch")
        self.wait_send("18", resent_batch_no)
        if len(self._send_calls(resent_batch_no)) != 1:
            raise UatFailure("UAT-18 resend was not submitted once")

    def case_19(self) -> None:
        wait_until = _e2e().wait_until
        content = "尊敬的{1}，验证码{2}"
        created = self._expect(
            "19",
            self._request(
                self.api,
                "POST",
                "/api/v1/web/templates",
                payload={
                    "name": f"UAT模板{self.run_id}",
                    "content": content,
                    "var_specs": [{"pos": 1, "max_len": 10}, {"pos": 2, "max_len": 6}],
                },
                # 模板为全局资源；使用 admin01 仅用于满足模板写权限。
                headers=self._bearer("admin01"),
            ),
            200,
        )
        template_id = created.get("id")
        if not isinstance(template_id, int):
            raise UatFailure("UAT-19 template id missing")

        def template_bound() -> bool | None:
            contents = self.mock_state().get("template_contents")
            if not isinstance(contents, list):
                raise UatFailure("UAT-19 mock template state missing")
            return True if "尊敬的{s10}，验证码{s6}" in contents else None

        wait_until("19", template_bound, timeout_s=15, interval_s=0.25)

        def template_syncable() -> bool | None:
            current = self._expect(
                "19",
                self._request(
                    self.api,
                    "GET",
                    f"/api/v1/web/templates/{template_id}",
                    headers=self._bearer("admin01"),
                ),
                200,
            )
            vendor_template_id = current.get("vendor_template_id")
            return (
                True
                if current.get("vendor_state") in {"pending", "approved", "rejected"}
                and isinstance(vendor_template_id, str)
                and bool(vendor_template_id)
                else None
            )

        # Mock 收到 BindTemplate 早于 worker 提交本地厂商编号；同步前必须等本地可同步。
        wait_until("19", template_syncable, timeout_s=15, interval_s=0.25)
        self._expect(
            "19",
            self._request(
                self.api,
                "POST",
                f"/api/v1/web/templates/{template_id}/sync",
                headers=self._bearer("admin01"),
            ),
            202,
        )

        def template_approved() -> bool | None:
            current = self._expect(
                "19",
                self._request(
                    self.api,
                    "GET",
                    f"/api/v1/web/templates/{template_id}",
                    headers=self._bearer("admin01"),
                ),
                200,
            )
            return True if current.get("vendor_state") == "approved" else None

        wait_until("19", template_approved, timeout_s=15, interval_s=0.25)
        valid = self._request(
            self.api,
            "POST",
            "/api/v1/messages/send",
            payload={
                "category": "verify",
                "mobiles": [self.phone(19, 0)],
                "template_id": template_id,
                "template_params": ["用户", "123456"],
                "biz_id": f"u19-{self.run_id}-ok",
            },
            headers=self._api_key("app-iam"),
        )
        self._expect("19", valid, 200)
        invalid = self._request(
            self.api,
            "POST",
            "/api/v1/messages/send",
            payload={
                "category": "verify",
                "mobiles": [self.phone(19, 1)],
                "template_id": template_id,
                "template_params": ["超过十个字符的模板参数值", "123456"],
                "biz_id": f"u19-{self.run_id}-bad",
            },
            headers=self._api_key("app-iam"),
        )
        self._expect("19", invalid, 422, code="TEMPLATE_PARAM_MISMATCH")

    def case_20(self) -> None:
        wait_until = _e2e().wait_until
        initial_mock = self.mock_state()
        initial_failures = initial_mock.get("callback_failures")
        initial_status = initial_mock.get("callback_status")
        initial_callback_count = initial_mock.get("callback_count")
        if not all(
            isinstance(value, int)
            for value in (initial_failures, initial_status, initial_callback_count)
        ):
            raise UatFailure("UAT-20 mock snapshot missing")
        assert isinstance(initial_failures, int)
        assert isinstance(initial_status, int)
        assert isinstance(initial_callback_count, int)
        self.rollback.defer(
            lambda: self._mock_config(
                "20",
                {
                    "callback_failures": initial_failures,
                    "callback_status": initial_status,
                    "retain_callback_count": initial_callback_count,
                },
            )
        )
        callback_url = "http://mock-vendor:9028/_mock/callback"
        created = self._expect(
            "20",
            self._admin_writes().create_app(
                {
                    "name": f"uat-callback-{self.run_id}",
                    "dept": "平台技术部",
                    "allowed_categories": ["notice"],
                    "daily_quota": 0,
                    "rate_limit_per_min": 100,
                    "blacklist_check": False,
                    "callback_url": callback_url,
                    "callback_report_enabled": False,
                }
            ),
            200,
        )
        app_id = created.get("id")
        api_key = created.get("api_key")
        callback_secret = created.get("callback_secret")
        if (
            not isinstance(app_id, int)
            or not isinstance(api_key, str)
            or not isinstance(callback_secret, str)
        ):
            raise UatFailure("UAT-20 callback app credentials missing")
        self.rollback.defer(lambda: self._disable_app("20", app_id))
        self._mock_config(
            "20",
            {"callback_failures": 5, "callback_status": 500},
        )
        response = self._request(
            self.api,
            "POST",
            "/api/v1/messages/send",
            payload={
                "category": "notice",
                "mobiles": [self.phone(20, 0)],
                "content": "回调验收通知",
                "biz_id": f"u20-{self.run_id}",
            },
            headers={"X-Api-Key": api_key},
        )
        data = self._expect("20", response, 200)
        batch_no = data.get("batch_no")
        if not isinstance(batch_no, str):
            raise UatFailure("UAT-20 batch missing")
        self.wait_send("20", batch_no)
        time.sleep(2.2)
        self._trigger_job("20", "poll_report")

        def callback_tasks() -> list[dict[str, Any]]:
            page = self._expect(
                "20",
                self._request(
                    self.api,
                    "GET",
                    f"/api/v1/web/admin/callbacks?app_id={app_id}&page=1",
                    headers=self._bearer("admin01"),
                ),
                200,
            )
            items = page.get("items")
            if not isinstance(items, list):
                return []
            return [
                item
                for item in items
                if isinstance(item, dict) and item.get("batch_no") == batch_no
            ]

        def callback_task(expected_task_id: int | None = None) -> dict[str, Any] | None:
            for item in callback_tasks():
                if expected_task_id is None or item.get("id") == expected_task_id:
                    return item
            return None

        task = wait_until(
            "20-callback-task", callback_task, timeout_s=15, interval_s=0.5
        )
        task_id = task.get("id")
        if not isinstance(task_id, int):
            raise UatFailure("UAT-20 callback task id missing")

        def callback_state() -> dict[str, Any] | None:
            return callback_task(task_id)

        def retry_ready(
            expected_retry_count: int,
        ) -> Callable[[], dict[str, Any] | None]:
            def predicate() -> dict[str, Any] | None:
                current = callback_state()
                if (
                    current is not None
                    and current.get("retry_count") == expected_retry_count
                ):
                    return current
                return None

            return predicate

        self._trigger_job("20", "dispatch_callbacks")
        for retry_count in range(1, 6):
            wait_until(
                f"20-retry-{retry_count}",
                retry_ready(retry_count),
                timeout_s=15,
                interval_s=0.25,
            )
            if retry_count < 5:
                self._probe().psql_execute(
                    "UPDATE callback_task SET next_retry_at=now() "
                    "WHERE id=CAST(:'task_id' AS bigint) AND status='retrying'",
                    task_id=str(task_id),
                )
                self._trigger_job("20", "dispatch_callbacks")

        self._mock_config("20", {"callback_failures": 1, "callback_status": 500})
        self._probe().psql_execute(
            "UPDATE callback_task SET next_retry_at=now() "
            "WHERE id=CAST(:'task_id' AS bigint) AND status='retrying'",
            task_id=str(task_id),
        )
        self._trigger_job("20", "dispatch_callbacks")
        wait_until(
            "20-dead",
            lambda: (
                current
                if (current := callback_state()) is not None
                and current.get("status") == "dead"
                else None
            ),
            timeout_s=15,
            interval_s=0.25,
        )
        wait_until(
            "20-alert",
            lambda: self._alerts("20", "callback_dead") or None,
            timeout_s=15,
            interval_s=0.25,
        )
        self._expect(
            "20",
            self._request(
                self.api,
                "POST",
                f"/api/v1/web/admin/callbacks/{task_id}/retry",
                headers=self._bearer("admin01"),
            ),
            200,
        )
        self._trigger_job("20", "dispatch_callbacks")
        try:
            wait_until(
                "20-done",
                lambda: (
                    current
                    if (current := callback_state()) is not None
                    and current.get("status") == "done"
                    else None
                ),
                timeout_s=15,
                interval_s=0.25,
            )
        except UatFailure as error:
            state_keys = (
                "id",
                "event",
                "status",
                "retry_count",
                "last_http_code",
                "last_error",
                "stalled",
            )
            states = [
                {key: item.get(key) for key in state_keys} for item in callback_tasks()
            ]
            mock = self.mock_state()
            mock_summary = {
                key: mock.get(key)
                for key in ("callback_failures", "callback_status", "callback_count")
            }
            raise UatFailure(
                f"{error} states={json.dumps(states, ensure_ascii=False, sort_keys=True)} "
                f"mock={json.dumps(mock_summary, sort_keys=True)}"
            ) from None
        callbacks_response = self._request(self.mock, "GET", "/_mock/callbacks")
        if callbacks_response.status != 200 or not isinstance(
            callbacks_response.data, list
        ):
            raise UatFailure("UAT-20 callback evidence missing")
        callbacks = callbacks_response.data
        received = (
            callbacks[-1] if callbacks and isinstance(callbacks[-1], dict) else None
        )
        if received is None:
            raise UatFailure("UAT-20 callback evidence missing")
        raw_body = received.get("raw_body")
        timestamp = received.get("timestamp")
        signature = received.get("signature")
        if not all(isinstance(value, str) for value in (raw_body, timestamp, signature)):
            raise UatFailure("UAT-20 callback signature fields missing")
        assert (
            isinstance(raw_body, str)
            and isinstance(timestamp, str)
            and isinstance(signature, str)
        )
        now_s = int(time.time())
        if not verify_callback_signature(
            callback_secret,
            raw_body=raw_body,
            timestamp=timestamp,
            signature=signature,
            now_s=now_s,
        ):
            raise UatFailure("UAT-20 callback signature invalid")
        if verify_callback_signature(
            callback_secret,
            raw_body=raw_body,
            timestamp=timestamp,
            signature=signature,
            now_s=int(timestamp) + 301,
        ):
            raise UatFailure("UAT-20 stale callback signature accepted")

    def case_24(self) -> None:
        content = "验证码246810"
        data = self._expect(
            "24",
            self.api_send(
                "24",
                app="app-iam",
                category="verify",
                mobiles=[self.phone(24, 0)],
                content=content,
                biz_suffix="otp-mask",
            ),
            200,
        )
        batch_no = data.get("batch_no")
        if not isinstance(batch_no, str):
            raise UatFailure("UAT-24 batch missing")
        vendor_call = self.wait_send("24", batch_no)
        if vendor_call.get("content") != content:
            raise UatFailure("UAT-24 vendor OTP content mismatch")
        protected_count = self._probe().psql_count(
            "SELECT count(*) FROM sms_batch "
            "WHERE batch_no=CAST(:'batch_no' AS char(32)) "
            "AND content='[encrypted]' "
            "AND display_content_enc IS NOT NULL "
            "AND octet_length(display_content_enc)>32",
            batch_no=batch_no,
        )
        detail = self._batch("24", batch_no, app="app-iam")
        stored_content = detail.get("content")
        if (
            protected_count != 1
            or not isinstance(stored_content, str)
            or "******" not in stored_content
            or re.search(r"[0-9]{4,8}", stored_content) is not None
        ):
            raise UatFailure("UAT-24 persisted OTP was not masked")

    def case_25(self) -> None:
        """只验本次注入后新增的无主报告，允许独占栈保留既有验收记录。"""
        wait_until = _e2e().wait_until
        phone = self.phone(25, 0)
        expected_mask = f"{phone[:3]}****{phone[-4:]}"
        previous = self._probe().psql_value("SELECT COALESCE(max(id),0) FROM unmatched_report")
        if not previous.isdecimal():
            raise UatFailure("UAT-25 unmatched report baseline unavailable")
        last_id = int(previous)
        page_size = 20
        custom_id = f"legacy{self.run_id}"
        self._mock_config(
            "25",
            {
                "enqueue_report": {
                    "taskId": f"legacy-task-{self.run_id}",
                    "customId": custom_id,
                    "phone": phone,
                    "reportStatus": 1,
                }
            },
        )
        self._trigger_job("25", "poll_report")

        def new_report_id() -> int | None:
            response = self._request(
                self.api,
                "POST",
                "/api/v1/web/admin/unmatched-reports",
                payload={"phone": phone, "page": 1, "page_size": page_size},
                headers=self._bearer("admin01"),
            )
            page = self._expect("25", response, 200)
            items, total = page.get("items"), page.get("total")
            if (
                not isinstance(items, list)
                or type(total) is not int
                or len(items) != min(total, page_size)
            ):
                raise UatFailure("UAT-25 unmatched report page invalid")
            if phone in json.dumps(page, ensure_ascii=False):
                raise UatFailure("UAT-25 unmatched query exposed invalid phone data")
            # 同一合成号码可能在历史轮次用过。先排除旧行，仍要求本轮只出现一条。
            found = None
            for item in items:
                if not isinstance(item, dict) or item.get("phone_mask") != expected_mask:
                    raise UatFailure("UAT-25 unmatched query exposed invalid phone data")
                report_id = item.get("id")
                if type(report_id) is not int or not 0 < report_id < 2**63:
                    raise UatFailure("UAT-25 unmatched report id invalid")
                if report_id > last_id:
                    if found is not None:
                        raise UatFailure("UAT-25 unmatched report duplicated")
                    found = report_id
            return found

        report_id = wait_until("25", new_report_id, timeout_s=20, interval_s=0.5)
        if (
            self._probe().psql_count(
                "SELECT count(*) FROM unmatched_report "
                "WHERE id=CAST(:'report_id' AS bigint) "
                "AND report_status=1 AND report_desc='INJECTED' "
                "AND phone_mask ~ '^1[0-9]{2}\\*{4}[0-9]{4}$' "
                "AND vendor_task_id ~ '^[0-9a-f]{64}$' "
                "AND custom_id ~ '^[0-9a-f]{64}$' "
                "AND phone_enc IS NOT NULL AND phone_hmac IS NOT NULL "
                "AND key_version IS NOT NULL",
                report_id=str(report_id),
            )
            != 1
        ):
            raise UatFailure("UAT-25 unmatched protection columns missing")
        export = self._expect(
            "25",
            self._request(
                self.api,
                "POST",
                "/api/v1/web/admin/unmatched-reports/export",
                payload={"phone": phone, "decrypted": False},
                headers=self._bearer("admin01"),
            ),
            202,
        )
        task_public_id = export.get("id")
        if (
            not isinstance(task_public_id, str)
            or re.fullmatch(
                r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-"
                r"[89ab][0-9a-f]{3}-[0-9a-f]{12}",
                task_public_id,
            )
            is None
            or export.get("decrypted") is not False
        ):
            raise UatFailure("UAT-25 ciphertext export task missing")
        if (
            self._probe().psql_count(
                "SELECT count(*) FROM export_task "
                "WHERE public_id=CAST(:'task_public_id' AS uuid) "
                "AND creator_account_id IS NOT NULL AND scope_resolved "
                "AND decrypted=false "
                "AND NOT (filters ? 'phone') "
                "AND jsonb_typeof(filters->'phone_hmacs')='array' "
                "AND NOT EXISTS ("
                "SELECT 1 FROM jsonb_array_elements_text(filters->'phone_hmacs') "
                "AS item(phone_hmac) WHERE phone_hmac !~ '^[0-9a-f]{64}$'"
                ")",
                task_public_id=task_public_id,
            )
            != 1
        ):
            raise UatFailure("UAT-25 export filters retained plaintext phone")

    def case_26(self) -> None:
        wait_until = _e2e().wait_until
        self._wait_admission_ready_for_volume("26")
        self.set_config("anomaly_enabled", "true")
        self.set_config("anomaly_multiplier", "3")
        self.set_config("anomaly_min_total", "500")
        app_id_raw = self._probe().psql_value("SELECT id FROM app WHERE name='app-iam'")
        if not app_id_raw.isdecimal():
            raise UatFailure("UAT-26 app id unavailable")
        baseline_snapshot = parse_stat_snapshot(
            self._probe().psql_value(
                "SELECT COALESCE(string_agg(to_char(stat_date,'YYYY-MM-DD')||'|'||"
                "CAST(total AS text)||'|'||CAST(total_segments AS text)||'|'||"
                "CAST(delivered AS text)||'|'||CAST(failed AS text)||'|'||"
                "CAST(unknown_cnt AS text),';' ORDER BY stat_date),'') "
                "FROM stat_daily WHERE dim_type='app' "
                "AND dim_value=CAST(:'app_id' AS varchar(128)) AND category='verify' "
                "AND test_scope='all' "
                "AND stat_date BETWEEN current_date-7 AND current_date-1",
                app_id=app_id_raw,
            )
        )
        baseline_delete = (
            "DELETE FROM stat_daily WHERE dim_type='app' "
            "AND dim_value=CAST(:'app_id' AS varchar(128)) AND category='verify' "
            "AND test_scope='all' "
            "AND stat_date BETWEEN current_date-7 AND current_date-1"
        )

        def restore_baseline() -> None:
            self._probe().psql_execute(baseline_delete, app_id=app_id_raw)
            for stat_date, total, segments, delivered, failed, unknown in baseline_snapshot:
                self._probe().psql_execute(
                    "INSERT INTO stat_daily(stat_date,dim_type,dim_value,category,test_scope,"
                    "total,total_segments,delivered,failed,unknown_cnt) VALUES("
                    "CAST(:'stat_date' AS date),'app',"
                    "CAST(:'app_id' AS varchar(128)),'verify','all',"
                    "CAST(:'total' AS integer),CAST(:'segments' AS integer),"
                    "CAST(:'delivered' AS integer),CAST(:'failed' AS integer),"
                    "CAST(:'unknown' AS integer))",
                    stat_date=stat_date,
                    app_id=app_id_raw,
                    total=str(total),
                    segments=str(segments),
                    delivered=str(delivered),
                    failed=str(failed),
                    unknown=str(unknown),
                )

        self.rollback.defer(restore_baseline)
        self._probe().psql_execute(
            "INSERT INTO stat_daily(stat_date,dim_type,dim_value,category,test_scope,total,"
            "total_segments,delivered,failed,unknown_cnt) "
            "SELECT current_date-days_ago,'app',CAST(:'app_id' AS varchar(128)),"
            "'verify','all',1,1,1,0,0 FROM generate_series(1,7) AS series(days_ago) "
            "ON CONFLICT(stat_date,dim_type,dim_value,category,test_scope) DO UPDATE "
            "SET total=1,total_segments=1,delivered=1,failed=0,unknown_cnt=0",
            app_id=app_id_raw,
        )
        volume_key = f"quota:volume:app:{app_id_raw}:verify:{self._today()}"
        before_volume = self._probe().redis_int(volume_key)
        scheduled_at = (datetime.now(UTC) + timedelta(days=1)).isoformat()
        response = self._request(
            self.api,
            "POST",
            "/api/v1/messages/send",
            payload={
                "category": "verify",
                "mobiles": [self.phone(26, index) for index in range(500)],
                "content": "验证码135790",
                "scheduled_at": scheduled_at,
                "biz_id": f"u26-{self.run_id}",
            },
            headers=self._api_key("app-iam"),
        )
        data = self._expect("26", response, 200)
        batch_no = data.get("batch_no")
        if (
            data.get("accepted") != 500
            or data.get("status") != "scheduled"
            or not isinstance(batch_no, str)
        ):
            raise UatFailure("UAT-26 anomaly volume batch mismatch")
        self.rollback.defer(
            lambda: self._cleanup_http(
                "26",
                "POST",
                f"/api/v1/messages/batches/{batch_no}/cancel",
                headers=self._api_key("app-iam"),
            )
        )
        if self._probe().redis_int(volume_key) - before_volume != 500:
            raise UatFailure("UAT-26 anomaly volume counter mismatch")
        before_alerts = self._alerts("26", "anomaly")
        before_ids = {
            item["id"] for item in before_alerts if isinstance(item.get("id"), int)
        }
        run_count = self._probe().psql_count(
            "SELECT count(*) FROM job_run WHERE job_name='anomaly_scan' AND status='success'"
        )
        self._trigger_job("26", "anomaly_scan")
        wait_until(
            "26",
            lambda: (
                True
                if self._probe().psql_count(
                    "SELECT count(*) FROM job_run "
                    "WHERE job_name='anomaly_scan' AND status='success'"
                )
                > run_count
                else None
            ),
            timeout_s=20,
            interval_s=0.5,
        )

        def anomaly_alert() -> dict[str, Any] | None:
            for alert in self._alerts("26", "anomaly"):
                detail = alert.get("detail")
                if (
                    alert.get("id") not in before_ids
                    and alert.get("level") == "crit"
                    and alert.get("channels") == "log-sink"
                    and isinstance(detail, dict)
                    and detail.get("app_id") == int(app_id_raw)
                    and detail.get("category") == "verify"
                ):
                    return alert
            return None

        alert = wait_until("26", anomaly_alert, timeout_s=20, interval_s=0.5)
        recommendation = alert.get("detail", {}).get("recommendation")
        if (
            "验证码发送量异常" not in str(alert.get("title"))
            or "核查" not in str(recommendation)
            or "停用" not in str(recommendation)
        ):
            raise UatFailure("UAT-26 critical recommendation missing")
        first_alert_count = len(self._alerts("26", "anomaly"))
        run_count += 1
        self._trigger_job("26", "anomaly_scan")
        wait_until(
            "26",
            lambda: (
                True
                if self._probe().psql_count(
                    "SELECT count(*) FROM job_run "
                    "WHERE job_name='anomaly_scan' AND status='success'"
                )
                > run_count
                else None
            ),
            timeout_s=20,
            interval_s=0.5,
        )
        if len(self._alerts("26", "anomaly")) != first_alert_count:
            raise UatFailure("UAT-26 anomaly alert was not deduplicated")
