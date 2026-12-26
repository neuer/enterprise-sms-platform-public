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
    verify_callback_signature,
)


def _verify_batch_callbacks(
    attempts: list[object], *, secret: str, batch_no: str, event_id: str
) -> None:
    """逐次核对首次投递、五次自动重试和一次人工重推，错误中不回显原文。"""

    if len(attempts) != 7:
        raise UatFailure("UAT-20 callback attempt count mismatch")
    now_s = int(time.time())
    snapshot = None
    for index, item in enumerate(attempts, 1):
        label = f"UAT-20 callback attempt {index}"
        if not isinstance(item, dict):
            raise UatFailure(f"{label} missing")
        raw_body = item.get("raw_body")
        timestamp = item.get("timestamp")
        signature = item.get("signature")
        if (
            not isinstance(raw_body, str)
            or not isinstance(timestamp, str)
            or not isinstance(signature, str)
            or not signature.isascii()
        ):
            raise UatFailure(f"{label} signature fields missing")
        if not verify_callback_signature(
            secret, raw_body=raw_body, timestamp=timestamp, signature=signature, now_s=now_s
        ):
            raise UatFailure(f"{label} signature invalid")
        for offset in (-301, 301):
            if verify_callback_signature(
                secret,
                raw_body=raw_body,
                timestamp=timestamp,
                signature=signature,
                now_s=int(timestamp) + offset,
            ):
                raise UatFailure(f"{label} stale callback signature accepted")
        try:
            body = json.loads(raw_body)
        except ValueError:
            raise UatFailure(f"{label} invalid JSON") from None
        if (
            not isinstance(body, dict)
            or body.get("event") != "batch.finished"
            or body.get("event_id") != event_id
            or body.get("batch_no") != batch_no
        ):
            raise UatFailure(f"{label} event mismatch")
        if snapshot is None:
            snapshot = body
        elif snapshot != body:
            raise UatFailure(f"{label} snapshot changed")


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
        """只用本轮绑定增量及实际 Send 验证模板，拒绝的请求不得产生批次。"""
        wait_until = _e2e().wait_until
        content = "尊敬的{1}，验证码{2}"
        baseline = self.mock_state().get("template_contents")
        if not isinstance(baseline, list):
            raise UatFailure("UAT-19 mock template baseline missing")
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
        if type(template_id) is not int or template_id <= 0:
            raise UatFailure("UAT-19 template id missing")

        def template_bound() -> bool | None:
            contents = self.mock_state().get("template_contents")
            if contents == baseline:
                return None
            if contents != [*baseline, "尊敬的{s10}，验证码{s6}"]:
                raise UatFailure("UAT-19 template binding mismatch")
            return True

        wait_until("19/bind", template_bound, timeout_s=15, interval_s=0.25)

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
        wait_until("19/vendor-id", template_syncable, timeout_s=15, interval_s=0.25)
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

        wait_until("19/approval", template_approved, timeout_s=15, interval_s=0.25)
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
        result = self._expect("19", valid, 200)
        batch_no = result.get("batch_no")
        accepted = result.get("accepted")
        if (
            not isinstance(batch_no, str)
            or not re.fullmatch(r"[0-9a-f]{32}", batch_no)
            or type(accepted) is not int
            or accepted != 1
        ):
            raise UatFailure("UAT-19 template acceptance mismatch")
        if self.wait_send("19/send", batch_no).get("content") != "尊敬的用户，验证码123456":
            raise UatFailure("UAT-19 rendered content mismatch")
        invalid_biz_id = f"u19-{self.run_id}-bad"
        invalid = self._request(
            self.api,
            "POST",
            "/api/v1/messages/send",
            payload={
                "category": "verify",
                "mobiles": [self.phone(19, 1)],
                "template_id": template_id,
                "template_params": ["超过十个字符的模板参数值", "123456"],
                "biz_id": invalid_biz_id,
            },
            headers=self._api_key("app-iam"),
        )
        self._expect("19", invalid, 422, code="TEMPLATE_PARAM_MISMATCH")
        if self._probe().psql_count(
            "SELECT count(*) FROM sms_batch WHERE biz_id=:'biz_id'", biz_id=invalid_biz_id
        ):
            raise UatFailure("UAT-19 rejected request created a batch")
        if len(self._send_calls(batch_no)) != 1:
            raise UatFailure("UAT-19 duplicate vendor send")

    def case_20(self) -> None:
        wait_until = _e2e().wait_until
        initial_mock = self.mock_state()
        initial_failures = initial_mock.get("callback_failures")
        initial_status = initial_mock.get("callback_status")
        initial_callback_count = initial_mock.get("callback_count")
        if (
            type(initial_failures) is not int
            or type(initial_status) is not int
            or type(initial_callback_count) is not int
            or initial_callback_count < 0
        ):
            raise UatFailure("UAT-20 mock snapshot missing")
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
        event_id = task.get("event_id")
        if not isinstance(task_id, int) or not isinstance(event_id, str) or not event_id:
            raise UatFailure("UAT-20 callback task or event id missing")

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
            current_retry = wait_until(
                f"20-retry-{retry_count}",
                retry_ready(retry_count),
                timeout_s=15,
                interval_s=0.25,
            )
            if (
                current_retry.get("status") != "retrying"
                or current_retry.get("last_http_code") != 500
            ):
                raise UatFailure("UAT-20 unexpected retry result")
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
        dead = wait_until(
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
        if dead.get("retry_count") != 5 or dead.get("last_http_code") != 500:
            raise UatFailure("UAT-20 unexpected dead result")

        def matching_alert() -> bool | None:
            for alert in self._alerts("20", "callback_dead"):
                detail = alert.get("detail")
                if (
                    isinstance(detail, dict)
                    and detail.get("callback_task_id") == task_id
                    and detail.get("app_id") == app_id
                ):
                    return True
            return None

        wait_until("20-alert", matching_alert, timeout_s=15, interval_s=0.25)
        before_replay = self.mock_state()
        if (
            before_replay.get("callback_count") != initial_callback_count + 6
            or before_replay.get("callback_failures") != 0
        ):
            raise UatFailure("UAT-20 automatic callback attempt count mismatch")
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
            done = wait_until(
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
        if done.get("last_http_code") != 200:
            raise UatFailure("UAT-20 unexpected manual retry result")
        callbacks_response = self._request(self.mock, "GET", "/_mock/callbacks")
        if callbacks_response.status != 200 or not isinstance(
            callbacks_response.data, list
        ):
            raise UatFailure("UAT-20 callback evidence missing")
        _verify_batch_callbacks(
            callbacks_response.data[initial_callback_count:],
            secret=callback_secret,
            batch_no=batch_no,
            event_id=event_id,
        )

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
        """按独占应用验证 499/500 条的边界与同日去重，保留其他轮次的告警。"""
        self._wait_admission_ready_for_volume("26")
        opened_at = self.clock()
        current = self._config_values()
        for key, value in (
            ("anomaly_enabled", "true"),
            ("anomaly_multiplier", "3"),
            ("anomaly_min_total", "500"),
        ):
            if current.get(key) != value:
                self.set_config(key, value)
        created = self._expect(
            "26",
            self._admin_writes().create_app(
                {
                    "name": f"uat-anomaly-{self.run_id}",
                    "dept": "平台技术部",
                    "allowed_categories": ["verify"],
                    "daily_quota": 1000,
                }
            ),
            200,
        )
        app_id = created.get("id")
        if type(app_id) is not int or app_id < 1:
            raise UatFailure("UAT-26 app id unavailable")
        self.rollback.defer(lambda: self._disable_app("26", app_id))
        api_key = created.get("api_key")
        if not isinstance(api_key, str) or not api_key:
            raise UatFailure("UAT-26 app credentials missing")
        headers = {"X-Api-Key": api_key}
        day = self._today()
        baseline = {"app_id": str(app_id), "day": day}
        probe = self._probe()
        # 新建应用没有历史。普通 INSERT 遇冲突即失败，绝不覆盖或清理既有基线。
        probe.psql_execute(
            "INSERT INTO stat_daily(stat_date,dim_type,dim_value,category,test_scope,total,"
            "total_segments,delivered,failed,unknown_cnt) "
            "SELECT to_date(:'day','YYYYMMDD')-days_ago,'app',:'app_id',"
            "'verify','all',1,1,1,0,0 FROM generate_series(1,7) AS series(days_ago)",
            **baseline,
        )
        self.rollback.defer(
            lambda: probe.psql_execute(
                "DELETE FROM stat_daily WHERE dim_type='app' AND dim_value=:'app_id' "
                "AND category='verify' AND test_scope='all' "
                "AND stat_date BETWEEN to_date(:'day','YYYYMMDD')-7 "
                "AND to_date(:'day','YYYYMMDD')-1",
                **baseline,
            )
        )
        volume_key = f"quota:volume:app:{app_id}:verify:{day}"
        if probe.redis_int(volume_key) != 0:
            raise UatFailure("UAT-26 new app already has volume")
        scheduled_at = (datetime.now(UTC) + timedelta(days=1)).isoformat()

        def reserve(start: int, end: int) -> None:
            response = self._request(
                self.api,
                "POST",
                "/api/v1/messages/send",
                payload={
                    "category": "verify",
                    "mobiles": [self.phone(26, index) for index in range(start, end)],
                    "content": "验证码135790",
                    "scheduled_at": scheduled_at,
                    "biz_id": f"u26-{self.run_id}-{end}",
                },
                headers=headers,
            )
            data = self._expect("26", response, 200)
            batch_no = data.get("batch_no")
            if not isinstance(batch_no, str) or not re.fullmatch(r"[0-9a-f]{32}", batch_no):
                raise UatFailure("UAT-26 anomaly volume batch missing")
            self.rollback.defer(
                lambda: self._cleanup_http(
                    "26", "POST", f"/api/v1/messages/batches/{batch_no}/cancel", headers=headers
                )
            )
            if data.get("accepted") != end - start or data.get("status") != "scheduled":
                raise UatFailure("UAT-26 anomaly volume batch mismatch")
            if probe.redis_int(volume_key) != end:
                raise UatFailure("UAT-26 anomaly volume counter mismatch")

        def scan() -> int:
            success_sql = (
                "SELECT count(*) FROM job_run WHERE job_name='anomaly_scan' AND status='success'"
            )
            before = probe.psql_count(success_sql)
            self._trigger_job("26", "anomaly_scan")
            _e2e().wait_until(
                "26",
                lambda: True if probe.psql_count(success_sql) > before else None,
                timeout_s=20,
                interval_s=0.5,
            )
            return probe.psql_count(
                "SELECT count(*) FROM alert_log WHERE alert_type='anomaly' "
                "AND detail->>'app_id'=:'app_id' AND detail->>'category'='verify'",
                app_id=str(app_id),
            )

        # 管理写入可能按二次认证的 Retry-After 等待，首个准入快照可能已过期。
        if self.clock() - opened_at >= self.admission_snapshot_ttl_s:
            self._wait_admission_ready_for_volume("26")
        reserve(0, 499)
        if scan() != 0:
            raise UatFailure("UAT-26 anomaly alert below threshold")
        reserve(499, 500)
        if scan() != 1:
            raise UatFailure("UAT-26 anomaly alert missing or duplicated")
        for alert in self._alerts("26", "anomaly"):
            detail = alert.get("detail")
            if not isinstance(detail, dict) or detail.get("app_id") != app_id:
                continue
            recommendation = str(detail.get("recommendation"))
            if (
                alert.get("level") != "crit"
                or alert.get("channels") != "log-sink"
                or detail.get("category") != "verify"
                or detail.get("current_total") != 500
                or detail.get("baseline_days") != 7
                or "验证码发送量异常" not in str(alert.get("title"))
                or "核查" not in recommendation
                or "停用" not in recommendation
            ):
                raise UatFailure("UAT-26 critical recommendation missing")
            break
        else:
            raise UatFailure("UAT-26 new app alert missing from API")
        if scan() != 1:
            raise UatFailure("UAT-26 anomaly alert was not deduplicated")
