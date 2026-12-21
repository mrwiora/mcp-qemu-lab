"""Builders for QMP `input-send-event` payloads (absolute pointer + keyboard)."""

from __future__ import annotations

ABS_MAX = 32767
BUTTONS = {"left", "middle", "right", "side", "extra"}
WHEEL = {"up": "wheel-up", "down": "wheel-down", "left": "wheel-left", "right": "wheel-right"}


class InputError(ValueError):
    pass


def to_abs(x: float, y: float, width: int, height: int) -> tuple[int, int]:
    """Pixel coordinates in a width×height screenshot → QEMU absolute axes (0..32767)."""
    if width <= 0 or height <= 0:
        raise InputError("unknown screen size; take a screenshot first")
    if not (0 <= x < width and 0 <= y < height):
        raise InputError(f"({x}, {y}) is outside the {width}x{height} screen")
    ax = round(x * ABS_MAX / max(width - 1, 1))
    ay = round(y * ABS_MAX / max(height - 1, 1))
    return ax, ay


def move_events(ax: int, ay: int) -> list[dict]:
    return [
        {"type": "abs", "data": {"axis": "x", "value": ax}},
        {"type": "abs", "data": {"axis": "y", "value": ay}},
    ]


def button_event(button: str, down: bool) -> dict:
    return {"type": "btn", "data": {"down": down, "button": button}}


def check_button(button: str) -> str:
    if button not in BUTTONS:
        raise InputError(f"button must be one of {sorted(BUTTONS)}")
    return button


def wheel_button(direction: str) -> str:
    if direction not in WHEEL:
        raise InputError(f"direction must be one of {sorted(WHEEL)}")
    return WHEEL[direction]


def key_events(qcodes: list[str], down: bool) -> list[dict]:
    """Key down events in order, key up events in reverse order."""
    seq = qcodes if down else list(reversed(qcodes))
    return [{"type": "key", "data": {"down": down, "key": {"type": "qcode", "data": k}}} for k in seq]
