"""D132 Pacing & Backlog Admission Model (P2-1 calibrated: one-time recovery bias + channel slot)."""

CHANNEL_SLOT_MS = {
    "wecom_app": 1500,
    "webhook": 2500,
    "wecom_bot": 3334,
    "email": 13334,  # 10s max SMTP deadline + 3.334s cooldown
}
SUPERVISOR_RECOVERY_BIAS_MS = 12000  # One-time 2s close + 5s SIGKILL + 5s probe when active task in flight

def due(now: int, recent: list[int], cooldown: int, active: bool) -> int | None:
    if active:
        return None
    if any(t > now for t in recent):
        return None
    window = [t for t in recent if now - 60000 < t <= now]
    return max(now, cooldown, min(window) + 60000 if len(window) >= 18 else now)

def position(
    now: int,
    cooldown: int,
    shared_busy_until: int,
    q_before: int,
    delta: int,
    lane: str,
    streak: int,
    channel: str = "wecom_bot",
) -> tuple[int, int, int]:
    if shared_busy_until is None or not 0 <= streak <= 4 or q_before + delta < 0:
        raise ValueError("invalid backlog state")
    slot = CHANNEL_SLOT_MS[channel]
    q_after = q_before + delta
    base = max(now, cooldown, shared_busy_until)
    ahead = max(q_after - 1, 0)
    recovery_bias = SUPERVISOR_RECOVERY_BIAS_MS if (ahead > 0 or shared_busy_until > now) else 0
    interleave = (4 - streak) + 4 * ahead if lane == "bulk" else (ahead // 4)
    return q_after, base + q_after * slot, base + recovery_bias + (ahead + interleave) * slot

def pick(streak: int, rt: bool, bulk: bool) -> tuple[str | None, int]:
    if not 0 <= streak <= 4:
        raise ValueError("invalid streak")
    if bulk and (not rt or streak == 4):
        return "B", 0
    if rt:
        return "R", min(4, streak + 1)
    return None, streak

def pressure(usage: int, rows: int, callbacks: int, method: str) -> str:
    if method == "diagnose":
        return "bounded-read"
    if usage >= 80 and method == "publish":
        return "hold"
    if (usage >= 65 or rows >= 5000 or callbacks >= 200) and method in ("preview", "send"):
        return "reject"
    return "allow"
