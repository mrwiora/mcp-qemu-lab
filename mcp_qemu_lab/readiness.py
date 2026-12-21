"""Guest readiness levels beyond "agent answers": system up, display-manager greeter, user desktop.

Probed through the guest agent with one shell command; the parsing/classification is pure.
"""

from __future__ import annotations

TARGETS = ("agent", "login", "greeter", "desktop")
DISPLAY_SERVERS = ("Xorg", "X", "Xwayland", "kwin_wayland", "sddm-greeter", "sddm-greeter-qt6", "gnome-shell",
                   "lightdm-gtk-greeter", "weston")

PROBE_CMD = (
    "echo \"SYSTEM=$(systemctl is-system-running 2>/dev/null)\"; "
    "for s in $(loginctl list-sessions --no-legend 2>/dev/null | awk '{print $1}'); do "
    "echo '--'; loginctl show-session \"$s\" -p Class -p Type -p Name -p State -p Active 2>/dev/null; done; "
    f"pgrep -x '{'|'.join(DISPLAY_SERVERS)}' >/dev/null && echo DISPLAY_SERVER=yes; true"
)


def parse_probe(out: str) -> dict:
    """→ {"system": str, "sessions": [{Class, Type, Name, State, Active}], "display_server": bool}"""
    system, sessions, display = "", [], False
    cur: dict | None = None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("SYSTEM="):
            system = line[7:]
        elif line == "--":
            cur = {}
            sessions.append(cur)
        elif line == "DISPLAY_SERVER=yes":
            display = True
        elif "=" in line and cur is not None:
            k, v = line.split("=", 1)
            cur[k] = v
    return {"system": system, "sessions": sessions, "display_server": display}


def classify(probe: dict, user: str | None) -> str:
    """Highest level reached: desktop > greeter > login > agent."""
    graphical = [s for s in probe["sessions"] if s.get("Type") in ("x11", "wayland")]
    if any(s.get("Class") == "user" and (user is None or s.get("Name") == user) and s.get("State") != "closing"
           for s in graphical):
        return "desktop"
    if probe["display_server"] and any(s.get("Class") == "greeter" for s in probe["sessions"]):
        return "greeter"
    if probe["system"] in ("running", "degraded"):
        return "login"
    return "agent"


def reached(level: str, target: str) -> bool:
    # a desktop session implies the greeter stage is over
    return TARGETS.index(level) >= TARGETS.index(target)
