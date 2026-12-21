"""Text → QEMU qcode sequences for guest keyboard layouts, and key-combo parsing."""

from __future__ import annotations

from dataclasses import dataclass

# A stroke is (modifiers, qcode[, dead]); dead keys are followed by a space to emit the bare glyph.


@dataclass(frozen=True)
class Stroke:
    key: str
    mods: tuple[str, ...] = ()
    dead: bool = False


class KeymapError(ValueError):
    pass


def _base_us() -> dict[str, Stroke]:
    m: dict[str, Stroke] = {}
    for c in "abcdefghijklmnopqrstuvwxyz":
        m[c] = Stroke(c)
        m[c.upper()] = Stroke(c, ("shift",))
    for c in "0123456789":
        m[c] = Stroke(c)
    plain = {"-": "minus", "=": "equal", "[": "bracket_left", "]": "bracket_right", "\\": "backslash",
             ";": "semicolon", "'": "apostrophe", "`": "grave_accent", ",": "comma", ".": "dot", "/": "slash"}
    shifted = {"!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7", "*": "8", "(": "9",
               ")": "0", "_": "minus", "+": "equal", "{": "bracket_left", "}": "bracket_right",
               "|": "backslash", ":": "semicolon", '"': "apostrophe", "~": "grave_accent", "<": "comma",
               ">": "dot", "?": "slash"}
    m.update({c: Stroke(k) for c, k in plain.items()})
    m.update({c: Stroke(k, ("shift",)) for c, k in shifted.items()})
    return m


def _base_de(dead_keys: bool) -> dict[str, Stroke]:
    m: dict[str, Stroke] = {}
    swap = {"y": "z", "z": "y"}
    for c in "abcdefghijklmnopqrstuvwxyz":
        k = swap.get(c, c)
        m[c] = Stroke(k)
        m[c.upper()] = Stroke(k, ("shift",))
    for c in "0123456789":
        m[c] = Stroke(c)
    S, G = ("shift",), ("alt_r",)
    table = {
        "!": ("1", S), '"': ("2", S), "§": ("3", S), "$": ("4", S), "%": ("5", S), "&": ("6", S),
        "/": ("7", S), "(": ("8", S), ")": ("9", S), "=": ("0", S),
        "ß": ("minus", ()), "?": ("minus", S), "\\": ("minus", G),
        "ü": ("bracket_left", ()), "Ü": ("bracket_left", S),
        "+": ("bracket_right", ()), "*": ("bracket_right", S), "~": ("bracket_right", G),
        "ö": ("semicolon", ()), "Ö": ("semicolon", S), "ä": ("apostrophe", ()), "Ä": ("apostrophe", S),
        "#": ("backslash", ()), "'": ("backslash", S),
        ",": ("comma", ()), ";": ("comma", S), ".": ("dot", ()), ":": ("dot", S),
        "-": ("slash", ()), "_": ("slash", S),
        "<": ("less", ()), ">": ("less", S), "|": ("less", G),
        "@": ("q", G), "€": ("e", G), "{": ("7", G), "[": ("8", G), "]": ("9", G), "}": ("0", G),
        "²": ("2", G), "³": ("3", G), "µ": ("m", G), "°": ("grave_accent", S),
    }
    m.update({c: Stroke(k, mods) for c, (k, mods) in table.items()})
    m["^"] = Stroke("grave_accent", (), dead_keys)
    m["´"] = Stroke("equal", (), dead_keys)
    m["`"] = Stroke("equal", S, dead_keys)
    return m


def _common(m: dict[str, Stroke]) -> dict[str, Stroke]:
    m.update({" ": Stroke("spc"), "\n": Stroke("ret"), "\t": Stroke("tab")})
    return m


KEYMAPS: dict[str, dict[str, Stroke]] = {
    "us": _common(_base_us()),
    "de": _common(_base_de(dead_keys=True)),
    "de-nodeadkeys": _common(_base_de(dead_keys=False)),
}
KEYMAP_ALIASES = {"en": "us", "en-us": "us", "de-latin1": "de", "de-latin1-nodeadkeys": "de-nodeadkeys"}


def get_keymap(name: str) -> dict[str, Stroke]:
    key = KEYMAP_ALIASES.get(name.lower(), name.lower())
    if key not in KEYMAPS:
        raise KeymapError(f"unsupported keymap {name!r}; supported: {', '.join(KEYMAPS)}")
    return KEYMAPS[key]


def text_to_strokes(text: str, keymap: str) -> list[Stroke]:
    """Map text to strokes; raises KeymapError listing every unmappable character."""
    km = get_keymap(keymap)
    text = text.replace("\r\n", "\n")
    bad = sorted({c for c in text if c not in km})
    if bad:
        raise KeymapError(
            f"cannot type {''.join(bad)!r} with keymap {keymap!r}; use key() or guest_exec/serial instead")
    return [km[c] for c in text]


# Names accepted in key combos (case-insensitive, '_' and '-' ignored) → qcode.
_KEY_NAMES = {
    "ctrl": "ctrl", "control": "ctrl", "lctrl": "ctrl", "rctrl": "ctrl_r", "controll": "ctrl",
    "ctrll": "ctrl", "ctrlr": "ctrl_r",
    "shift": "shift", "lshift": "shift", "rshift": "shift_r", "shiftl": "shift", "shiftr": "shift_r",
    "alt": "alt", "lalt": "alt", "altl": "alt", "altgr": "alt_r", "ralt": "alt_r", "altr": "alt_r",
    "super": "meta_l", "win": "meta_l", "windows": "meta_l", "meta": "meta_l", "cmd": "meta_l",
    "superl": "meta_l", "superr": "meta_r", "metal": "meta_l", "metar": "meta_r",
    "enter": "ret", "return": "ret", "ret": "ret", "kpenter": "kp_enter",
    "space": "spc", "spc": "spc", "tab": "tab", "esc": "esc", "escape": "esc",
    "backspace": "backspace", "bs": "backspace", "delete": "delete", "del": "delete",
    "insert": "insert", "ins": "insert", "home": "home", "end": "end",
    "pageup": "pgup", "pgup": "pgup", "prior": "pgup", "pagedown": "pgdn", "pgdn": "pgdn", "next": "pgdn",
    "up": "up", "down": "down", "left": "left", "right": "right",
    "capslock": "caps_lock", "numlock": "num_lock", "scrolllock": "scroll_lock",
    "print": "print", "printscreen": "print", "sysrq": "sysrq", "menu": "menu", "pause": "pause",
    "minus": "minus", "equal": "equal", "plus": "equal", "comma": "comma", "period": "dot", "dot": "dot",
    "slash": "slash", "backslash": "backslash", "semicolon": "semicolon", "apostrophe": "apostrophe",
    "grave": "grave_accent", "less": "less",
}
_KEY_NAMES.update({f"f{i}": f"f{i}" for i in range(1, 13)})
MODIFIERS = {"ctrl", "ctrl_r", "shift", "shift_r", "alt", "alt_r", "meta_l", "meta_r"}


def parse_combo(combo: str, keymap: str = "us") -> list[str]:
    """'ctrl+alt+F2' → ['ctrl', 'alt', 'f2'] (qcodes). Single characters map to the key that
    produces them in `keymap` (modifiers needed for the glyph itself are not added)."""
    km = get_keymap(keymap)
    parts = [p for p in combo.strip().split("+")]
    if combo.endswith("++"):  # e.g. "ctrl++"
        parts = parts[:-2] + ["+"]
    keys = []
    for part in parts:
        if not part:
            raise KeymapError(f"bad key combo {combo!r}")
        norm = part.lower().replace("_", "").replace("-", "")
        if norm in _KEY_NAMES:
            keys.append(_KEY_NAMES[norm])
        elif len(part) == 1 and (part.lower() if part.isalpha() else part) in km:
            keys.append(km[part.lower() if part.isalpha() else part].key)
        else:
            raise KeymapError(f"unknown key {part!r} in {combo!r}")
    return keys
