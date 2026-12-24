"""Pure transition checks for harbor_release compatible_rolling branch."""
OLD = "0003_retire_import_test_market"
NEW = "0004_qingluan_v2_foundation"
HEAD_QUERY = "SELECT count(*) AS cnt, max(version_num) AS rev FROM public.alembic_version"
FLAGS = (
    "rest_v2", "mcp", "publisher", "channel", "callback_v2",
    "sms_bridge", "approval", "inline", "parallel", "paid_fallback",
)

def readiness(cnt: int, rev: str, steps_verified: bool, flags: dict[str, bool]) -> str:
    if type(cnt) is not int or cnt != 1 or rev not in (OLD, NEW):
        return "stop"
    if set(flags) != set(FLAGS) or any(v is not False for v in flags.values()):
        return "stop"
    if rev == OLD:
        return "v1_only"
    return "dark" if steps_verified is True else "stop"

def rollback(route: str, old_healthy: bool, drained: bool = False) -> tuple[str, ...]:
    if route not in ("old", "next") or not old_healthy:
        return ("freeze_new_work", "keep_both", "escalate")
    if route == "next":
        return ("verify_old", "restore_upstream", "nginx_test", "reload", "confirm_old_route", "wait_drain")
    if not drained:
        return ("confirm_old_route", "wait_drain")
    return ("confirm_old_route", "verify_no_references", "remove_candidate")

def retry_delay(code: str, attempt: int, jitter_ms: int) -> int | None:
    if not 0 <= jitter_ms <= 100:
        raise ValueError("jitter out of range")
    if code != "55P03" or attempt not in (1, 2, 3, 4):
        return None
    return (250, 500, 1000, 2000)[attempt - 1] + jitter_ms
