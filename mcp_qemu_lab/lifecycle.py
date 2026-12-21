"""When does a VM expire? Pure functions (tested with a fake clock)."""

from __future__ import annotations


def expiry_reason(*, now: float, expires_at: float, persist: bool, last_activity: float, idle_s: float,
                  session_ended_at: float | None, grace_s: float) -> str | None:
    """Reason to destroy the VM now, or None. Persistent VMs only expire at their TTL."""
    if now >= expires_at:
        return "TTL reached"
    if persist:
        return None
    if idle_s > 0 and now - last_activity >= idle_s:
        return f"no tool call for {idle_s / 60:.0f} min (idle timeout; pass persist=true to keep VMs)"
    if session_ended_at is not None and now - session_ended_at >= grace_s:
        return "the MCP session that created it ended (pass persist=true to keep VMs)"
    return None


def idle_expires_in(*, now: float, persist: bool, last_activity: float, idle_s: float) -> float | None:
    """Seconds until the idle timeout fires (None for persistent VMs or a disabled timeout)."""
    if persist or idle_s <= 0:
        return None
    return max(0.0, last_activity + idle_s - now)
