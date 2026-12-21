"""One running VM: process lifecycle, QMP, serial console, screen/input, snapshots, guest agent."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from . import input as inp
from .keymaps import parse_combo, text_to_strokes
from .qemu import VMSpec, build_cmdline, passt_cmdline, swtpm_cmdline
from .qga import GuestAgent, GuestAgentError
from .qmp import QMPClient, QMPError
from .screen import changed_rows, parse_ppm, png_size
from .serial import ExpectResult, SerialLog, SerialPort, compile_expect, serial_key_bytes
from .store import Store, kill_matching, process_matches, read_pid

log = logging.getLogger(__name__)

KEY_DELAY = 0.012
SNAPSHOT_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class VMError(Exception):
    pass


async def run_tool(*argv: str) -> str:
    proc = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    out, _ = await proc.communicate()
    if proc.returncode:
        raise VMError(f"{argv[0]} failed: {out.decode(errors='replace').strip()}")
    return out.decode(errors="replace")


class VM:
    def __init__(self, meta: dict, store: Store):
        self.meta = meta
        self.store = store
        self.spec = VMSpec.from_dict(meta["spec"])
        self.dir = Path(self.spec.dir)
        self.serial_log = SerialLog(self.dir / "serial.log")
        self.serial: SerialPort | None = None
        self.qmp: QMPClient | None = None
        self.qga = GuestAgent(self.dir / "qga.sock")
        self.op_lock = asyncio.Lock()  # power / snapshot / destroy
        self.input_lock = asyncio.Lock()
        self.qga_lock = asyncio.Lock()
        self.serial_lock = asyncio.Lock()
        self.events: deque[dict] = deque(maxlen=20)
        self.screen_size: tuple[int, int] | None = tuple(meta["screen_size"]) if meta.get("screen_size") else None
        self.expect_pos = 0
        self.destroyed = False
        self._proc: subprocess.Popen | None = None
        self._dump_seq = 0

    # ---- identity -------------------------------------------------------------------------
    @property
    def id(self) -> str:
        return self.meta["id"]

    @property
    def name(self) -> str:
        return self.meta["name"]

    @property
    def tenant(self) -> str:
        return self.meta["tenant"]

    @property
    def marker(self) -> str:
        return f"qemu-lab-{self.id}"

    def save_meta(self) -> None:
        self.store.save_meta(self.id, self.meta)

    # ---- lifecycle ------------------------------------------------------------------------
    async def prepare_disks(self, backing: Path | None, ovmf_vars: Path | None, blank_size: str = "1G",
                            disk_gb: int = 0) -> None:
        """Create the CoW overlay (virtual size ≥ disk_gb, so guests can grow into it) and the VARS copy."""
        s = self.spec
        if backing:
            info = json.loads(await run_tool("qemu-img", "info", "-U", "--output=json", str(backing)))
            size = max(int(info["virtual-size"]), disk_gb * 2**30)
            await run_tool("qemu-img", "create", "-q", "-f", "qcow2", "-b", str(backing), "-F", "qcow2",
                           str(s.disk), str(size))
        else:
            await run_tool("qemu-img", "create", "-q", "-f", "qcow2", str(s.disk), blank_size)
        if s.firmware == "uefi":
            await run_tool("qemu-img", "convert", "-q", "-f", "raw", "-O", "qcow2", str(ovmf_vars),
                           str(s.vars_file))

    async def _spawn(self, argv: list[str], logname: str) -> subprocess.Popen:
        """Start a helper in its own session. Plain Popen on purpose: asyncio subprocess transports
        kill their child when the event loop closes, but VMs must outlive the daemon."""
        with open(self.dir / logname, "ab") as logf:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
                                    start_new_session=True, cwd=self.dir)
        threading.Thread(target=proc.wait, daemon=True).start()  # reap when it exits
        return proc

    async def _wait_socket(self, path: Path, proc: subprocess.Popen, what: str, timeout=20.0):
        deadline = time.monotonic() + timeout
        while not path.exists():
            if proc.poll() is not None or time.monotonic() > deadline:
                raise VMError(f"{what} failed to start: {self.log_tail('qemu.log' if what == 'qemu' else what + '.log')}")
            await asyncio.sleep(0.05)

    async def start(self) -> None:
        """Launch helpers and QEMU (paused), connect QMP + serial, then let the guest run."""
        s = self.spec
        if s.tpm:
            tpm_dir = self.dir / "tpm"
            tpm_dir.mkdir(mode=0o700, exist_ok=True)
            proc = await self._spawn(swtpm_cmdline(s), "swtpm-stdout.log")
            self.meta["swtpm_pid"] = proc.pid
            await self._wait_socket(s.path("swtpm.sock"), proc, "swtpm")
        if s.network != "none" and s.net_backend == "passt":
            proc = await self._spawn(passt_cmdline(s), "passt.log")
            self.meta["passt_pid"] = proc.pid
            await self._wait_socket(s.path("passt.sock"), proc, "passt")
        argv = build_cmdline(s)
        (self.dir / "cmdline").write_text(" ".join(argv) + "\n")
        self._proc = await self._spawn(argv, "qemu.log")
        self.meta["qemu_pid"] = self._proc.pid
        self.save_meta()
        await self._wait_socket(s.path("qmp.sock"), self._proc, "qemu")
        await self._wait_socket(s.path("serial.sock"), self._proc, "qemu")
        await self.attach()
        await self.qmp.execute("cont")

    async def attach(self) -> None:
        """Connect to an existing QEMU's QMP and serial sockets (also used after daemon restart)."""
        self.qmp = QMPClient(self.dir / "qmp.sock", self._on_event)
        await self.qmp.connect()
        self.serial = SerialPort(self.dir / "serial.sock", self.serial_log)
        await self.serial.connect()
        self.expect_pos = self.meta.get("expect_pos", 0)

    def _on_event(self, evt: dict) -> None:
        name = evt["event"]
        if name in ("SHUTDOWN", "RESET", "STOP", "RESUME", "GUEST_PANICKED", "POWERDOWN", "SUSPEND", "WAKEUP"):
            ts = evt.get("timestamp", {})
            self.events.append({"event": name, "time": ts.get("seconds"), "data": evt.get("data", {})})
        if name == "RESUME":
            self.meta["powered_off"] = False

    def qemu_alive(self) -> bool:
        pid = self.meta.get("qemu_pid") or read_pid(self.dir / "qemu.pid")
        return process_matches(pid, self.marker)

    def log_tail(self, name: str, n: int = 2000) -> str:
        try:
            return (self.dir / name).read_bytes()[-n:].decode(errors="replace").strip()
        except OSError:
            return ""

    async def shutdown_process(self, timeout: float = 5.0) -> None:
        """Stop QEMU and helper processes (graceful `quit`, then SIGTERM/SIGKILL)."""
        if self.qmp and not self.qmp.closed.is_set():
            with contextlib.suppress(Exception):
                await self.qmp.execute("quit", timeout=2)
        pid = self.meta.get("qemu_pid")
        deadline = time.monotonic() + timeout
        while self.qemu_alive() and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        if self.qemu_alive():
            kill_matching(pid, self.marker, signal.SIGTERM)
            await asyncio.sleep(1)
            kill_matching(pid, self.marker, signal.SIGKILL)
        for key in ("swtpm_pid", "passt_pid"):
            kill_matching(self.meta.get(key), str(self.dir), signal.SIGKILL)
        if self.qmp:
            await self.qmp.close()
        if self.serial:
            await self.serial.close()

    async def destroy(self) -> None:
        async with self.op_lock:
            self.destroyed = True
            await self.shutdown_process()
            self.store.remove(self.id)

    # ---- status ---------------------------------------------------------------------------
    def require_running(self) -> QMPClient:
        if self.destroyed:
            raise VMError("VM was destroyed")
        if not self.qmp or self.qmp.closed.is_set():
            raise VMError(f"QEMU is not running (exited). qemu.log: {self.log_tail('qemu.log', 600)}")
        return self.qmp

    async def status(self) -> str:
        if not self.qmp or self.qmp.closed.is_set():
            return "exited"
        try:
            st = (await self.qmp.execute("query-status", timeout=5))["status"]
        except (QMPError, ConnectionError, TimeoutError):
            return "unknown"
        if self.meta.get("powered_off") and st != "running":
            return "off"
        return st

    # ---- power ----------------------------------------------------------------------------
    async def power(self, action: str) -> str:
        qmp = self.require_running()
        async with self.op_lock:
            if action == "reset":
                await qmp.execute("system_reset")
                if (await qmp.execute("query-status"))["status"] != "running":
                    await qmp.execute("cont")
                self.meta["powered_off"] = False
            elif action == "powerdown":
                await qmp.execute("system_powerdown")
            elif action == "poweroff":
                await qmp.execute("stop")
                self.meta["powered_off"] = True
            elif action == "start":
                st = (await qmp.execute("query-status"))["status"]
                if st == "running":
                    return "running"
                if self.meta.get("powered_off") or st in ("shutdown", "guest-panicked"):
                    await qmp.execute("system_reset")
                await qmp.execute("cont")
                self.meta["powered_off"] = False
            elif action == "pause":
                await qmp.execute("stop")
            elif action == "resume":
                await qmp.execute("cont")
            else:
                raise VMError("action must be one of reset, powerdown, poweroff, start, pause, resume")
            self.save_meta()
        await asyncio.sleep(0.1)
        return await self.status()

    # ---- screen ---------------------------------------------------------------------------
    async def _dump(self, fmt: str) -> bytes:
        qmp = self.require_running()
        self._dump_seq += 1
        path = self.dir / f"screen-{self._dump_seq}.{fmt}"
        try:
            await qmp.execute("screendump", filename=str(path), format=fmt, timeout=30)
            return await asyncio.to_thread(path.read_bytes)
        finally:
            with contextlib.suppress(OSError):
                path.unlink()

    async def screenshot(self) -> tuple[bytes, int, int]:
        png = await self._dump("png")
        w, h = png_size(png)
        self.screen_size = (w, h)
        self.meta["screen_size"] = [w, h]
        return png, w, h

    async def _frame(self) -> tuple[int, int, bytes]:
        return await asyncio.to_thread(parse_ppm, await self._dump("ppm"))

    async def wait_screen_stable(self, timeout: float, stable_s: float = 1.5, threshold: float = 0.02):
        """Poll frames until less than `threshold` of rows change for `stable_s` seconds."""
        deadline = time.monotonic() + timeout
        prev = await self._frame()
        since = time.monotonic()
        while time.monotonic() < deadline:
            await asyncio.sleep(0.3)
            cur = await self._frame()
            if await asyncio.to_thread(changed_rows, prev, cur) > threshold:
                since = time.monotonic()
            prev = cur
            if time.monotonic() - since >= stable_s:
                return True, time.monotonic() - (deadline - timeout)
        return False, timeout

    # ---- pointer --------------------------------------------------------------------------
    async def _size(self) -> tuple[int, int]:
        if not self.screen_size:
            w, h, _ = await self._frame()
            self.screen_size = (w, h)
        return self.screen_size

    async def _send(self, events: list[dict]) -> None:
        await self.require_running().execute("input-send-event", events=events)

    async def _move(self, x: float, y: float) -> None:
        w, h = await self._size()
        await self._send(inp.move_events(*inp.to_abs(x, y, w, h)))

    async def mouse_move(self, x: float, y: float) -> None:
        async with self.input_lock:
            await self._move(x, y)

    async def click(self, x: float, y: float, button: str = "left", count: int = 1, hold_ms: int = 0) -> None:
        inp.check_button(button)
        if not 1 <= count <= 3:
            raise VMError("count must be 1..3")
        async with self.input_lock:
            await self._move(x, y)
            await asyncio.sleep(0.03)
            for _ in range(count):
                await self._send([inp.button_event(button, True)])
                await asyncio.sleep(max(hold_ms / 1000, 0.04))
                await self._send([inp.button_event(button, False)])
                await asyncio.sleep(0.06)

    async def mouse_button(self, x: float | None, y: float | None, button: str, down: bool) -> None:
        inp.check_button(button)
        async with self.input_lock:
            if x is not None and y is not None:
                await self._move(x, y)
            await self._send([inp.button_event(button, down)])

    async def drag(self, x1, y1, x2, y2, button: str = "left", steps: int = 12) -> None:
        inp.check_button(button)
        async with self.input_lock:
            await self._move(x1, y1)
            await asyncio.sleep(0.05)
            await self._send([inp.button_event(button, True)])
            await asyncio.sleep(0.08)
            for i in range(1, steps + 1):
                await self._move(x1 + (x2 - x1) * i / steps, y1 + (y2 - y1) * i / steps)
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.08)
            await self._send([inp.button_event(button, False)])

    async def scroll(self, x: float, y: float, direction: str, amount: int = 3) -> None:
        wheel = inp.wheel_button(direction)
        async with self.input_lock:
            await self._move(x, y)
            for _ in range(max(1, min(amount, 50))):
                await self._send([inp.button_event(wheel, True)])
                await self._send([inp.button_event(wheel, False)])
                await asyncio.sleep(0.03)

    # ---- keyboard -------------------------------------------------------------------------
    @property
    def keymap(self) -> str:
        return self.meta.get("keymap") or "us"

    async def type_text(self, text: str, delay: float = KEY_DELAY) -> int:
        strokes = text_to_strokes(text, self.keymap)
        async with self.input_lock:
            for st in strokes:
                keys = [*st.mods, st.key]
                await self._send(inp.key_events(keys, True))
                await asyncio.sleep(delay)
                await self._send(inp.key_events(keys, False))
                await asyncio.sleep(delay)
                if st.dead:
                    await self._send(inp.key_events(["spc"], True) + inp.key_events(["spc"], False))
                    await asyncio.sleep(delay)
        return len(strokes)

    async def key(self, combo: str, hold_ms: int = 0, repeat: int = 1) -> list[str]:
        keys = parse_combo(combo, self.keymap)
        async with self.input_lock:
            for _ in range(max(1, min(repeat, 100))):
                await self._send(inp.key_events(keys, True))
                await asyncio.sleep(max(hold_ms / 1000, 0.05))
                await self._send(inp.key_events(keys, False))
                await asyncio.sleep(0.05)
        return keys

    # ---- serial ---------------------------------------------------------------------------
    def serial_read(self, cursor: int | None, max_bytes: int) -> dict:
        text, start, nxt = self.serial_log.read(cursor, max(1, min(max_bytes, 1_000_000)))
        return {"text": text, "start": start, "cursor": nxt, "log_size": self.serial_log.size()}

    async def serial_write(self, data: bytes) -> int:
        self.require_running()
        if not self.serial:
            raise VMError("serial console not connected")
        async with self.serial_lock:
            before = self.serial_log.size()
            await self.serial.write(data)
            return before

    async def serial_key(self, name: str) -> int:
        return await self.serial_write(serial_key_bytes(name))

    async def serial_expect(self, regex: str, timeout: float, cursor: int | None) -> ExpectResult:
        pattern = compile_expect(regex)
        start = self.expect_pos if cursor is None else max(0, cursor)
        deadline = time.monotonic() + timeout
        scan_from = start
        while True:
            res = await asyncio.to_thread(self.serial_log.search, pattern, scan_from)
            if res.matched and res.at_end and self.serial and time.monotonic() < deadline:
                size = self.serial_log.size()  # match ends at the end of the log: let output settle
                await asyncio.sleep(0.3)
                if self.serial_log.size() != size:
                    continue
            if res.matched:
                self.expect_pos = res.cursor
                self.meta["expect_pos"] = res.cursor
                return res
            remaining = deadline - time.monotonic()
            if remaining <= 0 or (self.qmp and self.qmp.closed.is_set()):
                res.before = self.serial_log.read(max(start, res.cursor - 2000), 2000)[0]
                return res
            scan_from = max(start, res.cursor - 4096)  # patterns may straddle the previous end
            if self.serial:
                await self.serial.wait_output(min(remaining, 0.5))
            else:
                await asyncio.sleep(min(remaining, 0.5))

    # ---- snapshots ------------------------------------------------------------------------
    def _snapshot_nodes(self) -> list[str]:
        return ["disk0", "fw-vars"] if self.spec.firmware == "uefi" else ["disk0"]

    async def snapshot(self, op: str, tag: str | None = None) -> dict | list:
        qmp = self.require_running()
        if op == "list":
            nodes = await qmp.execute("query-named-block-nodes", flat=True)
            disk = next((n for n in nodes if n.get("node-name") == "disk0"), {})
            return [{"tag": s["name"], "vm_state_size": s.get("vm-state-size"), "date": s.get("date-sec")}
                    for s in disk.get("image", {}).get("snapshots", [])]
        if not tag or not SNAPSHOT_TAG_RE.match(tag):
            raise VMError("tag must match [A-Za-z0-9][A-Za-z0-9._-]{0,63}")
        nodes = self._snapshot_nodes()
        job = f"snap-{op}-{int(time.time() * 1000)}"
        async with self.op_lock:
            try:
                if op == "save":
                    if any(s["tag"] == tag for s in await self.snapshot("list")):
                        raise VMError(f"snapshot {tag!r} exists; delete it first")
                    await qmp.run_job("snapshot-save", job, tag=tag, vmstate="disk0", devices=nodes)
                elif op == "load":
                    await qmp.run_job("snapshot-load", job, tag=tag, vmstate="disk0", devices=nodes)
                elif op == "delete":
                    await qmp.run_job("snapshot-delete", job, tag=tag, devices=nodes)
                else:
                    raise VMError("unknown snapshot op")
            except QMPError as e:
                raise VMError(f"snapshot {op} failed: {e.desc}") from e
        return {"tag": tag, "op": op, "status": await self.status()}

    # ---- guest agent ----------------------------------------------------------------------
    def _require_qga(self) -> GuestAgent:
        if not self.spec.qga:
            raise VMError("this image has no guest agent channel (manifest qga=false); use the serial console")
        self.require_running()
        return self.qga

    async def guest_ping(self) -> dict:
        qga = self._require_qga()
        async with self.qga_lock:
            try:
                return await qga.ping()
            except GuestAgentError as e:
                return {"ok": False, "error": str(e)}

    async def guest_exec(self, command: str, timeout: float, stdin: str | None = None) -> dict:
        qga = self._require_qga()
        async with self.qga_lock:
            try:
                return await qga.exec(command, timeout, stdin)
            except GuestAgentError as e:
                raise VMError(str(e)) from e

    async def guest_file_write(self, path: str, data: bytes, append: bool = False) -> int:
        qga = self._require_qga()
        async with self.qga_lock:
            try:
                return await qga.write_file(path, data, "a" if append else "w")
            except GuestAgentError as e:
                raise VMError(str(e)) from e

    async def guest_file_read(self, path: str, max_bytes: int) -> tuple[bytes, bool]:
        qga = self._require_qga()
        async with self.qga_lock:
            try:
                return await qga.read_file(path, max_bytes)
            except GuestAgentError as e:
                raise VMError(str(e)) from e

    # ---- info -----------------------------------------------------------------------------
    async def info(self, verbose: bool = True) -> dict:
        m = self.meta
        out = {"id": self.id, "name": self.name, "image": m.get("image"), "status": await self.status(),
               "expires_in_minutes": round((m["expires_at"] - time.time()) / 60, 1),
               "memory_mb": self.spec.memory_mb, "cpus": self.spec.cpus}
        if not verbose:
            return out
        man = m.get("manifest", {})
        out.update({
            "tenant": self.tenant,
            "image_version": man.get("version"),
            "distro": man.get("distro"), "role": man.get("role"),
            "firmware": self.spec.firmware, "secure_boot": self.spec.secure_boot, "tpm": self.spec.tpm,
            "accel": self.spec.accel, "network": self.spec.network, "keymap": self.keymap,
            "credentials": {"user": man.get("user"), "password": man.get("password"),
                            "root_password": man.get("root_password")},
            "luks": man.get("luks"), "luks_passphrase": man.get("luks_passphrase"),
            "serial_console": man.get("serial_console"), "guest_agent": self.spec.qga,
            "screen_size": list(self.screen_size) if self.screen_size else None,
            "shares": [{"tag": s.tag, "readonly": s.readonly,
                        "mount": f"mount -t 9p -o trans=virtio,version=9p2000.L {s.tag} /mnt/{s.tag}"}
                       for s in self.spec.shares],
            "recent_events": list(self.events)[-8:],
            "warnings": m.get("warnings", []),
        })
        return out

    def vnc_socket(self) -> str:
        return str(self.dir / "vnc.sock")

    def overlay_bytes(self) -> int:
        try:
            return os.stat(self.spec.disk).st_blocks * 512
        except OSError:
            return 0
