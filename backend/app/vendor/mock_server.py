"""智慧信息厂商的确定性内存模拟器，仅供开发和自动化测试。"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime
from threading import RLock
from time import monotonic
from typing import Literal, NotRequired, TypedDict

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.vendor.mock_catalog import (
    CatalogError,
    CatalogSnapshot,
    MockCatalogStore,
    catalog_from_env,
)

LOGGER = logging.getLogger(__name__)
_CATALOG_PUBLIC_ERROR = "Mock 目录无效"
PHONE_PATTERN = re.compile(r"^1\d{10}$")
FAILED_REPORT_PREFIX = "1990000"
NO_REPORT_PREFIX = "1991000"
DEFAULT_BALANCE = 5000


# 厂商请求体与测试注入记录是未受信 JSON 对象：字段逐项 isinstance 收窄，保持原样透传。
type JsonObject = dict[str, object]


class VendorEnvelope[DataT](TypedDict):
    """docs/vendor-api.md 统一响应包络。"""

    code: int
    msg: str | None
    data: DataT


class SendCall(TypedDict):
    """mock 记录的 Send 受理项；对外状态只回显打码号码。"""

    taskId: str
    customId: str
    mobile: str
    content: str


class VendorReport(TypedDict):
    """GetReport data 项。"""

    taskId: str
    customId: str
    phone: str
    reportStatus: int
    reportDescription: str
    reportTime: str


class ReviewState(TypedDict):
    """GetTemplateState / GetSignState data 项。"""

    id: int
    checkType: int
    checkRemark: str | None


class CallbackRecord(TypedDict):
    raw_body: str
    signature: str | None
    timestamp: str | None
    notify: NotRequired[dict[str, str]]


class MockCatalogState(TypedDict):
    persistent: bool
    status: str
    error: str | None
    template_sequence: int
    sign_sequence: int
    template_count: int
    sign_count: int


class MockPublicState(TypedDict):
    next_send_code: int | None
    next_send_times: int
    latency_ms: int
    send_latency_ms: int
    balance: int
    pending_reports: int
    pending_replies: int
    send_calls: list[SendCall]
    template_contents: list[str]
    catalog: MockCatalogState
    callback_failures: int
    callback_status: int
    callback_count: int


def _envelope[DataT](
    data: DataT, *, code: int = 0, msg: str | None = None
) -> VendorEnvelope[DataT]:
    return {"code": code, "msg": msg, "data": data}


def _mask_phone(phone: str) -> str:
    return f"{phone[:3]}****{phone[-4:]}"


def _vendor_time() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


type ReviewKind = Literal["template", "sign"]


class MockReview(BaseModel):
    """只允许覆盖已绑定编号的审核状态，拒绝任意备注。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    kind: ReviewKind
    id: int = Field(ge=1)
    check_type: int = Field(alias="checkType", ge=0, le=2)


class MockControl(BaseModel):
    """测试控制面允许的确定性注入项。"""

    model_config = ConfigDict(extra="forbid")

    next_send_code: int | None = None
    times: int | None = None
    clear_send_error: bool = False
    latency_ms: int | None = None
    send_latency_ms: int | None = None
    balance: int | None = None
    requeue_reports: bool = False
    enqueue_report: JsonObject | None = None
    enqueue_reply: JsonObject | None = None
    callback_failures: int | None = None
    callback_status: int | None = None
    clear_callbacks: bool = False
    retain_callback_count: int | None = None
    reset: bool = False
    reset_catalog: bool = False
    review: MockReview | None = None


class MockState:
    """单进程 mock 状态；目录序列可持久化，正文和报文只留在内存。"""

    def __init__(self, catalog: MockCatalogStore | None = None) -> None:
        self.lock = RLock()
        self.catalog = catalog or catalog_from_env()
        self.catalog_status = "missing"
        self.catalog_error = ""
        self.template_ids: dict[int, int] = {}
        self.sign_ids: dict[int, int] = {}
        self.template_contents: dict[int, str] = {}
        self.sign_contents: dict[int, str] = {}
        self.template_sequence = 0
        self.sign_sequence = 0
        self._reset_volatile_unlocked()
        try:
            loaded = self.catalog.load()
        except CatalogError as error:
            self._reject_catalog(error)
            return
        self.catalog_status = loaded.status
        self.template_sequence = loaded.snapshot.template_sequence
        self.sign_sequence = loaded.snapshot.sign_sequence
        self.template_ids = dict(loaded.snapshot.templates)
        self.sign_ids = dict(loaded.snapshot.signs)

    def _reset_volatile_unlocked(self) -> None:
        self.reviews: dict[tuple[ReviewKind, int], int] = {}
        self.next_send_code: int | None = None
        self.next_send_times = 0
        self.latency_ms = 0
        self.send_latency_ms = 0
        self.balance = DEFAULT_BALANCE
        self.task_sequence = 0
        self.send_calls: list[SendCall] = []
        # 报告队列混合生成报告与测试注入的任意报文；"_available_at" 为内部字段，拉取时剥离。
        self.pending_reports: list[JsonObject] = []
        self.consumed_reports: list[JsonObject] = []
        self.pending_replies: list[JsonObject] = []
        self.template_contents = {}
        self.sign_contents = {}
        self.callback_failures = 0
        self.callback_status = 500
        self.callbacks: list[CallbackRecord] = []

    def set_review(self, review: MockReview) -> None:
        """按类型和编号独立注入，默认通过时移除覆盖，不改持久目录。"""
        with self.lock:
            entries = self.template_ids if review.kind == "template" else self.sign_ids
            if review.id not in entries:
                raise HTTPException(status_code=404, detail="unknown review id")
            key = (review.kind, review.id)
            if review.check_type == 1:
                self.reviews.pop(key, None)
            else:
                self.reviews[key] = review.check_type

    def review_state(self, kind: ReviewKind, item_id: int) -> ReviewState:
        """在查询批次所持锁内生成审核结果。"""
        code = self.reviews.get((kind, item_id), 1)
        return {
            "id": item_id,
            "checkType": code,
            "checkRemark": "模拟审核未通过" if code == 2 else None,
        }

    def reset(self) -> None:
        """日常故障注入：清空易失队列，保留已持久的模板/签名编号。"""

        with self.lock:
            self._reset_volatile_unlocked()

    def reset_catalog_state(self) -> None:
        """显式清空目录。只能与数据库成对重置一起使用。"""

        with self.lock:
            if self.catalog_status == "invalid":
                raise CatalogError(_CATALOG_PUBLIC_ERROR)
            self._reset_volatile_unlocked()
            self.template_ids = {}
            self.sign_ids = {}
            self.template_sequence = 0
            self.sign_sequence = 0
            self.catalog.save(CatalogSnapshot.empty())
            self.catalog_status = "ok"
            self.catalog_error = ""

    def _allocate(self, kind: str, content: str) -> int | None:
        """先原子保存新序列，再把编号交给调用方。失败不消耗已返回的编号。"""

        if self.catalog_status == "invalid":
            return None
        if kind == "template":
            next_id = self.template_sequence + 1
            templates = dict(self.template_ids)
            templates[next_id] = 1
            signs = dict(self.sign_ids)
            snapshot = CatalogSnapshot(next_id, self.sign_sequence, templates, signs)
        else:
            next_id = self.sign_sequence + 1
            signs = dict(self.sign_ids)
            signs[next_id] = 1
            templates = dict(self.template_ids)
            snapshot = CatalogSnapshot(self.template_sequence, next_id, templates, signs)
        try:
            self.catalog.save(snapshot)
        except CatalogError as error:
            self._reject_catalog(error)
            return None
        self.template_sequence = snapshot.template_sequence
        self.sign_sequence = snapshot.sign_sequence
        self.template_ids = templates
        self.sign_ids = signs
        self.catalog_status = "ok"
        if kind == "template":
            self.template_contents[next_id] = content
        else:
            self.sign_contents[next_id] = content
        return next_id

    def _reject_catalog(self, error: CatalogError) -> None:
        """目录失败原因只写服务端日志，控制面响应使用固定文案。"""

        LOGGER.warning("mock catalog rejected reason=%s", error)
        self.catalog_status = "invalid"
        self.catalog_error = _CATALOG_PUBLIC_ERROR


STATE = MockState()
app = FastAPI(title="智慧信息厂商 Mock", version="1.0.0")


@app.get("/livez")
async def livez() -> dict[str, str]:
    return {"status": "alive"}


async def _apply_latency(*, send: bool = False) -> None:
    with STATE.lock:
        latency_ms = STATE.latency_ms + (STATE.send_latency_ms if send else 0)
    if latency_ms:
        await asyncio.sleep(latency_ms / 1000)


def _validate_phone_record(record: JsonObject, kind: str) -> JsonObject:
    phone = record.get("phone")
    if not isinstance(phone, str) or PHONE_PATTERN.fullmatch(phone) is None:
        raise HTTPException(status_code=422, detail=f"{kind}.phone must match ^1\\d{{10}}$")
    return dict(record)


async def _complete_send(payload: JsonObject) -> VendorEnvelope[str | None]:
    """完成一次 Send：延迟后记账。客户端超时不得取消厂商侧受理。"""

    await _apply_latency(send=True)
    with STATE.lock:
        if STATE.next_send_code is not None and STATE.next_send_times > 0:
            code = STATE.next_send_code
            STATE.next_send_times -= 1
            if STATE.next_send_times == 0:
                STATE.next_send_code = None
            return _envelope(None, code=code, msg=f"mock injected error {code}")

        mobile = payload.get("mobile")
        content = payload.get("content")
        if not isinstance(mobile, str) or not isinstance(content, str):
            return _envelope(None, code=5000, msg="missing mobile/content")
        phones = mobile.split(",")
        if any(PHONE_PATTERN.fullmatch(phone) is None for phone in phones):
            return _envelope(None, code=1001, msg="invalid mobile")

        STATE.task_sequence += 1
        task_id = str(STATE.task_sequence)
        custom_id = str(payload.get("customId") or "")
        STATE.send_calls.append(
            {
                "taskId": task_id,
                "customId": custom_id,
                "mobile": mobile,
                "content": content,
            }
        )
        available_at = monotonic() + 2.0
        for phone in phones:
            if phone.startswith(NO_REPORT_PREFIX):
                continue
            failed = phone.startswith(FAILED_REPORT_PREFIX)
            report: VendorReport = {
                "taskId": task_id,
                "customId": custom_id,
                "phone": phone,
                "reportStatus": 2 if failed else 1,
                "reportDescription": "MOCK_FAILED" if failed else "DELIVRD",
                "reportTime": _vendor_time(),
            }
            STATE.pending_reports.append({**report, "_available_at": available_at})
        return _envelope(task_id)


def _report_available_at(item: JsonObject) -> float:
    available_at = item["_available_at"]
    return available_at if isinstance(available_at, float) else 0.0


@app.post("/Sms/Api/Send", response_model=None)
async def send(payload: JsonObject) -> VendorEnvelope[str | None]:
    """记录下发并为非永不报告号码创建延迟 2 秒的报告。"""

    return await asyncio.shield(_complete_send(payload))


@app.post("/Sms/Api/GetReport", response_model=None)
async def get_report(_: JsonObject) -> VendorEnvelope[list[JsonObject]]:
    """只返回已到生成时间的报告，并在返回时消费。"""

    await _apply_latency()
    now = monotonic()
    with STATE.lock:
        ready = [item for item in STATE.pending_reports if _report_available_at(item) <= now]
        STATE.pending_reports = [
            item for item in STATE.pending_reports if _report_available_at(item) > now
        ]
        STATE.consumed_reports.extend(ready)
        data = [
            {key: value for key, value in item.items() if not key.startswith("_")} for item in ready
        ]
    return _envelope(data)


@app.post("/Sms/Api/GetReply", response_model=None)
async def get_reply(_: JsonObject) -> VendorEnvelope[list[JsonObject]]:
    """拉走并消费全部已注入的上行回复。"""

    await _apply_latency()
    with STATE.lock:
        data = STATE.pending_replies
        STATE.pending_replies = []
    return _envelope(data)


@app.post("/Sms/Api/GetBalance", response_model=None)
async def get_balance(_: JsonObject) -> VendorEnvelope[int]:
    await _apply_latency()
    with STATE.lock:
        return _envelope(STATE.balance)


@app.post("/Sms/Api/BindTemplate", response_model=None)
async def bind_template(payload: JsonObject) -> VendorEnvelope[int | None]:
    await _apply_latency()
    content = payload.get("templateContent")
    if not isinstance(content, str) or not content:
        return _envelope(None, code=5000, msg="missing templateContent")
    with STATE.lock:
        template_id = STATE._allocate("template", content)
    if template_id is None:
        return _envelope(None, code=5000, msg="mock catalog invalid")
    return _envelope(template_id)


@app.post("/Sms/Api/GetTemplateState", response_model=None)
async def get_template_state(payload: JsonObject) -> VendorEnvelope[list[ReviewState] | None]:
    await _apply_latency()
    ids = payload.get("templateIds")
    if not isinstance(ids, list):
        return _envelope(None, code=5000, msg="missing templateIds")
    with STATE.lock:
        data: list[ReviewState] = [
            STATE.review_state("template", item) for item in ids if item in STATE.template_ids
        ]
    return _envelope(data)


@app.post("/Sms/Api/BindSign", response_model=None)
async def bind_sign(payload: JsonObject) -> VendorEnvelope[int | None]:
    await _apply_latency()
    name = payload.get("signName")
    if not isinstance(name, str) or not name:
        return _envelope(None, code=5000, msg="missing signName")
    with STATE.lock:
        sign_id = STATE._allocate("sign", name)
    if sign_id is None:
        return _envelope(None, code=5000, msg="mock catalog invalid")
    return _envelope(sign_id)


@app.post("/Sms/Api/GetSignState", response_model=None)
async def get_sign_state(payload: JsonObject) -> VendorEnvelope[list[ReviewState] | None]:
    await _apply_latency()
    ids = payload.get("signIds")
    if not isinstance(ids, list):
        return _envelope(None, code=5000, msg="missing signIds")
    with STATE.lock:
        data: list[ReviewState] = [
            STATE.review_state("sign", item) for item in ids if item in STATE.sign_ids
        ]
    return _envelope(data)


@app.post("/_mock/state", response_model=None)
async def configure_mock(control: MockControl) -> MockPublicState:
    """应用测试注入；手机号仅可进入进程内队列，不在响应中回显。"""

    if control.review is not None:
        if control.model_fields_set != {"review"}:
            raise HTTPException(status_code=422, detail="review must be sent alone")
        STATE.set_review(control.review)
        return _public_state()
    if control.reset_catalog:
        try:
            STATE.reset_catalog_state()
        except CatalogError as error:
            LOGGER.warning("mock catalog rejected reason=%s", error)
            raise HTTPException(status_code=409, detail=_CATALOG_PUBLIC_ERROR) from None
    if control.reset:
        STATE.reset()
    with STATE.lock:
        if control.clear_send_error and control.next_send_code is not None:
            raise HTTPException(
                status_code=422,
                detail="clear_send_error conflicts with next_send_code",
            )
        if control.clear_send_error:
            STATE.next_send_code = None
            STATE.next_send_times = 0
        elif control.next_send_code is not None:
            STATE.next_send_code = control.next_send_code
            STATE.next_send_times = control.times if control.times is not None else 1
        elif control.times is not None:
            raise HTTPException(status_code=422, detail="times requires next_send_code")
        if control.latency_ms is not None:
            if control.latency_ms < 0:
                raise HTTPException(status_code=422, detail="latency_ms must be non-negative")
            STATE.latency_ms = control.latency_ms
        if control.send_latency_ms is not None:
            if not 0 <= control.send_latency_ms <= 60_000:
                raise HTTPException(status_code=422, detail="send_latency_ms out of range")
            STATE.send_latency_ms = control.send_latency_ms
        if control.balance is not None:
            STATE.balance = control.balance
        if control.requeue_reports:
            STATE.pending_reports.extend(dict(item) for item in STATE.consumed_reports)
        if control.enqueue_report is not None:
            report = _validate_phone_record(control.enqueue_report, "enqueue_report")
            report.setdefault("reportDescription", "INJECTED")
            report.setdefault("reportTime", _vendor_time())
            report["_available_at"] = 0.0
            STATE.pending_reports.append(report)
        if control.enqueue_reply is not None:
            reply = _validate_phone_record(control.enqueue_reply, "enqueue_reply")
            reply.setdefault("extCode", "")
            reply.setdefault("replyTime", _vendor_time())
            STATE.pending_replies.append(reply)
        if control.callback_failures is not None:
            if control.callback_failures < 0:
                raise HTTPException(
                    status_code=422,
                    detail="callback_failures must be non-negative",
                )
            STATE.callback_failures = control.callback_failures
        if control.callback_status is not None:
            if not 400 <= control.callback_status <= 599:
                raise HTTPException(status_code=422, detail="callback_status must be 4xx/5xx")
            STATE.callback_status = control.callback_status
        if control.clear_callbacks:
            STATE.callbacks.clear()
        if control.retain_callback_count is not None:
            if not 0 <= control.retain_callback_count <= len(STATE.callbacks):
                raise HTTPException(
                    status_code=422,
                    detail="retain_callback_count exceeds callback history",
                )
            del STATE.callbacks[control.retain_callback_count :]
    return _public_state()


def _public_state() -> MockPublicState:
    with STATE.lock:
        send_calls = [
            item | {"mobile": ",".join(_mask_phone(phone) for phone in item["mobile"].split(","))}
            for item in STATE.send_calls
        ]
        return {
            "next_send_code": STATE.next_send_code,
            "next_send_times": STATE.next_send_times,
            "latency_ms": STATE.latency_ms,
            "send_latency_ms": STATE.send_latency_ms,
            "balance": STATE.balance,
            "pending_reports": len(STATE.pending_reports),
            "pending_replies": len(STATE.pending_replies),
            "send_calls": send_calls,
            "template_contents": list(STATE.template_contents.values()),
            "catalog": {
                "persistent": bool(getattr(STATE.catalog, "persistent", False)),
                "status": STATE.catalog_status,
                "error": STATE.catalog_error or None,
                "template_sequence": STATE.template_sequence,
                "sign_sequence": STATE.sign_sequence,
                "template_count": len(STATE.template_ids),
                "sign_count": len(STATE.sign_ids),
            },
            "callback_failures": STATE.callback_failures,
            "callback_status": STATE.callback_status,
            "callback_count": len(STATE.callbacks),
        }


@app.get("/_mock/state", response_model=None)
async def read_mock_state() -> MockPublicState:
    return _public_state()


@app.post("/_mock/callback")
async def callback_sink(request: Request) -> Response:
    """保存回调原始字节和签名头，并按配置确定性返回失败。"""

    raw_body = await request.body()
    with STATE.lock:
        record: CallbackRecord = {
            "raw_body": raw_body.decode("utf-8", errors="replace"),
            "signature": request.headers.get("X-Sms-Signature"),
            "timestamp": request.headers.get("X-Sms-Timestamp"),
        }
        fields = ("X-Notify-Task", "X-Notify-Config", "X-Notify-Key", "X-Notify-Signature")
        if any(name in request.headers for name in fields):
            record["notify"] = {name: request.headers.get(name, "") for name in fields}
        STATE.callbacks.append(record)
        if STATE.callback_failures > 0:
            STATE.callback_failures -= 1
            return Response(status_code=STATE.callback_status)
    return Response(status_code=200)


@app.get("/_mock/callbacks", response_model=None)
async def read_callbacks() -> list[CallbackRecord]:
    with STATE.lock:
        return [item.copy() for item in STATE.callbacks]


@app.delete("/_mock/callbacks")
async def clear_callbacks() -> dict[str, str]:
    with STATE.lock:
        STATE.callbacks.clear()
    return {"status": "ok"}
