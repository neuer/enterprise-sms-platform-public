"""写端点标记、审计载荷防泄漏与同事务写入 helper。"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from decimal import Decimal
from functools import wraps
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.auth.accounts import ActorPrincipal
from app.core.correlation import current_correlation_id
from app.core.sensitive_text import PHONE_IN_TEXT

FORBIDDEN_AUDIT_KEY = re.compile(
    r"(?:^|_)(?:phone|phones|mobile|mobiles|token|secret|password|"
    r"body|request|request_body|content|ciphertext|encrypted)(?:$|_)",
    re.IGNORECASE,
)
DATABASE_FORBIDDEN_AUDIT_KEY = re.compile(
    r"^(?:phones?|mobiles?|phone_enc|phone_hmac|phone_list|mobile_list|"
    r".*_(?:enc|hmac)|.*token.*|.*secret.*|.*password.*|body|request|"
    r"request_body|content|ciphertext|encrypted(?:_list)?)$",
    re.IGNORECASE,
)
AUDIT_BATCH_NO = re.compile(r"[0-9a-f]{32}")
_AUDIT_REF_DIGITS = str.maketrans("0123456789", "ghijklmnop")


def audit_uuid_ref(value: UUID) -> str:
    """把 UUID 编码成不含数字的审计载荷引用，供 object_id 之外的跨行关联。

    规范 UUID 文本末段 12 位 hex 约 0.045% 会形成独立的「1 开头 11 位数字」，
    被 ck_audit_payload_no_pii 判为手机号而让审计永久写入失败。
    规范 UUID 只含 0-9、a-f 与连字符，把数字逐位映射到 g-p 后仍一一对应、保持
    8-4-4-4-12 形状且不含任何数字。SQL 侧等价写法：
    ``translate(<uuid>::text, '0123456789', 'ghijklmnop')``。
    """

    return str(value).translate(_AUDIT_REF_DIGITS)


@dataclass(frozen=True, slots=True)
class AuditEvent:
    """审计事件只引用稳定主体；actor 名称仅是事件时展示快照。"""

    principal: ActorPrincipal
    action: str
    object_type: str | None = None
    object_id: str | None = None
    role: str | None = None
    ip: str | None = None
    before: dict[str, object] | None = None
    after: dict[str, object] | None = None


def validate_audit_payload(value: object) -> None:
    """递归拒绝手机号、逐号密文/HMAC、token、secret 与请求正文。

    与 ck_audit_payload_no_pii 对齐：仅顶层 batch_no 且为 32 位小写 hex 时
    豁免手机号检测，避免批次号中的数字片段误判；嵌套或其它键不豁免。
    """

    if value is None:
        return
    if not isinstance(value, dict):
        raise ValueError("audit payload must be an object")
    if "batch_no" in value:
        batch_no = value["batch_no"]
        if not isinstance(batch_no, str) or AUDIT_BATCH_NO.fullmatch(batch_no) is None:
            raise ValueError("audit payload contains an invalid batch reference")
        value = {key: item for key, item in value.items() if key != "batch_no"}
    _reject_sensitive(value, key=None)


def _reject_sensitive(value: object, *, key: str | None) -> None:
    if key is not None and (
        FORBIDDEN_AUDIT_KEY.search(key) or DATABASE_FORBIDDEN_AUDIT_KEY.fullmatch(key)
    ):
        raise ValueError("audit payload contains a forbidden field")
    if isinstance(value, dict):
        for nested_key, nested_value in value.items():
            if not isinstance(nested_key, str):
                raise ValueError("audit payload contains a non-string key")
            if PHONE_IN_TEXT.search(nested_key):
                raise ValueError("audit payload contains a phone number")
            _reject_sensitive(nested_value, key=nested_key)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _reject_sensitive(item, key=key)
        return
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("audit payload contains a non-JSON number")
    # JSONB 将科学计数法展开为十进制；与数据库文本兜底使用相同数值外形。
    numeric = (
        format(Decimal(str(value)), "f")
        if isinstance(value, (int, float)) and not isinstance(value, bool)
        else None
    )
    if numeric is not None and PHONE_IN_TEXT.search(numeric):
        raise ValueError("audit payload contains a phone number")
    if isinstance(value, str) and PHONE_IN_TEXT.search(value):
        raise ValueError("audit payload contains a phone number")
    if not isinstance(value, (str, int, float, bool, type(None))):
        raise ValueError("audit payload contains a non-JSON value")


async def insert_audit(connection: AsyncConnection, event: AuditEvent) -> None:
    """使用调用方连接写入审计；失败向外抛出并回滚同一业务事务。"""

    if not 1 <= len(event.action) <= 48:
        raise ValueError("invalid audit action")
    if event.object_type is not None and len(event.object_type) > 32:
        raise ValueError("invalid audit object_type")
    if event.object_id is not None and len(event.object_id) > 64:
        raise ValueError("invalid audit object_id")
    validate_audit_payload(event.before)
    validate_audit_payload(event.after)
    correlation_id = current_correlation_id()
    assert correlation_id is not None
    object_id_sql = ":object_id"
    object_id_value: str | int | None = event.object_id
    if event.object_id is not None and event.object_id.isdigit():
        parsed = int(event.object_id)
        if -(2**63) <= parsed < 2**63:
            object_id_sql = "CAST(CAST(:object_id AS bigint) AS text)"
            object_id_value = parsed
    await connection.execute(
        text(
            f"""
            INSERT INTO audit_log(
              correlation_id,actor,actor_subject_kind,actor_account_id,
              actor_identity_id,actor_app_id,role,ip,action,object_type,
              object_id,before_val,after_val
            ) VALUES(
              :correlation_id,:actor,:subject_kind,:account_id,:identity_id,
              :app_id,:role,CAST(:ip AS inet),:action,:object_type,{object_id_sql},
              CAST(:before AS jsonb),CAST(:after AS jsonb)
            )
            """
        ),
        {
            "correlation_id": correlation_id,
            "actor": event.principal.actor_name,
            "subject_kind": event.principal.subject_kind,
            "account_id": event.principal.actor_account_id,
            "identity_id": event.principal.actor_identity_id,
            "app_id": event.principal.actor_app_id,
            "role": event.role,
            "ip": event.ip,
            "action": event.action,
            "object_type": event.object_type,
            "object_id": object_id_value,
            "before": (
                json.dumps(event.before, ensure_ascii=False)
                if event.before is not None
                else None
            ),
            "after": (
                json.dumps(event.after, ensure_ascii=False)
                if event.after is not None
                else None
            ),
        },
    )


def audited[**P, R](
    action: str,
) -> Callable[
    [Callable[P, Coroutine[object, object, R]]],
    Callable[P, Coroutine[object, object, R]],
]:
    """标记写端点的审计动作且绝不拦截或吞掉业务异常。"""

    def decorate(
        function: Callable[P, Coroutine[object, object, R]],
    ) -> Callable[P, Coroutine[object, object, R]]:
        @wraps(function)
        async def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
            return await function(*args, **kwargs)

        wrapped.__audited_action__ = action  # type: ignore[attr-defined]
        return wrapped

    return decorate
