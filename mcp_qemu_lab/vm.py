"""One running VM: process lifecycle, QMP, serial console, screen/input, snapshots, guest agent."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import posixpath
import re
import secrets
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
from .readiness import PROBE_CMD, TARGETS, classify, parse_probe, reached
from .screen import changed_ratio, content_stats, parse_ppm, png_size
from .serial import ExpectResult, SerialLog, SerialPort, compile_expect, serial_key_bytes
from .store import Store, kill_matching, process_matches, read_pid

log = logging.getLogger(__name__)

KEY_DELAY = 0.012
OWNER_RE = re.compile(r"^[a-z_][a-z0-9_.-]{0,31}(:[a-z_][a-z0-9_.-]{0,31})?$")
RESTART_HINT = "qemu-lab daemon is restarting; retry in a few seconds"
EXEC_DIR = "/run/qemu-lab/exec"
# $1 = command, $2 = output dir; exit status is the command's
EXEC_WRAPPER = 'mkdir -p "$2" || exit 125; /bin/sh -c "$1" >"$2/out" 2>"$2/err"'
SNAPSHOT_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# systemd-cryptsetup / cryptsetup prompts: "Please enter passphrase for disk root (luks-…):",
# "Enter passphrase for /dev/vda2:"
# systemd-ask-password ("Please enter passphrase for disk …:") and initramfs-tools
# cryptroot ("Please unlock disk …:").
LUKS_PROMPT = compile_expect(r"(?i)(?:passphrase for|please unlock disk) [^\n]{0,200}?:")
TPM_STATE_MAX = 16 * 2**20


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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
        # guest agent readiness (tracked by a background poller)
        self.agent_ready = asyncio.Event()
        self._agent_reset = asyncio.Event()
        self._agent_task: asyncio.Task | None = None
        self.booted_at = meta.get("booted_at") or time.time()
        self.agent_ready_at: float | None = None
        self.starting = True
        self.on_agent_ready = None  # callback(vm), set by the manager
        self._level: tuple[str, float] | None = None  # cached readiness probe (level, monotonic time)
        # guest pid -> {"dir", "started", "command"} of commands started by guest_exec (persisted in meta)
        self.execs: dict[int, dict] = {int(k): v for k, v in (meta.get("execs") or {}).items()}
        self.last_activity = time.time()  # last tool call targeting this VM (idle timeout)
        self.stopping = asyncio.Event()  # replaced by the manager's event: set when the daemon shuts down
        self.exec_done: dict[int, dict] = {}  # final results (QGA reports an exit only once)
        self._pointer: tuple[int, int] | None = None  # last absolute pointer position sent
        self.last_write_end = int(meta.get("last_write_end", 0))  # serial log size after our last write
        self._unlock_task: asyncio.Task | None = None
        self.luks_unlocks = 0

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
                log_name = "qemu.log" if what == "qemu" else what + ".log"
                raise VMError(f"{what} failed to start: {self.log_tail(log_name)}")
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
        await self.record_placeholder()
        await self.qmp.execute("cont")
        self.booted_at = self.meta["booted_at"] = time.time()
        self.meta["boot_serial_cursor"] = 0

    async def attach(self) -> None:
        """Connect to an existing QEMU's QMP and serial sockets (also used after daemon restart)."""
        self.qmp = QMPClient(self.dir / "qmp.sock", self._on_event)
        await self.qmp.connect()
        self.serial = SerialPort(self.dir / "serial.sock", self.serial_log)
        await self.serial.connect()
        self.expect_pos = self.meta.get("expect_pos", 0)
        self.starting = False
        if self.spec.qga and not self._agent_task:
            self._agent_task = asyncio.create_task(self._watch_agent())
        if self.meta.get("luks_autounlock") and not self._unlock_task:
            self._unlock_task = asyncio.create_task(self._luks_autounlock())

    def _on_event(self, evt: dict) -> None:
        name = evt["event"]
        if name in ("SHUTDOWN", "RESET", "STOP", "RESUME", "GUEST_PANICKED", "POWERDOWN", "SUSPEND", "WAKEUP"):
            ts = evt.get("timestamp", {})
            self.events.append({"event": name, "time": ts.get("seconds"), "data": evt.get("data", {})})
        if name == "RESUME":
            self.meta["powered_off"] = False
        if name in ("RESET", "SHUTDOWN"):
            self.mark_rebooting()
            if self.execs:  # guest processes are gone; their pids may be reused
                self.execs.clear()
                self._persist_execs()

    def mark_rebooting(self) -> None:
        """Guest (re)boots: the agent must answer again before it counts as ready."""
        self.booted_at = self.meta["booted_at"] = time.time()
        self.meta["boot_serial_cursor"] = self.serial_log.size()
        self._level = None
        self.agent_ready.clear()
        self.agent_ready_at = None
        self._agent_reset.set()

    async def _watch_agent(self) -> None:
        """Poll guest-ping until the agent answers; re-arm after every reset."""
        while not self.destroyed:
            if self.agent_ready.is_set():
                await self._agent_reset.wait()
                self._agent_reset.clear()
                continue
            ok = False
            if not self.meta.get("powered_off") and self.qmp and not self.qmp.closed.is_set():
                async with self.qga_lock:
                    with contextlib.suppress(GuestAgentError, OSError):
                        ok = (await self.qga.ping(timeout=3.0))["ok"]
            if self.qmp and self.qmp.closed.is_set():
                return
            if ok and not self._agent_reset.is_set():
                self.agent_ready_at = time.time()
                self.agent_ready.set()
                log.info("VM %s: guest agent ready %.0fs after boot", self.id, self.agent_ready_at - self.booted_at)
                if self.on_agent_ready:
                    self.on_agent_ready(self)
            else:
                self._agent_reset.clear()
                await asyncio.sleep(2)

    async def pause(self, seconds: float) -> bool:
        """Sleep, but wake up early when the daemon is shutting down. → True if interrupted."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.stopping.wait(), max(0.0, seconds))
        return self.stopping.is_set()

    async def _wait_either(self, event: asyncio.Event, timeout: float) -> None:
        waiters = [asyncio.create_task(event.wait()), asyncio.create_task(self.stopping.wait())]
        try:
            await asyncio.wait(waiters, timeout=max(0.0, timeout), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waiters:
                w.cancel()

    async def wait_agent(self, timeout: float) -> bool:
        if not self.spec.qga:
            return False
        if not self.agent_ready.is_set():
            await self._wait_either(self.agent_ready, timeout)
        return self.agent_ready.is_set()

    def _persist_execs(self) -> None:
        self.meta["execs"] = {str(k): v for k, v in self.execs.items()}
        with contextlib.suppress(OSError):
            self.save_meta()

    # ---- LUKS passphrase prompt ---------------------------------------------------------------
    def luks_prompt_pending(self) -> bool:
        """This boot printed a passphrase prompt after our last serial write and the agent is not up."""
        if not self.meta.get("manifest", {}).get("luks") or self.agent_ready.is_set():
            return False
        start = max(int(self.meta.get("boot_serial_cursor", 0)), self.last_write_end)
        return self.serial_log.search(LUKS_PROMPT, start).matched

    async def _luks_autounlock(self) -> None:
        """Answer every LUKS passphrase prompt on the serial console (first boot and every reboot)."""
        passphrase = self.meta.get("manifest", {}).get("luks_passphrase")
        if not passphrase:
            return
        while not self.destroyed:
            try:
                if self.luks_prompt_pending():
                    size = self.serial_log.size()
                    await asyncio.sleep(0.5)  # prompt must be settled: nothing printed after it
                    if self.serial_log.size() == size and self.luks_prompt_pending():
                        await self.serial_write(passphrase.encode() + b"\r")
                        self.luks_unlocks += 1
                        log.info("VM %s: answered the LUKS passphrase prompt", self.id)
                        continue
                if self.serial:
                    await self.serial.wait_output(1.0)
                else:
                    await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep watching (QEMU may be resetting)
                await asyncio.sleep(1.0)

    def install_tpm_state(self, tar_bytes: bytes) -> None:
        """Seed the swtpm state directory from a tarball (regular files only, flattened)."""
        import io
        import tarfile
        if len(tar_bytes) > TPM_STATE_MAX:
            raise VMError("tpm_state tarball is larger than 16 MiB")
        tpm_dir = self.dir / "tpm"
        tpm_dir.mkdir(mode=0o700, exist_ok=True)
        try:
            with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:*") as tf:
                files = [m for m in tf.getmembers() if m.isfile()]
                if not files:
                    raise VMError("tpm_state tarball contains no files")
                for m in files:
                    name = posixpath.basename(m.name)
                    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name):
                        raise VMError(f"tpm_state: unexpected member {m.name!r}")
                    data = tf.extractfile(m).read()
                    fd = os.open(tpm_dir / name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
                    with os.fdopen(fd, "wb") as f:
                        f.write(data)
        except tarfile.TarError as e:
            raise VMError(f"tpm_state is not a tar archive: {e}") from None

    async def boot_state(self) -> str:
        """starting | booting | passphrase (LUKS prompt waiting) | agent_ready | greeter | desktop |
        running (no agent) | off | paused | shutdown | exited"""
        if self.starting:
            return "starting"
        st = await self.status()
        if st != "running":
            return st
        if self.luks_prompt_pending():
            return "passphrase"
        if not self.spec.qga:
            return "running"
        if not self.agent_ready.is_set():
            return "booting"
        if self.meta.get("manifest", {}).get("display"):
            level = await self.probe_level(max_age=5)
            if level in ("greeter", "desktop"):
                return level
        return "agent_ready"

    async def probe_level(self, max_age: float = 0) -> str | None:
        """Readiness level via the guest agent (agent | login | greeter | desktop); None if unknown."""
        if self._level and time.monotonic() - self._level[1] <= max_age:
            return self._level[0]
        try:
            r = await asyncio.wait_for(self.guest_run(["/bin/sh", "-c", PROBE_CMD], 10), 15)
        except (VMError, TimeoutError):
            return None
        level = classify(parse_probe(r.get("stdout", "")), self.meta.get("manifest", {}).get("user"))
        self._level = (level, time.monotonic())
        return level

    async def wait_ready(self, target: str, timeout: float) -> dict:
        """Wait until the guest reaches `target` (agent | login | greeter | desktop)."""
        if target not in TARGETS:
            raise VMError(f"target must be one of {TARGETS}")
        start = time.monotonic()
        deadline = start + timeout
        level = None
        if not self.spec.qga:
            if target != "login":
                raise VMError(f"target {target!r} needs the guest agent; this image has none")
            r = await self.serial_expect(r"login: ?$", timeout, self.meta.get("boot_serial_cursor", 0))
            level = "login" if r.matched else None
        else:
            while time.monotonic() < deadline:
                if not self.agent_ready.is_set() and not self.meta.get("luks_autounlock") \
                        and self.luks_prompt_pending():
                    level = "passphrase"  # nobody will answer it: the caller has to (serial_write)
                    break
                if not await self.wait_agent(min(5.0, deadline - time.monotonic())):
                    if self.stopping.is_set():
                        break
                    continue
                level = "agent" if target == "agent" else await self.probe_level()
                if level and reached(level, target):
                    break
                if await self.pause(2):
                    break
        ok = level not in (None, "passphrase") and reached(level, target)
        out = {"target": target, "reached": ok, "level": level, "elapsed_s": round(time.monotonic() - start, 1),
               "boot_state": await self.boot_state()}
        if level == "passphrase":
            out["hint"] = "the LUKS passphrase prompt is waiting: serial_write(luks_passphrase), then wait again"
        if self.stopping.is_set() and not ok:
            out.update(interrupted=True, hint=RESTART_HINT)
        return out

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
        if self._agent_task:
            self._agent_task.cancel()
        if self._unlock_task:
            self._unlock_task.cancel()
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

    async def record_placeholder(self) -> None:
        """Fingerprint QEMU's 'display not initialized' frame while the VM is still paused (-S)."""
        with contextlib.suppress(Exception):
            png, ppm = await self._dump("png"), await self._dump("ppm")
            self.meta["placeholder"] = {"png": _sha(png), "ppm": _sha(ppm)}

    def _is_placeholder(self, data: bytes, fmt: str) -> bool:
        ph = self.meta.get("placeholder") or {}
        return bool(ph) and _sha(data) == ph.get(fmt)

    async def _wake_display(self) -> None:
        """Harmless input (absolute move to where the pointer already is) to make QEMU refresh."""
        ax, ay = self._pointer or (inp.ABS_MAX // 2, inp.ABS_MAX // 2)
        with contextlib.suppress(Exception):
            await self._send(inp.move_events(ax, ay))
            self._pointer = (ax, ay)

    async def _fresh(self, fmt: str, tries: int = 4) -> tuple[bytes, bool]:
        """Capture; if the frame is QEMU's placeholder, wake the display and retry. → (data, stale)"""
        data = await self._dump(fmt)
        for _ in range(tries):
            if not self._is_placeholder(data, fmt):
                return data, False
            await self._wake_display()
            await asyncio.sleep(0.4)
            data = await self._dump(fmt)
        return data, self._is_placeholder(data, fmt)

    async def screenshot(self) -> tuple[bytes, int, int, bool]:
        """→ (png, width, height, stale); stale = QEMU still shows its 'not initialized' placeholder."""
        png, stale = await self._fresh("png")
        w, h = png_size(png)
        if not stale:
            self.screen_size = (w, h)
            self.meta["screen_size"] = [w, h]
        return png, w, h, stale

    async def _frame(self, tries: int = 0) -> tuple[tuple[int, int, bytes], bool]:
        data, stale = await self._fresh("ppm", tries)
        return await asyncio.to_thread(parse_ppm, data), stale

    async def wait_screen_stable(self, timeout: float, stable_s: float = 1.5, max_changed_ratio: float = 0.005,
                                 ignore_regions: list | None = None, require_content: bool = False,
                                 min_content: float = 0.01) -> dict:
        """Poll frames until at most `max_changed_ratio` of the screen changes between frames for
        `stable_s` seconds (blinking cursors and clocks stay below the default). With require_content
        the stable frame must also not be blank/black. QEMU's placeholder frame never counts."""
        ignore = [tuple(int(v) for v in r) for r in (ignore_regions or [])]
        if any(len(r) != 4 for r in ignore):
            raise VMError("ignore_regions must be [[x, y, w, h], ...]")
        start = time.monotonic()
        deadline = start + timeout
        prev, stale = await self._frame(tries=1)
        since = time.monotonic()
        stable, ratio, max_seen = False, 0.0, 0.0
        while time.monotonic() < deadline:
            if await self.pause(0.3):
                break
            cur, stale = await self._frame(tries=1)
            ratio = await asyncio.to_thread(changed_ratio, prev, cur, 8, ignore)
            if ratio > max_changed_ratio or stale:
                since = time.monotonic()
                max_seen = 0.0
            else:
                max_seen = max(max_seen, ratio)
            prev = cur
            if time.monotonic() - since >= stable_s:
                stable = True
                if not require_content:
                    break
                if (await asyncio.to_thread(content_stats, cur))["content_ratio"] >= min_content:
                    break
                stable = False
                since = time.monotonic()  # stable but blank: keep waiting for something to appear
        stats = {"content_ratio": 0.0, "black": True} if stale else await asyncio.to_thread(content_stats, prev)
        out = {"stable": stable, "waited_s": round(time.monotonic() - start, 1),
               "changed_ratio": round(max_seen if stable else ratio, 5), "stale": stale, **stats}
        if self.stopping.is_set() and not stable:
            out.update(interrupted=True, hint=RESTART_HINT)
        return out

    # ---- pointer --------------------------------------------------------------------------
    async def _size(self) -> tuple[int, int]:
        if not self.screen_size:
            (w, h, _), _ = await self._frame(tries=2)
            self.screen_size = (w, h)
        return self.screen_size

    async def _send(self, events: list[dict]) -> None:
        await self.require_running().execute("input-send-event", events=events)

    async def _move(self, x: float, y: float) -> None:
        w, h = await self._size()
        ax, ay = inp.to_abs(x, y, w, h)
        await self._send(inp.move_events(ax, ay))
        self._pointer = (ax, ay)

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
            self.last_write_end = self.meta["last_write_end"] = before  # the log holds guest output only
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
            if remaining <= 0 or (self.qmp and self.qmp.closed.is_set()) or self.stopping.is_set():
                res.before = self.serial_log.read(max(start, res.cursor - 2000), 2000)[0]
                res.interrupted = self.stopping.is_set()
                return res
            scan_from = max(start, res.cursor - 4096)  # patterns may straddle the previous end
            if self.serial:
                await self.serial.wait_output(min(remaining, 0.5))
            else:
                await self.pause(min(remaining, 0.5))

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
                    self.mark_rebooting()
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

    def _agent_error(self, e: Exception, hint: str = "") -> VMError:
        if not self.agent_ready.is_set():
            return VMError(f"VM is still booting (guest agent not up yet, started {time.time() - self.booted_at:.0f}"
                           " s ago); retry, pass wait_agent_s, or use vm_create(wait_for_agent=true)")
        return VMError(str(e) + hint)

    async def _agent(self, wait_agent_s: float = 0) -> GuestAgent:
        qga = self._require_qga()
        if wait_agent_s > 0 and not self.agent_ready.is_set():
            await self.wait_agent(wait_agent_s)
        return qga

    async def guest_ping(self) -> dict:
        qga = self._require_qga()
        async with self.qga_lock:
            try:
                return await qga.ping()
            except GuestAgentError as e:
                return {"ok": False, "error": str(self._agent_error(e))}

    async def guest_exec(self, command: str, timeout: float, stdin: str | None = None,
                         wait_agent_s: float = 0, background: bool = False) -> dict:
        """Run a shell command; stdout/stderr go to files in the guest, so a command that outlives
        `timeout` (or a daemon restart) keeps running and can be polled with guest_exec_status(pid)."""
        qga = await self._agent(wait_agent_s)
        exec_dir = f"{EXEC_DIR}/{secrets.token_hex(6)}"
        try:
            async with self.qga_lock:
                pid = await qga.spawn(["/bin/sh", "-c", EXEC_WRAPPER, "qemu-lab-exec", command, exec_dir], stdin)
        except GuestAgentError as e:
            raise self._agent_error(e) from e
        self.execs[pid] = {"dir": exec_dir, "started": time.time(), "command": command[:200]}
        self._persist_execs()
        if background:
            return {"pid": pid, "started": True, "hint": f"poll guest_exec_status(pid={pid}); "
                                                         f"stop with guest_exec_kill(pid={pid})"}
        deadline = time.monotonic() + timeout
        delay = 0.05
        try:
            while True:
                async with self.qga_lock:
                    st = await qga.exec_status(pid)  # QGA forgets the pid once it reported the exit
                    if st.get("exited") or time.monotonic() >= deadline or self.stopping.is_set():
                        result = await self._collect(qga, pid, st)
                        break
                await self.pause(delay)
                delay = min(delay * 2, 0.5)
        except GuestAgentError as e:
            raise self._agent_error(e) from e
        if not result.get("exited"):
            if self.stopping.is_set():
                result.update(interrupted=True, hint=f"{RESTART_HINT}; the command keeps running in the guest: "
                                                     f"poll guest_exec_status(pid={pid})")
            else:
                result.update(timed_out=True, hint=f"still running: poll guest_exec_status(pid={pid}) "
                                                   f"or stop it with guest_exec_kill(pid={pid})")
        return result

    async def _collect(self, qga: GuestAgent, pid: int, st: dict, max_bytes: int = 1024 * 1024) -> dict:
        """Merge a guest-exec-status reply with the command's output files (caller holds qga_lock)."""
        out = {"pid": pid, "exited": bool(st.get("exited"))}
        if out["exited"]:
            out["exit_code"] = st.get("exitcode")
            if st.get("signal") is not None:
                out["signal"] = st["signal"]
        job = self.execs.get(pid)
        exec_dir = job["dir"] if job else None
        if job:
            out["running_s"] = round(time.time() - job["started"])
        if exec_dir:
            out["stdout"], t1 = await qga.read_text(f"{exec_dir}/out", max_bytes)
            out["stderr"], t2 = await qga.read_text(f"{exec_dir}/err", max_bytes)
            if t1 or t2:
                out["truncated"] = True
        if out["exited"]:
            out.pop("running_s", None)
            if self.execs.pop(pid, None):
                self._persist_execs()
            self.exec_done[pid] = out
            while len(self.exec_done) > 50:
                self.exec_done.pop(next(iter(self.exec_done)))
            if exec_dir:
                await qga.run(["rm", "-rf", exec_dir], 10)
        return out

    async def guest_exec_status(self, pid: int, max_bytes: int = 1024 * 1024) -> dict:
        """State of a command started by guest_exec: exited/exit_code and its output (so far)."""
        pid = int(pid)
        if pid in self.exec_done:
            return self.exec_done[pid]
        qga = self._require_qga()
        try:
            async with self.qga_lock:
                return await self._collect(qga, pid, await qga.exec_status(pid), max_bytes)
        except GuestAgentError as e:
            if "does not exist" in str(e):
                if self.execs.pop(pid, None):
                    self._persist_execs()
                raise VMError(f"unknown pid {pid}: not started by guest_exec, its result was already "
                              "returned, or the guest rebooted since") from e
            raise self._agent_error(e) from e

    async def guest_exec_kill(self, pid: int, signal_name: str = "TERM") -> dict:
        sig = signal_name.upper().removeprefix("SIG")
        if sig not in ("TERM", "KILL", "INT", "HUP"):
            raise VMError("signal must be TERM, KILL, INT or HUP")
        pid = int(pid)
        # the agent's pid is the wrapper shell: signal the whole process tree below it
        tree = 't() { for c in $(pgrep -P "$1"); do t "$c"; done; echo "$1"; }; ' f'kill -{sig} $(t {pid})'
        await self.guest_run(["/bin/sh", "-c", tree], 10)
        await asyncio.sleep(0.3)
        return await self.guest_exec_status(pid)

    async def guest_run(self, argv: list[str], timeout: float = 30, stdin: str | None = None) -> dict:
        qga = self._require_qga()
        async with self.qga_lock:
            try:
                return await qga.run(argv, timeout, stdin)
            except GuestAgentError as e:
                raise self._agent_error(e) from e

    def resolve_owner(self, owner: str | None) -> str | None:
        """'user' → the image's test user (user:its group), 'root', or '<name>[:<group>]'."""
        if owner is None:
            return None
        if owner == "user":
            user = (self.meta.get("manifest") or {}).get("user")
            if not user:
                raise VMError("this image has no test user; pass an explicit owner")
            return f"{user}:"
        if owner == "root":
            return "root:root"
        if not OWNER_RE.match(owner):
            raise VMError("owner must be 'user', 'root' or '<name>[:<group>]'")
        return owner

    async def guest_file_write(self, path: str, data: bytes, append: bool = False, mode: str | None = None,
                               wait_agent_s: float = 0, create_parents: bool = False,
                               owner: str | None = None) -> int:
        """Write a file via the agent. New files get mode 0644 unless `mode` is given (QGA itself would
        create them 0666); `owner` is applied with chown; `create_parents` runs mkdir -p first."""
        if not path.startswith("/"):
            raise VMError("path must be absolute")
        chown = self.resolve_owner(owner)
        qga = await self._agent(wait_agent_s)
        if create_parents:
            r = await self.guest_run(["mkdir", "-p", "--", posixpath.dirname(path) or "/"])
            if r.get("exit_code") != 0:
                raise VMError(f"mkdir -p failed: {r.get('stderr', '').strip()}")
        existed = mode is None and (await self.guest_run(["test", "-e", path])).get("exit_code") == 0
        async with self.qga_lock:
            try:
                n = await qga.write_file(path, data, "a" if append else "w")
            except GuestAgentError as e:
                hint = " (parent directory missing? pass create_parents=true)" if "No such file" in str(e) else ""
                raise self._agent_error(e, hint) from e
        mode = mode or (None if existed else "0644")
        steps = ([["chmod", mode, "--", path]] if mode else []) + ([["chown", chown, "--", path]] if chown else [])
        for argv in steps:
            r = await self.guest_run(argv)
            if r.get("exit_code") != 0:
                raise VMError(f"wrote {n} bytes but {argv[0]} failed: {r.get('stderr', '').strip()}")
        return n

    async def guest_file_read(self, path: str, max_bytes: int, wait_agent_s: float = 0) -> tuple[bytes, bool]:
        qga = await self._agent(wait_agent_s)
        async with self.qga_lock:
            try:
                return await qga.read_file(path, max_bytes)
            except GuestAgentError as e:
                raise self._agent_error(e) from e

    # ---- info -----------------------------------------------------------------------------
    async def info(self, verbose: bool = True) -> dict:
        m = self.meta
        out = {"id": self.id, "name": self.name, "image": m.get("image"), "status": await self.status(),
               "boot_state": await self.boot_state(),
               "expires_in_minutes": round((m["expires_at"] - time.time()) / 60, 1),
               "memory_mb": self.spec.memory_mb, "cpus": self.spec.cpus}
        if m.get("lab"):
            out["lab"] = dict(m["lab"])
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
            "luks_autounlock": bool(m.get("luks_autounlock")),
            "secure_boot_mode": m.get("secure_boot_mode") or ("microsoft" if self.spec.secure_boot else "off"),
            "serial_console": man.get("serial_console"), "guest_agent": self.spec.qga,
            "screen_size": list(self.screen_size) if self.screen_size else None,
            "shares": [{"tag": s.tag, "readonly": s.readonly,
                        "mount": f"mount -t 9p -o trans=virtio,version=9p2000.L {s.tag} /mnt/{s.tag}"}
                       for s in self.spec.shares],
            "seconds_since_boot": round(time.time() - self.booted_at),
            "agent_ready_after_s": round(self.agent_ready_at - self.booted_at) if self.agent_ready_at else None,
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
