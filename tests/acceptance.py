#!/usr/bin/env python3
"""Acceptance run: every pool image, in parallel, each driven by its own tenant over MCP.

    .venv/bin/python tests/acceptance.py [image ...] [--out DIR]

Starts a private qemu-lab daemon (own port, state dir and tokens), then per image:
  * minimal:  serial login, run a command, check the OS id
  * *-luks:   answer the LUKS passphrase prompt on the serial console, log in, check root is dm-crypt
  * *-kde:    wait for the SDDM login screen, log in with mouse + keyboard, check a graphical
              session exists (via the guest agent) and screenshot the desktop
Screenshots go to --out (default: a temp dir). Exit code 0 = every image passed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from mcp_qemu_lab.auth import TokenStore

ROOT = Path(__file__).resolve().parent.parent
POOL = Path(os.environ.get("QEMU_LAB_TEST_POOL", ROOT / "pool"))


class Fail(Exception):
    pass


def log(image: str, msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {image:22} {msg}", flush=True)


class Session:
    def __init__(self, client: Client, image: str, out: Path):
        self.c, self.image, self.out, self.vm = client, image, out, ""

    async def call(self, name: str, /, **args):
        res = await self.c.call_tool(name, {"vm": self.vm, **args} if self.vm and name != "vm_create" else args)
        texts = [c.text for c in res.content if getattr(c, "type", "") == "text"]
        images = [c for c in res.content if getattr(c, "type", "") == "image"]
        if res.is_error:
            raise Fail(f"{name} failed: {' '.join(texts)}")
        data = None
        for t in texts:
            try:
                data = json.loads(t)
                break
            except ValueError:
                continue
        return data, images

    async def expect(self, regex: str, timeout: float = 180, cursor: int | None = None) -> dict:
        args = {"regex": regex, "timeout_s": timeout}
        if cursor is not None:
            args["cursor"] = cursor
        r, _ = await self.call("serial_expect", **args)
        if not r["matched"]:
            raise Fail(f"serial_expect {regex!r} timed out; tail: {r.get('tail', '')[-400:]!r}")
        return r

    async def shot(self, label: str) -> None:
        import base64
        _, imgs = await self.call("screenshot")
        path = self.out / f"{self.image}-{label}.png"
        path.write_bytes(base64.b64decode(imgs[0].data))
        log(self.image, f"screenshot {path}")

    async def serial_login(self, user: str, password: str) -> None:
        await self.expect(r"login: ?$", 240)
        for _ in range(5):
            await asyncio.sleep(2)  # getty probes the terminal right after printing the prompt
            w, _ = await self.call("serial_write", text=user)
            r, _ = await self.call("serial_expect", regex=r"Password: ?$", timeout_s=15, cursor=w["cursor"])
            if r["matched"]:
                break
        else:
            raise Fail("no Password: prompt")
        await self.call("serial_write", text=password)
        await self.expect(r"\$ ?$", 60)

    async def run(self, command: str, regex: str) -> str:
        w, _ = await self.call("serial_write", text=command)
        r = await self.expect(regex, 60, cursor=w["cursor"])
        return r["match"]


async def check_image(client: Client, image: str, out: Path) -> None:
    s = Session(client, image, out)
    t0 = time.monotonic()
    info, _ = await s.call("vm_create", image=image, name="acc")
    s.vm = info["id"]
    cred = info["credentials"]
    log(image, f"created {s.vm} ({info.get('memory_mb')} MB)")
    try:
        if info.get("luks"):
            passphrase = info["luks_passphrase"]
            await s.expect(r"(?i)(enter passphrase for disk|please unlock disk)", 180)
            await s.shot("luks-prompt")
            await s.call("serial_write", text=passphrase)
            log(image, f"LUKS unlocked after {time.monotonic() - t0:.0f}s")

        if "-kde" in image:
            # SDDM comes up on the screen; the serial getty runs in parallel.
            r, _ = await s.call("vm_wait_ready", target="greeter", timeout_s=400)
            if not r["reached"]:
                raise Fail(f"greeter not reached: {r}")
            log(image, f"greeter ready after {r['elapsed_s']}s (boot_state {r['boot_state']})")
            for attempt in range(3):
                r, _ = await s.call("wait_screen_stable", timeout_s=120, stable_s=3, require_content=True)
                log(image, f"screen stable={r['stable']} content_ratio={r['content_ratio']} black={r['black']}")
                await s.shot(f"sddm-{attempt}")
                # A click wakes Breeze's idle clock view; the password field of the only user has focus.
                await s.call("left_click", x=640, y=400)
                await asyncio.sleep(2)
                await s.call("type", text=cred["password"] + "\n")
                r, _ = await s.call("vm_wait_ready", target="desktop", timeout_s=90)
                if r["reached"]:
                    break
                log(image, f"login attempt {attempt + 1} did not start a session, retrying")
            else:
                raise Fail("no graphical session for the image user")
            info, _ = await s.call("vm_info")
            if info["boot_state"] != "desktop":
                raise Fail(f"boot_state {info['boot_state']!r} != 'desktop'")
            sessions = f"desktop reached after login, boot_state={info['boot_state']}"
            await s.call("wait_screen_stable", timeout_s=90, stable_s=3)
            await s.shot("desktop")
            log(image, f"graphical session: {sessions.strip()}")
        else:
            await s.serial_login(cred["user"], cred["password"])
            os_id = await s.run(". /etc/os-release; echo OSID=$ID", r"OSID=\w+")
            size = await s.run("echo ROOT=$(df -BG --output=size / | tail -1 | tr -d ' ')", r"ROOT=\d+G")
            log(image, f"logged in on serial: {os_id}, {size}")
            refresh = ("sudo apt-get update -qq" if "debian" in image else "sudo pacman -Sy --noconfirm >/dev/null")
            # $((40+2)) keeps the echoed command line itself from matching the result pattern
            w, _ = await s.call("serial_write", text=f"{refresh} && echo PKG$((40+2))ok || echo PKG$((40+2))fail")
            r = await s.expect(r"PKG42(ok|fail)", 300, cursor=w["cursor"])
            if r["match"] != "PKG42ok":
                raise Fail("package manager cannot refresh its database (network/sources/keyring)")
            log(image, "package manager works (network + sources)")
            if "-luks" in image:
                await s.run("lsblk -no TYPE $(findmnt -no SOURCE /) | sed 's/^/ROOTTYPE=/'", r"ROOTTYPE=crypt")
                log(image, "root is on dm-crypt")
            await s.shot("console")
        log(image, f"PASSED in {time.monotonic() - t0:.0f}s")
    finally:
        await s.call("vm_destroy")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("images", nargs="*")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()
    images = args.images or sorted(p.name[:-5] for p in POOL.glob("*.json") if "@" not in p.name)
    out = args.out or Path(tempfile.mkdtemp(prefix="qemu-lab-acceptance-"))
    out.mkdir(parents=True, exist_ok=True)

    tmp = Path(tempfile.mkdtemp(prefix="qemu-lab-acc-state-"))
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        port = sk.getsockname()[1]
    cfg = tmp / "cfg"
    cfg.mkdir()
    (cfg / "config.toml").write_text(f"http_port = {port}\nmin_free_disk_mb = 2048\n")
    daemon = subprocess.Popen(
        [sys.executable, "-m", "mcp_qemu_lab.cli", "--pool", str(POOL), "--state-dir", str(tmp / "state"), "serve"],
        env={**os.environ, "QEMU_LAB_CONFIG_DIR": str(cfg)},
        stdout=open(tmp / "daemon.log", "ab"), stderr=subprocess.STDOUT)
    try:
        for _ in range(200):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        tokens = TokenStore(cfg / "tokens.json")
        url = f"http://127.0.0.1:{port}/mcp"

        async def one(image: str) -> tuple[str, str | None]:
            token = tokens.create(f"t-{image}"[:32])  # one tenant per image = one agent each
            http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=900)
            try:
                async with Client(streamable_http_client(url, http_client=http)) as c:
                    await check_image(c, image, out)
                return image, None
            except Exception as e:  # noqa: BLE001 - report per image
                while isinstance(e, BaseExceptionGroup) and e.exceptions:
                    e = e.exceptions[0]  # show the real cause, not "unhandled errors in a TaskGroup"
                log(image, f"FAILED: {type(e).__name__}: {e}")
                return image, f"{type(e).__name__}: {e}"

        print(f"acceptance: {len(images)} images in parallel, screenshots in {out}", flush=True)
        results = await asyncio.gather(*(one(i) for i in images))
    finally:
        daemon.send_signal(signal.SIGTERM)
        daemon.wait(30)
    failed = [(i, e) for i, e in results if e]
    print("\nRESULT:", "ALL PASSED" if not failed else f"{len(failed)} FAILED")
    for i, e in results:
        print(f"  {'FAIL' if e else 'ok  '} {i}" + (f": {e}" if e else ""))
    if failed:
        print(f"daemon log: {tmp / 'daemon.log'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
