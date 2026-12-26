"""API UAT 发送流水线、审批、配额、黑名单与不确定态对账用例（UAT-05..17）。"""

from __future__ import annotations

import json
import re
import sys
import time
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from e2e_api_client import _UatClientMixin  # noqa: E402
from e2e_api_contracts import UatFailure, _e2e  # noqa: E402


class _UatSendCasesMixin(_UatClientMixin):
    """承载 UAT-05 至 UAT-17 发送准入与状态机用例。"""

    def case_05(self) -> None:
        phone = self.phone(5, 0)
        first = self._expect(
            "05",
            self.api_send(
                "05",
                app="app-oa",
                category="notice",
                mobiles=[phone],
                content="幂等验收通知",
                biz_suffix="same",
            ),
            200,
        )
        second = self._expect(
            "05",
            self.api_send(
                "05",
                app="app-oa",
                category="notice",
                mobiles=[phone],
                content="幂等验收通知",
                biz_suffix="same",
            ),
            200,
        )
        batch_no = first.get("batch_no")
        if not isinstance(batch_no, str) or second.get("batch_no") != batch_no:
            raise UatFailure("UAT-05 idempotent batch mismatch")
        if first.get("idempotent") is not False or second.get("idempotent") is not True:
            raise UatFailure("UAT-05 idempotent flags mismatch")
        self.wait_send("05", batch_no)
        if len(self._send_calls(batch_no)) != 1:
            raise UatFailure("UAT-05 duplicate vendor send")

    def case_06(self) -> None:
        response = self.api_send(
            "06",
            app="app-iam",
            category="notice",
            mobiles=[self.phone(6, 0)],
            content="类别越权验收",
            biz_suffix="deny",
        )
        self._expect("06", response, 403, code="CATEGORY_NOT_ALLOWED")

    def case_07(self) -> None:
        _e2e().wait_for_freq_minute_slack()
        shared = self.phone(7, 0)
        self._expect(
            "07",
            self.api_send(
                "07",
                app="app-iam",
                category="verify",
                mobiles=[shared],
                content="验证码123456",
                biz_suffix="first",
            ),
            200,
        )
        second = self._expect(
            "07",
            self.api_send(
                "07",
                app="app-iam",
                category="verify",
                mobiles=[shared, self.phone(7, 1)],
                content="验证码654321",
                biz_suffix="second",
            ),
            200,
        )
        if second.get("accepted") != 1 or second.get("removed_freq_limit") != 1:
            raise UatFailure("UAT-07 frequency removal mismatch")

    def case_08(self) -> None:
        self._expect(
            "08",
            self.api_send(
                "08",
                app="app-oa",
                category="market",
                mobiles=[self.phone(8, 0)],
                content="已下线类别验收",
                biz_suffix="retired",
            ),
            400,
            code="INVALID_PARAM",
        )

    def case_09(self) -> None:
        headers = self._bearer("operator01")
        reference = "11111111-1111-4111-8111-111111111111"
        retired: tuple[dict[str, object], ...] = (
            {"category": "market"}, {"is_test": True}, {"is_test": False},
            {"consent_confirmed": True}, {"import_id": reference},
        )
        for index, fields in enumerate(retired):
            response = self._request(
                self.api, "POST", "/api/v1/web/messages/send",
                payload={
                    "category": "notice", "content": "旧参数拒绝验收",
                    "mobiles": [self.phone(9, index)], "biz_id": f"old-{self.run_id}-{index}",
                    **fields,
                },
                headers=headers,
            )
            self._expect("09", response, 400, code="INVALID_PARAM")
            preview = self._request(
                self.api, "POST", "/api/v1/web/billing/preview",
                payload={
                    "category": "notice", "content": "旧参数拒绝验收",
                    "accepted_count": 1, **fields,
                },
                headers=headers,
            )
            self._expect("09", preview, 400, code="INVALID_PARAM")
        root = "/api/v1/web/messages/import"
        for method, path in (
            ("POST", root), ("GET", f"{root}/{reference}"),
            ("GET", f"{root}/{reference}/invalid-file"),
        ):
            self._expect("09", self._request(self.api, method, path, headers=headers), 404)

    def case_10(self) -> None:
        self._wait_admission_ready_for_volume("10")
        for length, expected in ((70, 1), (71, 2)):
            preview = self._expect(
                "10",
                self._request(
                    self.api, "POST", "/api/v1/web/billing/preview",
                    payload={"category": "notice", "accepted_count": 1, "content": "通" * length},
                    headers=self._bearer("operator01"),
                ),
                200,
            )
            if (
                preview.get("quota_cost") != expected
                or preview.get("final_content") != "通" * length
            ):
                raise UatFailure("UAT-10 notice preview mismatch")
        accepted = self._expect(
            "10",
            self.web_send(category="notice", mobiles=[self.phone(10, 1)], content="通" * 71),
            200,
        )
        batch_no = accepted.get("batch_no")
        if not isinstance(batch_no, str) or accepted.get("est_segments") != 2:
            raise UatFailure("UAT-10 notice acceptance mismatch")
        if self.wait_send("10", batch_no).get("content") != "通" * 71:
            raise UatFailure("UAT-10 notice content changed")
        response = self._request(
            self.api,
            "GET",
            "/api/v1/web/admin/audit-logs?action=message_send&page=1&page_size=100",
            headers=self._bearer("admin01"),
        )
        page = self._expect("10", response, 200)
        items = page.get("items")
        matched = (
            [
                item
                for item in items
                if isinstance(items, list)
                and isinstance(item, dict)
                and item.get("object_id") == batch_no
            ]
            if isinstance(items, list)
            else []
        )
        if not matched or not isinstance(matched[0].get("after_val"), dict):
            raise UatFailure("UAT-10 notice audit missing")
        after = matched[0]["after_val"]
        serialized_after = json.dumps(after, ensure_ascii=False, sort_keys=True)
        if (
            set(after) != {"batch_no", "phone_count"}
            or after.get("batch_no") != batch_no
            or after.get("phone_count") != 1
            or re.search(r"(?<!\d)1\d{10}(?!\d)", serialized_after) is not None
        ):
            raise UatFailure("UAT-10 notice audit mismatch")

    def case_11(self) -> None:
        # 独立分片也必须等真实 OPEN，不能依赖前一个发送场景预热。
        self.login("operator01")
        self._wait_admission_ready_for_volume("11")
        data = self._expect(
            "11",
            self.web_send(
                category="notice",
                mobiles=[self.phone(11, index) for index in range(100)],
                content="审批阈值验收",
            ),
            200,
        )
        batch_no = data.get("batch_no")
        if data.get("status") != "pending_approval" or not isinstance(batch_no, str):
            raise UatFailure("UAT-11 approval threshold mismatch")
        approval = self._approval("11", batch_no)
        approval_id = approval.get("id")
        if not isinstance(approval_id, int):
            raise UatFailure("UAT-11 approval id missing")
        generation = approval.get("generation")
        if not isinstance(generation, int) or generation < 1:
            raise UatFailure("UAT-11 approval generation missing")
        decision = {
            "action": "approve",
            "reason": None,
            "expected_generation": generation,
        }

        original_role, original_override = self._operator_role()
        self.rollback.defer(lambda: self._set_role(original_role, original_override))
        self._set_role("approver", True)
        self.login("operator01", refresh=True)
        self_response = self._request(
            self.api,
            "POST",
            f"/api/v1/web/approvals/{approval_id}/decision",
            payload=decision,
            headers=self._bearer("operator01"),
        )
        self._expect("11", self_response, 403, code="SELF_APPROVAL_DENIED")
        self._set_role(original_role, original_override)
        approved = self._request(
            self.api,
            "POST",
            f"/api/v1/web/approvals/{approval_id}/decision",
            payload=decision,
            headers=self._bearer("approver01"),
        )
        self._expect("11", approved, 200)

    def case_12(self) -> None:
        # 登录可能等待认证准入；完成后复用隔离 UAT 的发送准备逻辑。
        self.login("operator01")
        self._wait_admission_ready_for_volume("12")
        self.set_config("approval_threshold", "1")
        quota_key = self._quota_key(0, self._today())
        before = self._probe().redis_int(quota_key)
        data = self._expect(
            "12",
            self.web_send(
                category="notice",
                mobiles=[self.phone(12, 0)],
                content="审批过期验收",
            ),
            200,
        )
        batch_no = data.get("batch_no")
        if data.get("status") != "pending_approval" or not isinstance(batch_no, str):
            raise UatFailure("UAT-12 pending approval missing")
        quota_cost = data.get("quota_cost")
        if quota_cost != 1:
            raise UatFailure("UAT-12 quota reservation mismatch")

        def quota_reserved() -> bool | None:
            return (
                True
                if self._probe().redis_int(quota_key) == before + quota_cost
                else None
            )

        wait_until = _e2e().wait_until
        wait_until("12", quota_reserved, timeout_s=15, interval_s=0.25)

        self._probe().psql_execute(
            "UPDATE approval SET expires_at=now()+interval '5 seconds' "
            "WHERE batch_id=(SELECT id FROM sms_batch "
            "WHERE batch_no=CAST(:'batch_no' AS char(32))) "
            "AND status='pending'",
            batch_no=batch_no,
        )
        time.sleep(6)
        self._trigger_job("12", "expire_approvals")

        def expired() -> dict[str, Any] | None:
            batch = self._batch("12", batch_no)
            return batch if batch.get("status") == "expired" else None

        wait_until("12", expired, timeout_s=15, interval_s=0.5)

        def quota_refunded() -> bool | None:
            return True if self._probe().redis_int(quota_key) == before else None

        wait_until("12", quota_refunded, timeout_s=15, interval_s=0.25)

        def expiration_alert() -> bool | None:
            return (
                True
                if any(
                    isinstance(item.get("detail"), dict)
                    and item["detail"].get("batch_no") == batch_no
                    for item in self._alerts("12", "approval_expired")
                )
                else None
            )

        wait_until("12", expiration_alert, timeout_s=15, interval_s=0.25)

    def case_13(self) -> None:
        # 前一场景等待审批过期时，准入快照也可能过期。先等 OPEN 再取计费基线。
        self._wait_admission_ready_for_volume("13")
        app_id_raw = self._probe().psql_value("SELECT id FROM app WHERE name='app-oa'")
        if not app_id_raw.isdecimal():
            raise UatFailure("UAT-13 app id unavailable")
        quota_key = self._quota_key(int(app_id_raw), self._today())
        before = self._probe().redis_int(quota_key)
        data = self._expect(
            "13",
            self.api_send(
                "13",
                app="app-oa",
                category="notice",
                mobiles=[self.phone(13, index) for index in range(100)],
                content="计" * 150,
                biz_suffix="segments",
            ),
            200,
        )
        if data.get("est_segments") != 3 or data.get("quota_cost") != 300:
            raise UatFailure("UAT-13 billing mismatch")
        if self._probe().redis_int(quota_key) - before != 300:
            raise UatFailure("UAT-13 quota delta mismatch")

    def case_14(self) -> None:
        blocked_phone = self.phone(14, 0)
        added = self._expect(
            "14",
            self._request(
                self.api,
                "POST",
                "/api/v1/web/admin/blacklist",
                payload={
                    "phones": [blocked_phone],
                    "source": "manual",
                    "remark": "uat",
                },
                headers=self._bearer("admin01"),
            ),
            200,
        )
        blacklist_items = added.get("items")
        if not isinstance(blacklist_items, list) or not blacklist_items:
            raise UatFailure("UAT-14 blacklist creation failed")
        phone_hmac = blacklist_items[0].get("phone_hmac")
        if not isinstance(phone_hmac, str):
            raise UatFailure("UAT-14 blacklist reference missing")
        self.rollback.defer(
            lambda: self._cleanup_http(
                "14",
                "DELETE",
                f"/api/v1/web/admin/blacklist/{urllib.parse.quote(phone_hmac)}",
                headers=self._bearer("admin01"),
                allowed=(204,),
            )
        )
        filtered = self._expect(
            "14",
            self.api_send(
                "14",
                app="app-oa",
                category="notice",
                mobiles=[blocked_phone, self.phone(14, 1)],
                content="黑名单验收通知",
                biz_suffix="blacklist",
            ),
            200,
        )
        if filtered.get("accepted") != 1 or filtered.get("removed_blacklist") != 1:
            raise UatFailure("UAT-14 blacklist removal mismatch")

        word = f"敏感验收{self.run_id}"
        created_response = self._request(
            self.api,
            "POST",
            "/api/v1/web/admin/sensitive-words",
            payload={"words": [word]},
            headers=self._bearer("admin01"),
        )
        if created_response.status != 200 or not isinstance(created_response.data, dict):
            raise UatFailure("UAT-14 sensitive word creation failed")
        created = created_response.data.get("items") or []
        word_id = (
            created[0].get("id") if created and isinstance(created[0], dict) else None
        )
        if not isinstance(word_id, int):
            raise UatFailure("UAT-14 sensitive word reference missing")
        self.rollback.defer(
            lambda: self._cleanup_http(
                "14",
                "DELETE",
                f"/api/v1/web/admin/sensitive-words/{word_id}",
                headers=self._bearer("admin01"),
                allowed=(204,),
            )
        )
        sensitive = self.api_send(
            "14",
            app="app-oa",
            category="notice",
            mobiles=[self.phone(14, 2)],
            content=f"通知{word}",
            biz_suffix="sensitive",
        )
        self._expect("14", sensitive, 422, code="SENSITIVE_WORD")

    def case_15(self) -> None:
        app_id_raw = self._probe().psql_value("SELECT id FROM app WHERE name='app-oa'")
        if not app_id_raw.isdecimal():
            raise UatFailure("UAT-15 app id unavailable")
        quota_key = self._quota_key(int(app_id_raw), self._today())
        before = self._probe().redis_int(quota_key)
        scheduled_at = (datetime.now(UTC) + timedelta(days=1)).isoformat()
        response = self._request(
            self.api,
            "POST",
            "/api/v1/messages/send",
            payload={
                "category": "notice",
                "mobiles": [self.phone(15, 0)],
                "content": "定时取消验收",
                "scheduled_at": scheduled_at,
                "biz_id": f"u15-{self.run_id}",
            },
            headers=self._api_key("app-oa"),
        )
        data = self._expect("15", response, 200)
        batch_no = data.get("batch_no")
        if data.get("status") != "scheduled" or not isinstance(batch_no, str):
            raise UatFailure("UAT-15 scheduled batch missing")
        cancel = self._request(
            self.api,
            "POST",
            f"/api/v1/messages/batches/{urllib.parse.quote(batch_no)}/cancel",
            headers=self._api_key("app-oa"),
        )
        self._expect("15", cancel, 200)
        if self._batch("15", batch_no, app="app-oa").get("status") != "cancelled":
            raise UatFailure("UAT-15 batch was not cancelled")

        def quota_refunded() -> bool | None:
            return True if self._probe().redis_int(quota_key) == before else None

        wait_until = _e2e().wait_until
        wait_until("15", quota_refunded, timeout_s=15, interval_s=0.25)

    def case_16(self) -> None:
        self._wait_send_pipeline_idle("16/precondition")
        wait_until = _e2e().wait_until
        initial_mock = self.mock_state()
        initial_balance = initial_mock.get("balance")
        initial_latency = initial_mock.get("latency_ms")
        initial_code = initial_mock.get("next_send_code")
        initial_times = initial_mock.get("next_send_times")
        if not isinstance(initial_balance, int) or not isinstance(initial_latency, int):
            raise UatFailure("UAT-16 mock snapshot missing")
        initial_queue = self._expect(
            "16",
            self._request(
                self.api,
                "GET",
                "/api/v1/web/admin/queue/status",
                headers=self._bearer("admin01"),
            ),
            200,
        )
        if (
            initial_queue.get("realtime_code") is not None
            or initial_queue.get("bulk_code") is not None
        ):
            raise UatFailure("UAT-16 requires unpaused queues")

        def restore_balance_fault() -> None:
            payload: dict[str, object] = {
                "balance": initial_balance,
                "latency_ms": initial_latency,
            }
            if (
                isinstance(initial_code, int)
                and isinstance(initial_times, int)
                and initial_times > 0
            ):
                payload |= {"next_send_code": initial_code, "times": initial_times}
            else:
                payload["clear_send_error"] = True
            self._mock_config("16", payload)
            self._trigger_job("16", "poll_balance")

            def balance_restored() -> bool | None:
                current = self._expect(
                    "16",
                    self._request(
                        self.api,
                        "GET",
                        "/api/v1/web/admin/queue/status",
                        headers=self._bearer("admin01"),
                    ),
                    200,
                )
                return True if current.get("balance") == initial_balance else None

            wait_until("16", balance_restored, timeout_s=15, interval_s=0.5)
            self._force_resume_and_verify_unpaused("16")

        self.rollback.defer(restore_balance_fault)
        self._mock_config("16", {"next_send_code": 999, "times": 1})
        data = self._expect(
            "16",
            self.api_send(
                "16",
                app="app-oa",
                category="notice",
                mobiles=[self.phone(16, 0)],
                content="余额熔断验收",
                biz_suffix="balance",
            ),
            200,
        )
        batch_no = data.get("batch_no")
        if not isinstance(batch_no, str):
            raise UatFailure("UAT-16 batch missing")
        self.wait_batch_status(
            "16/balance-blocked",
            batch_no,
            "balance_blocked",
            app="app-oa",
        )
        status = self._expect(
            "16",
            self._request(
                self.api,
                "GET",
                "/api/v1/web/admin/queue/status",
                headers=self._bearer("admin01"),
            ),
            200,
        )
        if status.get("realtime_code") != "999" or status.get("bulk_code") != "999":
            raise UatFailure("UAT-16 queue pause mismatch")
        if not any(
            item.get("level") == "crit"
            for item in self._alerts("16", "balance_blocked")
        ):
            raise UatFailure("UAT-16 critical alert missing")
        self._mock_config("16", {"balance": 1_000_000, "latency_ms": 0})
        self._trigger_job("16", "poll_balance")

        def balance_ready() -> dict[str, Any] | None:
            current = self._expect(
                "16",
                self._request(
                    self.api,
                    "GET",
                    "/api/v1/web/admin/queue/status",
                    headers=self._bearer("admin01"),
                ),
                200,
            )
            return current if current.get("balance") == 1_000_000 else None

        wait_until(
            "16/balance-ready",
            balance_ready,
            timeout_s=15,
            interval_s=0.5,
        )
        resumed = self._request(
            self.api,
            "POST",
            "/api/v1/web/admin/queue/resume",
            headers=self._bearer("admin01"),
        )
        result = self._expect("16", resumed, 200)
        if result.get("resumed_batches", 0) < 1:
            raise UatFailure("UAT-16 no batch resumed")
        self.wait_send("16/resumed-send", batch_no, timeout_s=15)
        if len(self._send_calls(batch_no)) != 1:
            raise UatFailure("UAT-16 resumed batch was not submitted once")

    def case_17(self) -> None:
        self._wait_send_pipeline_idle("17")
        wait_until = _e2e().wait_until
        initial_latency = self.mock_state().get("send_latency_ms")
        if not isinstance(initial_latency, int):
            raise UatFailure("UAT-17 mock snapshot missing")
        self._mock_config("17", {"send_latency_ms": 12_000})
        self.rollback.defer(
            lambda: self._mock_config("17", {"send_latency_ms": initial_latency})
        )
        data = self._expect(
            "17",
            self.api_send(
                "17",
                app="app-iam",
                category="verify",
                mobiles=[self.phone(17, 0)],
                content="验证码246810",
                biz_suffix="uncertain",
            ),
            200,
        )
        batch_no = data.get("batch_no")
        if not isinstance(batch_no, str):
            raise UatFailure("UAT-17 batch missing")

        def uncertain() -> str | None:
            value = self._probe().psql_value(
                "SELECT c.status FROM sms_chunk c JOIN sms_batch b ON b.id=c.batch_id "
                "WHERE b.batch_no=CAST(:'batch_no' AS char(32))",
                batch_no=batch_no,
            )
            return value if value == "uncertain" else None

        wait_until("17/uncertain", uncertain, timeout_s=35, interval_s=0.5)
        self._mock_config("17", {"send_latency_ms": 0})
        call = self.wait_send("17/send-call", batch_no, timeout_s=15)
        custom_id = call.get("customId")
        if not isinstance(custom_id, str) or len(self._send_calls(batch_no)) != 1:
            raise UatFailure("UAT-17 vendor send count mismatch")
        time.sleep(2.2)

        def poll_idle() -> bool | None:
            # 单并发回执 worker 可能还在处理前序大批次，独立核对最近一次轮询。
            running = self._probe().psql_count(
                "SELECT count(*) FROM (SELECT status FROM job_run "
                "WHERE job_name='poll_report' ORDER BY started_at DESC, id DESC LIMIT 1) latest "
                "WHERE status='running'"
            )
            return True if running == 0 else None

        wait_until("17/poll-idle", poll_idle, timeout_s=60, interval_s=0.5)
        self._trigger_job("17", "poll_report")

        def raw_exists() -> int | None:
            value = self._probe().psql_value(
                "SELECT count(*) FROM raw_vendor_log "
                "WHERE source='report' AND capture_state='complete' "
                "AND octet_length(payload_enc)>0 "
                "AND custom_ids @> ARRAY[CAST(:'custom_id' AS text)]",
                custom_id=custom_id,
            )
            return int(value) if value.isdecimal() and int(value) > 0 else None

        wait_until("17/raw", raw_exists, timeout_s=20, interval_s=0.5)
        self._trigger_job("17", "reconcile")

        def submitted() -> str | None:
            value = self._probe().psql_value(
                "SELECT c.status FROM sms_chunk c JOIN sms_batch b ON b.id=c.batch_id "
                "WHERE b.batch_no=CAST(:'batch_no' AS char(32))",
                batch_no=batch_no,
            )
            return value if value == "submitted" else None

        wait_until("17/submitted", submitted, timeout_s=20, interval_s=0.5)
        if len(self._send_calls(batch_no)) != 1:
            raise UatFailure("UAT-17 uncertain batch was resent")
