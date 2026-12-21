"""逐项检查适配后的 D132 数据库合同，冻结的原件始终保留。"""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SQL = ROOT / "backend/migrations/d132"
RAW = ROOT / "docs/d132/original/db"


def test_d132_durable_material_and_terminal_clock() -> None:
    """短信最小材料与原号码同寿命，普通通知在首次结案时开始新时钟。"""
    sql = (SQL / "01_tables.sql").read_text()
    assert len(re.findall("CREATE TABLE public.notify_", sql)) == 33
    assert (SQL / "fk_plan.json").read_bytes() == (RAW / "fk_plan.json").read_bytes()
    assert len(json.loads((SQL / "fk_plan.json").read_text())) == 50
    slot = sql.split("CREATE TABLE public.notify_sms_slot (")[1].split("\n);")[0]
    assert all(
        k in slot
        for k in (
            "phone_enc",
            "phone_hmac",
            "phone_mask",
            "key_version",
            "render_material_enc",
            "material_version",
        )
    )
    assert "template_vars_enc IS NULL" in sql
    assert "template_source_enc" in sql and "terminal_at" in sql
    trigger = (SQL / "02_authority.sql").read_text()
    assert "'template_source_enc','source_version'" in trigger
    lifecycle = (SQL / "05_lifecycle.sql").read_text()
    assert "terminal_at = COALESCE(o.terminal_at, t)" in lifecycle
    assert "o.terminal_at IS NULL" in lifecycle
    assert "o.terminal_at + interval '168 hours'" in lifecycle
    assert "o.otp_expires_at" in lifecycle
    assert "DELETE FROM public.notify_sms_slot" in lifecycle


def test_non_retriable_post_check_requires_known_outcome() -> None:
    """后置校验失败无权启动备用，未知不转安全拒绝。"""
    lifecycle = (SQL / "05_lifecycle.sql").read_text()
    channel = (SQL / "03_channel.sql").read_text()
    assert "('rejected_policy','POST_CHECK_FAILED')" in channel
    assert "('rejected_safe','POST_CHECK_FAILED')" not in channel
    assert "POST_CHECK_FAILED" in lifecycle
    assert "('rejected_policy','POST_CHECK_FAILED')" not in (RAW / "03_channel.sql").read_text()


def test_original_definers_and_controlled_additions() -> None:
    """增量管理入口必须列清职责，保留原二十个函数签名与逐个撤权。"""
    raw = "".join(p.read_text() for p in sorted(RAW.glob("0*.sql")))
    deployed = "".join(p.read_text() for p in sorted(SQL.glob("0*.sql")))

    def definers(sql: str) -> set[str]:
        return {
            f.split("(", 1)[0]
            for f in sql.split("CREATE FUNCTION public.")[1:]
            if "SECURITY DEFINER" in f.split("AS $$")[0]
        }

    assert len(definers(raw)) == 20
    assert definers(deployed) == definers(raw) | {
        "notify_configure",
        "notify_lock_admission",
        "notify_callback_invalidate",
    }
    assert "REVOKE ALL ON FUNCTION public.notify_callback_invalidate() FROM PUBLIC" in deployed
    assert "GRANT EXECUTE ON FUNCTION public.notify_callback_invalidate" not in deployed
    assert "GRANT UPDATE(updated_at) ON public.user_account" not in deployed
    assert "GRANT EXECUTE ON FUNCTION public.notify_configure" in deployed
    assert "GRANT SELECT(step_no,migration_rev,step_name,ddl_sha256)" in deployed
    assert not re.search(r"GRANT .* ON public\.notify_.* TO sms_channel;", deployed)


def test_canonical_lock_ranks_and_two_day_buckets() -> None:
    """跨日按表排序，禁止游标回锁业务表或弱锁升级。"""
    import runpy
    from datetime import date
    from uuid import UUID

    import pytest

    from app.notify.ordering import POSITIONS, Lock, checked, ordered

    original = runpy.run_path(str(ROOT / "docs/d132/original/contracts/ordering.py"))
    assert original["positions"] == POSITIONS
    x = UUID(int=1)
    days = date(2026, 12, 31), date(2027, 1, 1)
    quota = [
        Lock("draft_quota", (identity,), scope)
        for scope, identity in [("global", "all"), ("app", 2), ("app", 10), ("principal", x)]
    ]
    buckets = [
        Lock(name, ids, day=day)
        for name, ids in [("auto_app_day", (2,)), ("auto_principal_day", (2, x))]
        for day in days
    ]
    locks = [
        Lock("principal", (x,)),
        Lock("intent_guard", (2, x, "test")),
        Lock("order", (x,)),
        *quota,
        *buckets,
        Lock("outbox", (x,)),
        Lock("migration_substeps", (1,)),
    ]
    assert list(ordered(reversed(locks))) == locks
    assert all(
        lock.order == original["key"](lock.table, lock.ids, lock.scope, lock.day) for lock in locks
    )
    assert checked([Lock("dispatch_cursor", ("channel",)), Lock("outbox", (x,))])
    with pytest.raises(ValueError, match="dispatcher"):
        ordered([Lock("dispatch_cursor", ("channel",)), Lock("principal", (x,))])
    with pytest.raises(ValueError, match="upgrade"):
        checked([Lock("leg", (x,), exclusive=False), Lock("leg", (x,))])
    for a, b in zip(locks, locks[1:], strict=False):
        with pytest.raises(ValueError, match="inversion"):
            checked([b, a])
    for lock in [
        Lock("order", ()),
        Lock("leg", (True,)),
        Lock("draft_quota", ("bad",), "global"),
        Lock("target_pacer", ("abc",), "app"),
        Lock("auto_app_day", (2,)),
        Lock("order", (x,), day=days[0]),
        Lock("bucket_backlog", (2,), "principal"),
        Lock("draft_quota", (-1,), "app"),
        Lock("order", ("\x00",)),
        Lock("other", (1,)),
    ]:
        with pytest.raises(ValueError):
            ordered([lock])
