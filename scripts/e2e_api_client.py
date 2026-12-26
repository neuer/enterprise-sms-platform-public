"""API UAT 套件的认证、请求发送、管理写与准入等待基础混入类。"""

from __future__ import annotations

import re
import sys
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from admin_write_client import (  # noqa: E402
    AUTH_MAX_ATTEMPTS,
    AUTH_MAX_RETRY_AFTER_S,
    AUTH_MAX_TOTAL_WAIT_S,
    AdminWriteClient,
)
from e2e_api_contracts import (  # noqa: E402
    SHANGHAI,
    TAB_ID,
    ComposeProbe,
    HttpClient,
    HttpResponse,
    HttpTransport,
    RollbackStack,
    UatFailure,
    _e2e,
)


class _UatClientMixin:
    """封装 UAT 请求、鉴权步进、Mock 控制与发送准入状态屏障。"""

    api: HttpTransport | None
    mock: HttpTransport | None
    keys: dict[str, str]
    mock_password: str
    probe: ComposeProbe | None
    run_id: str
    clock: Callable[[], float]
    _phone_bucket: int
    rollback: RollbackStack
    _tokens: dict[str, str]
    _account_ids: dict[str, int]
    _admission_nonces: dict[str, int]
    admission_snapshot_ttl_s: float

    def phone(self, namespace: int, index: int) -> str:
        if namespace < 0 or index < 0 or index >= 1_000:
            raise ValueError("invalid phone namespace")
        tail = namespace * 100_000_000 + self._phone_bucket * 1_000 + index
        if tail >= 10_000_000_000:
            raise ValueError("phone namespace exhausted")
        return f"1{tail:010d}"

    @staticmethod
    def _object(value: object, case_id: str) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise UatFailure(f"UAT-{case_id} invalid response shape")
        return value

    @staticmethod
    def _code(response: HttpResponse) -> str | None:
        if isinstance(response.data, dict):
            value = response.data.get("code")
            if isinstance(value, str):
                return value
        return None

    def _expect(
        self,
        case_id: str,
        response: HttpResponse,
        status: int,
        *,
        code: str | None = None,
    ) -> dict[str, Any]:
        actual_code = self._code(response)
        if response.status != status or (code is not None and actual_code != code):
            suffix = f" code={actual_code}" if actual_code is not None else ""
            if isinstance(response.data, dict):
                detail = response.data.get("detail")
                reason = detail.get("reason") if isinstance(detail, dict) else None
                if isinstance(reason, str) and re.fullmatch(r"[a-z0-9_]{1,64}", reason):
                    suffix += f" reason={reason}"
            raise UatFailure(
                f"UAT-{case_id} expected HTTP {status}, got {response.status}{suffix}"
            )
        if response.data is None:
            return {}
        return self._object(response.data, case_id)

    def _request(
        self,
        client: HttpTransport | None,
        method: str,
        path: str,
        *,
        payload: object = None,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse:
        if client is None:
            raise UatFailure("UAT client is unavailable")
        return client.request(method, path, payload=payload, headers=headers)

    def _authentication_request(
        self,
        path: str,
        *,
        payload: object,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse:
        """仅遵循认证准入的显式可重试提示，最多等待 360 秒且最多重试三次。"""
        if path not in {"/api/v1/web/auth/login", "/api/v1/web/admin/step-up"}:
            raise UatFailure("UAT authentication retry path is invalid")
        waited = 0
        for attempt in range(AUTH_MAX_ATTEMPTS):
            response = self._request(
                self.api,
                "POST",
                path,
                payload=payload,
                headers=headers,
            )
            data = response.data if isinstance(response.data, dict) else {}
            detail = data.get("detail")
            delay = (
                detail.get("retry_after_seconds") if isinstance(detail, dict) else None
            )
            if not (
                response.status == 429
                and data.get("code") == "RATE_LIMITED"
                and isinstance(detail, dict)
                and detail.get("auth_admission_retry") is True
                and type(delay) is int
                and 1 <= delay <= AUTH_MAX_RETRY_AFTER_S
                and attempt + 1 < AUTH_MAX_ATTEMPTS
                and waited + delay <= AUTH_MAX_TOTAL_WAIT_S
            ):
                return response
            time.sleep(delay)
            waited += delay
        raise AssertionError("bounded authentication retry exhausted unexpectedly")

    def login(self, username: str, *, refresh: bool = False) -> str:
        if not refresh and username in self._tokens:
            return self._tokens[username]
        response = self._authentication_request(
            "/api/v1/web/auth/login",
            payload={
                "provider_code": "ad",
                "username": username,
                "password": self.mock_password,
                "session_mode": "refresh",
                "tab_id": TAB_ID,
            },
        )
        data = self._expect("00", response, 200)
        token = data.get("token")
        if not isinstance(token, str) or not token:
            raise UatFailure("UAT-00 login omitted token")
        user = data.get("user")
        if not isinstance(user, dict):
            raise UatFailure("UAT-00 login omitted user")
        account_id = user.get("account_id")
        if (
            not isinstance(account_id, int)
            or isinstance(account_id, bool)
            or account_id < 1
        ):
            raise UatFailure("UAT-00 login omitted account id")
        self._tokens[username] = token
        self._account_ids[username] = account_id
        return token

    def _bearer(self, username: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.login(username)}"}

    def _api_key(self, app: str) -> dict[str, str]:
        key = self.keys.get(app)
        if not key:
            raise UatFailure("UAT API key is unavailable")
        return {"X-Api-Key": key}

    def api_send(
        self,
        case_id: str,
        *,
        app: str,
        category: str,
        mobiles: Sequence[str],
        content: str,
        biz_suffix: str,
    ) -> HttpResponse:
        return self._request(
            self.api,
            "POST",
            "/api/v1/messages/send",
            payload={
                "category": category,
                "mobiles": list(mobiles),
                "content": content,
                "biz_id": f"u{case_id}-{self.run_id}-{biz_suffix}"[:32],
            },
            headers=self._api_key(app),
        )

    def web_send(
        self,
        *,
        category: str,
        mobiles: Sequence[str],
        content: str,
    ) -> HttpResponse:
        # 合成业务键也受手机号保护约束，逐字映射保留 UUID 随机性并避开数字碰撞。
        nonce = _e2e().uuid4().hex.translate(str.maketrans("0123456789", "ghijklmnop"))
        return self._request(
            self.api,
            "POST",
            "/api/v1/web/messages/send",
            payload={
                "category": category,
                "mobiles": list(mobiles),
                "content": content,
                "remark": f"uat-{self.run_id}",
                "biz_id": f"uweb-{self.run_id}-{nonce}"[:32],
            },
            headers=self._bearer("operator01"),
        )

    def mock_state(self) -> dict[str, Any]:
        response = self._request(self.mock, "GET", "/_mock/state")
        return self._expect("00", response, 200)

    def _send_calls(self, batch_no: str) -> list[dict[str, Any]]:
        calls = self.mock_state().get("send_calls")
        if not isinstance(calls, list):
            raise UatFailure("UAT-00 mock state omitted send calls")
        prefix = batch_no[:24]
        return [
            item
            for item in calls
            if isinstance(item, dict)
            and isinstance(item.get("customId"), str)
            and item["customId"].startswith(prefix)
        ]

    def wait_send(
        self, case_id: str, batch_no: str, *, timeout_s: float = 15
    ) -> dict[str, Any]:
        def first_call() -> dict[str, Any] | None:
            calls = self._send_calls(batch_no)
            return calls[0] if calls else None

        result: dict[str, Any] = _e2e().wait_until(
            case_id,
            first_call,
            timeout_s=timeout_s,
        )
        return result

    def _config_values(self) -> dict[str, str | None]:
        response = self._request(
            self.api,
            "GET",
            "/api/v1/web/admin/configs",
            headers=self._bearer("admin01"),
        )
        if response.status != 200 or not isinstance(response.data, list):
            raise UatFailure("UAT config snapshot failed")
        return {
            str(item["key"]): item.get("value")
            for item in response.data
            if isinstance(item, dict) and isinstance(item.get("key"), str)
        }

    def set_config(self, key: str, value: str) -> str | None:
        snapshot = self._config_values()
        previous = snapshot.get(key)
        if key not in snapshot:
            raise UatFailure("UAT config key is unavailable")

        def restore() -> None:
            self._put_config(key, previous)

        self.rollback.defer(restore)
        self._put_config(key, value)
        return previous

    def _admin_writes(self) -> AdminWriteClient[HttpResponse]:
        if self.api is None:
            raise UatFailure("UAT client is unavailable")
        return AdminWriteClient(
            self.api,
            self.login("admin01"),
            self.mock_password,
            failure=UatFailure,
            label="UAT admin write",
        )

    def _put_config(self, key: str, value: str | None) -> None:
        response = self._admin_writes().update_configs({key: value})
        if response.status != 200:
            raise UatFailure(f"UAT config update failed HTTP {response.status}")

    def _disable_app(self, case_id: str, app_id: int) -> None:
        response = self._admin_writes().disable_app(app_id)
        self._expect(case_id, response, 204)

    def _approval(self, case_id: str, batch_no: str) -> dict[str, Any]:
        response = self._request(
            self.api,
            "GET",
            "/api/v1/web/approvals?status=pending&page=1",
            headers=self._bearer("admin01"),
        )
        page = self._expect(case_id, response, 200)
        items = page.get("items")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and item.get("batch_no") == batch_no:
                    return item
        raise UatFailure(f"UAT-{case_id} approval missing")

    def _set_role(self, role: str, role_override: bool) -> None:
        account_id = self._account_ids.get("operator01")
        if account_id is None:
            self.login("operator01", refresh=True)
            account_id = self._account_ids.get("operator01")
        if account_id is None:
            raise UatFailure("UAT operator account id is unavailable")
        parameters = {"role": role, "role_override": role_override}
        headers = self._bearer("admin01")
        grant_response = self._authentication_request(
            "/api/v1/web/admin/step-up",
            payload={
                "operation": "user_role_change",
                "target_id": str(account_id),
                "parameters": parameters,
                "password": self.mock_password,
            },
            headers=headers,
        )
        grant = self._expect("11", grant_response, 200).get("token")
        if not isinstance(grant, str) or not grant:
            raise UatFailure("UAT role reauthentication omitted authorization")
        response = self._request(
            self.api,
            "PUT",
            f"/api/v1/web/admin/users/{account_id}/role",
            payload=parameters,
            headers={**headers, "X-Admin-Step-Up": grant},
        )
        if response.status != 200:
            raise UatFailure(f"UAT role update failed HTTP {response.status}")
        self._tokens.pop("operator01", None)

    def _operator_role(self) -> tuple[str, bool]:
        response = self._request(
            self.api,
            "GET",
            "/api/v1/web/admin/users?keyword=operator01&page=1&page_size=20",
            headers=self._bearer("admin01"),
        )
        page = self._expect("11", response, 200)
        items = page.get("items")
        if not isinstance(items, list):
            raise UatFailure("UAT-11 operator snapshot missing")
        for item in items:
            if isinstance(item, dict) and item.get("username") == "operator01":
                role = item.get("role")
                override = item.get("role_override")
                if isinstance(role, str) and isinstance(override, bool):
                    return role, override
        raise UatFailure("UAT-11 operator snapshot missing")

    def _trigger_job(self, case_id: str, job_name: str) -> None:
        response = self._request(
            self.api,
            "POST",
            f"/api/v1/web/admin/jobs/{urllib.parse.quote(job_name)}/trigger",
            headers=self._bearer("admin01"),
        )
        self._expect(case_id, response, 202)

    def _mock_config(
        self, case_id: str, payload: Mapping[str, object]
    ) -> dict[str, Any]:
        response = self._request(self.mock, "POST", "/_mock/state", payload=dict(payload))
        return self._expect(case_id, response, 200)

    def _cleanup_http(
        self,
        case_id: str,
        method: str,
        path: str,
        *,
        client: HttpClient | None = None,
        payload: object = None,
        headers: Mapping[str, str] | None = None,
        allowed: tuple[int, ...] = (200,),
    ) -> None:
        response = self._request(
            self.api if client is None else client,
            method,
            path,
            payload=payload,
            headers=headers,
        )
        if response.status not in allowed:
            raise UatFailure(f"UAT-{case_id} cleanup HTTP {response.status}")

    def _force_resume_and_verify_unpaused(self, case_id: str) -> None:
        self._expect(
            case_id,
            self._request(
                self.api,
                "POST",
                "/api/v1/web/admin/queue/resume?force=true",
                headers=self._bearer("admin01"),
            ),
            200,
        )
        status = self._expect(
            case_id,
            self._request(
                self.api,
                "GET",
                "/api/v1/web/admin/queue/status",
                headers=self._bearer("admin01"),
            ),
            200,
        )
        if status.get("realtime_code") is not None or status.get("bulk_code") is not None:
            raise UatFailure(f"UAT-{case_id} queue pause cleanup failed")

    def _alerts(self, case_id: str, alert_type: str) -> list[dict[str, Any]]:
        response = self._request(
            self.api,
            "GET",
            "/api/v1/web/admin/alerts?"
            + urllib.parse.urlencode(
                {"alert_type": alert_type, "page": 1, "page_size": 100}
            ),
            headers=self._bearer("admin01"),
        )
        page = self._expect(case_id, response, 200)
        items = page.get("items")
        return (
            [item for item in items if isinstance(item, dict)]
            if isinstance(items, list)
            else []
        )

    def wait_batch_status(
        self,
        case_id: str,
        batch_no: str,
        expected: str,
        *,
        app: str | None = None,
        timeout_s: float = 20,
    ) -> dict[str, Any]:
        def selected() -> dict[str, Any] | None:
            batch = self._batch(case_id, batch_no, app=app)
            return batch if batch.get("status") == expected else None

        result: dict[str, Any] = _e2e().wait_until(
            case_id, selected, timeout_s=timeout_s, interval_s=0.5
        )
        return result

    def _batch(
        self, case_id: str, batch_no: str, *, app: str | None = None
    ) -> dict[str, Any]:
        headers = self._api_key(app) if app is not None else self._bearer("admin01")
        response = self._request(
            self.api,
            "GET",
            f"/api/v1/messages/batches/{urllib.parse.quote(batch_no)}",
            headers=headers,
        )
        return self._expect(case_id, response, 200)

    def _quota_key(self, app_id: int, date_key: str) -> str:
        return f"quota:app:{app_id}:{date_key}"

    def _today(self) -> str:
        return datetime.now(UTC).astimezone(SHANGHAI).strftime("%Y%m%d")

    def _probe(self) -> ComposeProbe:
        if self.probe is None:
            raise UatFailure("UAT Compose probe is unavailable")
        return self.probe

    def _wait_send_pipeline_idle(self, case_id: str) -> None:
        def pending() -> bool | None:
            count = self._probe().psql_count(
                "SELECT count(*) FROM sms_batch b "
                "WHERE b.status = 'queued' "
                "OR EXISTS ("
                "SELECT 1 FROM sms_chunk c "
                "WHERE c.batch_id = b.id "
                "AND c.status IN ('pending','submitting','retrying','split_capacity_blocked','failover_pending')"  # noqa: E501
                ")"
            )
            return True if count == 0 else None

        _e2e().wait_until(case_id, pending, timeout_s=30, interval_s=0.5)

    def _refresh_admission_snapshot(self, case_id: str) -> None:
        """用 1 条 verify 触发 persist。号码落在 900+，避开 UAT-26 的 0-499。

        persist 在 authorize 拒答之前就会跑。进程内 CLOSED 缓存可能先 503，
        仍算一次刷新，不能把 200 当成 hold-complete 的前置条件。
        """

        # 同一用例可能多次等待 OPEN。跨等待窗口续用序号，避免幂等回放跳过准入刷新。
        nonce = self._admission_nonces.get(case_id, 0)
        self._admission_nonces[case_id] = nonce + 1
        self.api_send(
            case_id,
            app="app-iam",
            category="verify",
            mobiles=[self.phone(int(case_id), 900 + nonce)],
            content="验证码000000",
            biz_suffix=f"adm{nonce}",
        )

    def _seed_completed_admission_hold(self) -> None:
        """热启动必须代表 hold 已结束，不能把初始化标记当 OPEN。"""

        self._probe().psql_execute(
            "INSERT INTO send_admission_state ("
            "scope, state, reason_code, state_epoch, hold_until, "
            "valid_until, observed_at, updated_at"
            ") VALUES ("
            "'send', 'degraded', 'recovery_hold', 1, "
            "now() - interval '1 second', now() - interval '1 second', now(), now()"
            ") ON CONFLICT (scope) DO UPDATE "
            "SET state='degraded', reason_code='recovery_hold', "
            "hold_until=now() - interval '1 second', "
            "valid_until=now() - interval '1 second' "
            "WHERE send_admission_state.scope='send' "
            "AND NOT (send_admission_state.state='open' "
            "AND send_admission_state.valid_until>now()) "
            "AND NOT COALESCE(send_admission_state.hold_until>now(),false)"
        )

    def _wait_admission_ready_for_volume(self, case_id: str) -> None:
        """大请求必须等到新鲜 OPEN。过期 hold 仍是 recovery_hold，不能当放行。

        进程内快照 TTL 为 5s。DB 先写成 OPEN 时缓存仍可能是 degraded，
        大批通知可能仍受恢复预算限制。必须等 TTL 过期后再 persist 一次。
        """

        def readiness() -> str:
            # OPEN 的数据库有效期也会走完。起点不足 5.1s 缓存期和探针开销时，
            # 先用普通 verify 刷新，不能在等待中跨过过期点触发下一轮恢复。
            return self._probe().psql_value(
                "SELECT CASE WHEN state='open' AND valid_until > now() + interval '8 seconds' "
                "THEN 'ready' WHEN state='open' AND valid_until > now() THEN 'short' "
                "WHEN hold_until > now() THEN 'hold' "
                "ELSE 'wait' END FROM send_admission_state WHERE scope='send'"
            )

        first = readiness()
        if first not in {"ready", "short", "hold"}:
            self._seed_completed_admission_hold()
            first = ""
        open_since: float | None = None
        next_refresh: float | None = None

        def persist_until_open() -> bool | None:
            nonlocal first, open_since, next_refresh
            # 直接使用首次观察，避免短快照在两次 Compose 查询间过期。
            current = first or readiness()
            first = ""
            now = self.clock()
            if current == "hold":
                # 保持期内重复刷新会续长降级快照，让恢复后的 OPEN 无法及时落库。
                open_since = None
                return None
            checking = current == "ready" or (current == "short" and open_since is not None)
            if checking:
                if open_since is None:
                    open_since = now
                if now - open_since < self.admission_snapshot_ttl_s:
                    return None
            else:
                open_since = None
            # 同一缓存期只触发一次小请求。持续不可用时也不会耗尽探针号码。
            if next_refresh is not None and now < next_refresh:
                return None
            self._refresh_admission_snapshot(case_id)
            next_refresh = now + self.admission_snapshot_ttl_s
            if checking and readiness() == "ready":
                return True
            open_since = None
            return None

        _e2e().wait_until(f"{case_id}/admission", persist_until_open, timeout_s=75, interval_s=0.5)
