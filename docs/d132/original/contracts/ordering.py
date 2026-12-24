"""D132 canonical lock comparator across Stages 0..6."""
from datetime import date
import unicodedata
import uuid

rows = {
    0: "dispatch_cursor",
    1: "app_budget_active principal policy_active credential app_template_grant app_callback_meta",
    2: "idempotency intent_guard intent_biz_map order_jti",
    3: "order approval leg auto_hold leg_attempt sms_slot leg_target_secret recipient_outcome",
    4: "draft_quota auto_app_day auto_principal_day bucket_backlog target_pacer auto_hold_day_shift",
    5: "v1_save bridged_sms_batches sms_bridge_map callback_task outbox channel_attempt_evidence",
    6: "app_budget_policy credential_policy migration_substeps",
}
positions = {name: (stage, i) for stage, names in rows.items() for i, name in enumerate(names.split(), 1)}

def enc(v):
    if type(v) is int:
        return v.to_bytes(8, "big")
    if isinstance(v, uuid.UUID):
        return v.bytes
    if not isinstance(v, str) or "\x00" in v:
        raise ValueError("invalid lock identifier")
    return unicodedata.normalize("NFC", v).encode("utf-8") + b"\x00"

def key(table: str, ids: tuple, scope: str | None = None, day: date | None = None):
    name = table.removeprefix("public.").removeprefix("notify_")
    if name in ("draft_quota", "bucket_backlog"):
        allowed = ("global", "app", "principal" if name == "draft_quota" else "bucket")
        if len(ids) != 1 or scope not in allowed:
            raise ValueError("invalid quota scope")
        if scope == "global" and ids[0] != "all":
            raise ValueError("global scope requires 'all'")
        if scope == "app":
            ids = (str(int(ids[0])).zfill(20),)
        if scope == "principal":
            ids = (uuid.UUID(str(ids[0])),)
    elif scope is not None:
        raise ValueError("unexpected scope")
    if (name in {"auto_app_day", "auto_principal_day", "auto_hold_day_shift"}) != (type(day) is date):
        raise ValueError("shanghai_date required iff day table")
    scope_rank = {None: 0, "global": 1, "app": 2, "principal": 3, "bucket": 3}[scope]
    return (*positions[name], scope_rank, b"".join(enc(i) for i in ids), day or date.min)

def ordered(requests):
    return sorted(requests, key=lambda r: key(*r))
