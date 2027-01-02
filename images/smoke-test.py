#!/usr/bin/env python3
"""Boot a pool image in a throwaway overlay and check it over the serial console.

    ./smoke-test.py debian-minimal [--screenshot out.png] [--reboot]

Steps: UEFI boot -> (LUKS passphrase if the manifest says so) -> serial login as
the test user -> run a command -> optionally write a file, reboot, and check the
file survived (overlay persistence) -> optionally save a screenshot -> power off.
Independent of the qemu-lab daemon, so image problems can be told apart from server
problems. Exit code 0 means every step passed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

POOL = Path(os.environ.get("QEMU_LAB_POOL", Path(__file__).resolve().parent.parent / "pool"))
OVMF_CODE = "/usr/share/edk2/x64/OVMF_CODE.4m.fd"
OVMF_VARS = "/usr/share/edk2/x64/OVMF_VARS.4m.fd"
ANSI = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][A-Z0-9]|\r")


class Serial:
    """Continuously drained serial socket with expect()."""

    def __init__(self, path: str, log: Path) -> None:
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(path)
        self.raw = b""
        self.buf = b""
        self.pos = 0
        self.lock = threading.Lock()
        self.log = log.open("wb")
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self) -> None:
        while True:
            try:
                data = self.sock.recv(65536)
            except OSError:
                return
            if not data:
                return
            self.log.write(data)
            self.log.flush()
            with self.lock:
                self.raw += data
                # Strip escapes on the whole buffer: a sequence can span two reads.
                self.buf = ANSI.sub(b"", self.raw)

    def send(self, text: str) -> None:
        self.sock.sendall(text.encode())

    def expect(self, pattern: str, timeout: float) -> str:
        rx = re.compile(pattern.encode())
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                m = rx.search(self.buf, self.pos)
                if m:
                    self.pos = m.end()
                    return m.group(0).decode(errors="replace")
            time.sleep(0.2)
        with self.lock:
            tail = self.buf[-600:].decode(errors="replace")
        raise TimeoutError(f"timeout waiting for {pattern!r}; last output:\n{tail}")


def qmp(path: str, *commands: dict) -> list:
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(path)
        f = s.makefile("rwb")
        f.readline()
        results = []
        for cmd in ({"execute": "qmp_capabilities"}, *commands):
            f.write(json.dumps(cmd).encode() + b"\n")
            f.flush()
            while True:
                msg = json.loads(f.readline())
                if "return" in msg or "error" in msg:
                    results.append(msg)
                    break
        return results[1:]


def step(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("image")
    ap.add_argument("--screenshot")
    ap.add_argument("--reboot", action="store_true", help="check a file survives a guest reboot")
    ap.add_argument("--timeout", type=float, default=240)
    ap.add_argument("--keep", action="store_true", help="keep the work dir")
    ap.add_argument("--run", action="append", default=[], help="shell command to run after login (repeatable)")
    args = ap.parse_args()

    manifest = json.loads((POOL / f"{args.image}.json").read_text())
    base = (POOL / f"{args.image}.qcow2").resolve()
    work = Path(tempfile.mkdtemp(prefix=f"smoke-{args.image}-"))
    os.chmod(work, 0o700)
    overlay = work / "disk.qcow2"
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-b", str(base), "-F", "qcow2", str(overlay), f"{manifest.get('disk_gb', 20)}G"], check=True)
    shutil.copy(OVMF_VARS, work / "vars.fd")

    qmp_sock, ser_sock = str(work / "qmp.sock"), str(work / "serial.sock")
    cmd = [
        "qemu-system-x86_64", "-machine", "q35,accel=kvm", "-cpu", "host",
        "-m", str(manifest["memory_mb"]), "-smp", str(manifest["cpus"]),
        "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={OVMF_CODE}",
        "-drive", f"if=pflash,format=raw,unit=1,file={work / 'vars.fd'}",
        "-drive", f"if=virtio,format=qcow2,file={overlay}",
        "-device", "VGA,edid=on,xres=1280,yres=800",
        "-device", "qemu-xhci", "-device", "usb-tablet", "-device", "usb-kbd",
        "-nic", "user,model=virtio-net-pci",
        "-display", "none", "-S",
        "-qmp", f"unix:{qmp_sock},server=on,wait=off",
        "-chardev", f"socket,id=ser0,path={ser_sock},server=on,wait=off",
        "-serial", "chardev:ser0",
    ]
    proc = subprocess.Popen(cmd, stdout=(work / "qemu.log").open("wb"), stderr=subprocess.STDOUT)
    try:
        for _ in range(100):
            if os.path.exists(ser_sock) and os.path.exists(qmp_sock):
                break
            time.sleep(0.1)
        ser = Serial(ser_sock, work / "serial.log")
        qmp(qmp_sock, {"execute": "cont"})
        t0 = time.monotonic()
        step(f"booting {base.name} (work dir {work})")

        if manifest.get("luks"):
            ser.expect(r"(?i)(passphrase|please unlock disk).*:", args.timeout)
            step(f"LUKS prompt after {time.monotonic() - t0:.0f}s, sending passphrase")
            ser.send(manifest["luks_passphrase"] + "\n")

        def login() -> None:
            ser.expect(r"login: ", args.timeout)
            step(f"login prompt after {time.monotonic() - t0:.0f}s")
            for attempt in range(5):
                time.sleep(2)  # let getty finish its terminal probing
                ser.send(manifest["user"] + "\n")
                try:
                    ser.expect(r"Password: ", 15)
                    break
                except TimeoutError:
                    if attempt == 4:
                        raise
            ser.send(manifest["password"] + "\n")
            ser.expect(r"\$ ", 60)
            ser.send("export PS1='SMOKE# '\n")
            ser.expect(r"SMOKE# ", 60)

        login()
        ser.send(". /etc/os-release; echo OS=$ID; df -h / | tail -1; systemctl is-system-running --wait\n")
        os_id = ser.expect(r"OS=\w+", 30)
        state = ser.expect(r"(running|degraded|starting)", 60)
        step(f"logged in: {os_id}, system state: {state}")
        ser.send("echo ROOTSIZE=$(df -BG --output=size / | tail -1 | tr -d ' ')\n")
        step("root file system size: " + ser.expect(r"ROOTSIZE=\d+G", 30))
        if manifest.get("luks"):
            ser.send("lsblk -no TYPE,NAME | grep -c crypt; echo CRYPTCHECK\n")
            ser.expect(r"[1-9]\s*\n?CRYPTCHECK", 30)
            step("root filesystem is on a dm-crypt device")
        if state == "degraded":
            ser.send("systemctl --failed --no-legend --plain | cat; echo END-FAILED\n")
            out = ser.expect(r"(?s).*?END-FAILED", 30)
            step("failed units:\n" + out)

        for i, command in enumerate(args.run):
            ser.send(f"{command}; echo __RUN{i}_END__\n")
            out = ser.expect(rf"(?s).*?\n__RUN{i}_END__", 120)
            step(f"$ {command}\n" + out.rsplit("__RUN", 1)[0])

        if args.reboot:
            ser.send("echo persisted | sudo tee /var/tmp/smoke-marker && sync && sudo systemctl reboot\n")
            t0 = time.monotonic()
            if manifest.get("luks"):
                ser.expect(r"(?i)(passphrase|please unlock disk).*:", args.timeout)
                ser.send(manifest["luks_passphrase"] + "\n")
            login()
            ser.send("cat /var/tmp/smoke-marker\n")
            ser.expect(r"persisted", 30)
            step("file written before reboot is still there")

        if args.screenshot:
            if manifest.get("display"):
                time.sleep(5)
            out = os.path.abspath(args.screenshot)
            qmp(qmp_sock, {"execute": "screendump", "arguments": {"filename": out, "format": "png"}})
            step(f"screenshot saved to {out}")

        ser.send("sudo systemctl poweroff\n")
        proc.wait(timeout=90)
        step("powered off cleanly")
        print("SMOKE TEST PASSED")
        return 0
    except Exception as e:  # noqa: BLE001 - report any failure as a test failure
        print(f"SMOKE TEST FAILED: {e}", file=sys.stderr)
        print(f"serial log: {work / 'serial.log'}", file=sys.stderr)
        args.keep = True
        return 1
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
