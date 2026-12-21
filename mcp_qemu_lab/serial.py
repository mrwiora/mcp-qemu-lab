"""Serial console: QEMU writes every byte to `serial.log` (chardev logfile=); the daemon keeps one
connection to the chardev socket that drains output (no backpressure) and carries writes.

Cursors are byte offsets into the raw log. Text handed to the LLM has ANSI/control sequences removed.
"""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

_JUNK = re.compile(
    rb"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI
    rb"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    rb"|\x1b[()*+][0-9A-Za-z]"  # charset selection
    rb"|\x1b[@-Z\\-_=>78]"  # other 2-byte escapes
    rb"|[\x00-\x08\x0b-\x1f\x7f]"  # control chars except \t \n
)
_PARTIAL_ESC = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*|\][^\x07\x1b]*|[()*+])?$")

SERIAL_KEYS = {
    "enter": "\r", "return": "\r", "tab": "\t", "esc": "\x1b", "escape": "\x1b", "backspace": "\x7f",
    "up": "\x1b[A", "down": "\x1b[B", "right": "\x1b[C", "left": "\x1b[D",
    "home": "\x1b[H", "end": "\x1b[F", "delete": "\x1b[3~", "pageup": "\x1b[5~", "pagedown": "\x1b[6~",
    **{f"f{i}": s for i, s in zip(range(1, 13), ["\x1bOP", "\x1bOQ", "\x1bOR", "\x1bOS", "\x1b[15~",
                                                    "\x1b[17~", "\x1b[18~", "\x1b[19~", "\x1b[20~",
                                                    "\x1b[21~", "\x1b[23~", "\x1b[24~"], strict=True)},
}


def serial_key_bytes(name: str) -> bytes:
    """'ctrl+c' → b'\\x03', 'up' → ESC [ A, 'alt+x' → ESC x."""
    n = name.strip().lower()
    if n.startswith(("ctrl+", "ctrl-", "^")) and len(n.lstrip("^").split("+")[-1].split("-")[-1]) == 1:
        c = n[-1]
        if "a" <= c <= "z" or c in "[\\]^_@":
            return bytes([ord(c.upper()) & 0x1F])
    if n.startswith("alt+") and len(n) == 5:
        return b"\x1b" + n[-1].encode()
    if n in SERIAL_KEYS:
        return SERIAL_KEYS[n].encode()
    raise ValueError(f"unknown serial key {name!r} (examples: ctrl+c, ctrl+d, enter, esc, up, f2)")


def strip(raw: bytes) -> tuple[bytes, list[int], list[int]]:
    """Remove escape/control sequences. Returns (clean, seg_clean_starts, seg_raw_starts)."""
    out = bytearray()
    clean_starts, raw_starts = [], []
    pos = 0
    for m in _JUNK.finditer(raw):
        if m.start() > pos:
            clean_starts.append(len(out))
            raw_starts.append(pos)
            out += raw[pos:m.start()]
        pos = m.end()
    if pos < len(raw):
        clean_starts.append(len(out))
        raw_starts.append(pos)
        out += raw[pos:]
    return bytes(out), clean_starts, raw_starts


def clean_to_raw(offset: int, clean_starts: list[int], raw_starts: list[int]) -> int:
    """Map an end offset in the cleaned text to the raw offset just after that character."""
    if offset <= 0:
        return 0
    i = bisect.bisect_right(clean_starts, offset - 1) - 1
    if i < 0:
        return 0
    return raw_starts[i] + (offset - clean_starts[i])


def safe_end(raw: bytes) -> int:
    """Length of `raw` without a trailing incomplete escape sequence or UTF-8 character."""
    m = _PARTIAL_ESC.search(raw[-64:])
    end = len(raw) - (len(raw[-64:]) - m.start()) if m else len(raw)
    for back in range(1, 4):  # incomplete multi-byte UTF-8 sequence
        if end - back < 0:
            break
        b = raw[end - back]
        if b & 0xC0 == 0xC0:  # lead byte
            need = 2 if b & 0xE0 == 0xC0 else 3 if b & 0xF0 == 0xE0 else 4
            if back < need:
                end -= back
            break
        if b & 0xC0 != 0x80:
            break
    return end


def to_text(clean: bytes) -> str:
    return clean.decode("utf-8", errors="replace")


@dataclass
class ExpectResult:
    matched: bool
    cursor: int  # raw offset after the match (or end of scanned data on timeout)
    match: str = ""
    groups: tuple = ()
    before: str = ""  # cleaned text between start cursor and match start (tail-truncated)
    at_end: bool = False  # match touches the end of the log (may still grow, e.g. r"\d+")
    interrupted: bool = False  # the daemon is shutting down


class SerialLog:
    """Read-only view of the raw serial log file written by QEMU."""

    def __init__(self, path: Path):
        self.path = path

    def size(self) -> int:
        try:
            return self.path.stat().st_size
        except FileNotFoundError:
            return 0

    def read_raw(self, start: int, end: int | None = None) -> bytes:
        try:
            with open(self.path, "rb") as f:
                f.seek(start)
                return f.read(-1 if end is None else max(0, end - start))
        except FileNotFoundError:
            return b""

    def read(self, cursor: int | None, max_bytes: int) -> tuple[str, int, int]:
        """→ (clean text, start offset, next cursor). cursor None = tail of the log."""
        size = self.size()
        start = max(0, size - max_bytes) if cursor is None else min(max(0, cursor), size)
        raw = self.read_raw(start, min(size, start + max_bytes))
        end = safe_end(raw) if start + len(raw) == size else len(raw)
        clean, _, _ = strip(raw[:end])
        return to_text(clean), start, start + end

    def search(self, pattern: re.Pattern[bytes], start: int, before_limit: int = 4000) -> ExpectResult:
        raw = self.read_raw(start)
        end = safe_end(raw)
        raw = raw[:end]
        clean, cs, rs = strip(raw)
        m = pattern.search(clean)
        if not m:
            return ExpectResult(False, start + len(raw))
        before = to_text(clean[:m.start()])[-before_limit:]
        groups = tuple(to_text(g) if g is not None else None for g in m.groups())
        raw_end = start + clean_to_raw(m.end(), cs, rs)
        return ExpectResult(True, raw_end, to_text(m.group(0)), groups, before, m.end() == len(clean))


def compile_expect(regex: str) -> re.Pattern[bytes]:
    try:
        return re.compile(regex.encode("utf-8"), re.MULTILINE)
    except re.error as e:
        raise ValueError(f"invalid regex: {e}") from e


class SerialPort:
    """Single client connection to the QEMU serial chardev socket; drains output, sends input."""

    def __init__(self, socket_path: Path, log: SerialLog):
        self.socket_path = socket_path
        self.log = log
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task | None = None
        self._cond = asyncio.Condition()

    async def connect(self) -> None:
        reader, self._writer = await asyncio.open_unix_connection(str(self.socket_path))
        self._task = asyncio.create_task(self._drain(reader))

    async def _drain(self, reader: asyncio.StreamReader) -> None:
        try:
            while chunk := await reader.read(65536):
                del chunk
                async with self._cond:
                    self._cond.notify_all()
        except (ConnectionError, OSError):
            pass
        finally:
            async with self._cond:
                self._cond.notify_all()

    async def wait_output(self, timeout: float) -> None:
        """Wait until new output arrives (or timeout)."""
        async with self._cond:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._cond.wait(), timeout)

    async def write(self, data: bytes) -> None:
        if not self._writer or self._writer.is_closing():
            raise ConnectionError("serial console is not connected")
        self._writer.write(data)
        await self._writer.drain()

    async def close(self) -> None:
        if self._writer:
            self._writer.close()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(BaseException):
                await self._task
