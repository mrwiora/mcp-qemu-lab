"""End-to-end: real daemon process, two tenants talking MCP over HTTP with their own tokens.

Run with: pytest -m integration -s tests/test_e2e_mcp.py
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from mcp_qemu_lab.auth import TokenStore
from mcp_qemu_lab.screen import png_size

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parent.parent
POOL = Path(os.environ.get("QEMU_LAB_TEST_POOL", ROOT / "pool"))
IMAGE = os.environ.get("QEMU_LAB_TEST_IMAGE", "debian-minimal")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Daemon:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.port = free_port()
        self.cfg_dir = tmp / "cfg"
        self.cfg_dir.mkdir()
        self.share = tmp / "share"
        (self.share / "bin").mkdir(parents=True)
        (self.share / "bin" / "tool").write_bytes(os.urandom(300_000))
        (tmp / "outside").write_text("secret")
        (self.share / "escape").symlink_to(tmp / "outside")
        (self.cfg_dir / "config.toml").write_text(
            f"http_port = {self.port}\ntenant_max_ram_mb = 2048\nmin_free_disk_mb = 0\n"
            f"[shares.app]\npath = \"{self.share}\"\n")
        self.state = tmp / "state"
        self.proc: subprocess.Popen | None = None

    def start(self) -> None:
        env = {**os.environ, "QEMU_LAB_CONFIG_DIR": str(self.cfg_dir)}
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "mcp_qemu_lab.cli", "--pool", str(POOL), "--state-dir", str(self.state), "serve"],
            env=env, stdout=open(self.tmp / "daemon.log", "ab"), stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.2).close()
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError((self.tmp / "daemon.log").read_text())

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            self.proc.wait(15)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    def client(self, token: str) -> Client:
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=600)
        return Client(streamable_http_client(self.url, http_client=http))


async def tool(client: Client, name: str, /, **args):
    res = await client.call_tool(name, args)
    texts = [c.text for c in res.content if getattr(c, "type", "") == "text"]
    images = [c for c in res.content if getattr(c, "type", "") == "image"]
    return res.is_error, texts, images


def qemu_pids(state: Path) -> list[int]:
    out = []
    for p in Path("/proc").iterdir():
        if p.name.isdigit():
            try:
                cmd = (p / "cmdline").read_bytes()
                if str(state).encode() in cmd and b"process=qemu-lab-" in cmd:
                    out.append(int(p.name))
            except OSError:
                pass
    return out


@pytest.mark.skipif(not (POOL / f"{IMAGE}.qcow2").exists(), reason=f"pool image {IMAGE} missing")
async def test_two_tenants_over_http(tmp_path):
    d = Daemon(tmp_path)
    d.start()
    try:
        tokens = TokenStore(d.cfg_dir / "tokens.json")
        tok_a, tok_b = tokens.create("alice"), tokens.create("bob")

        async with httpx2.AsyncClient() as h:
            r = await h.post(d.url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert r.status_code == 401
            r = await h.post(d.url, json={}, headers={"Authorization": "Bearer wrong"})
            assert r.status_code == 401

        async with d.client(tok_a) as alice, d.client(tok_b) as bob:
            names = {t.name for t in (await alice.list_tools()).tools}
            assert {"vm_create", "screenshot", "serial_expect", "left_click", "type", "guest_exec"} <= names
            assert not any("qmp" in n or "monitor" in n for n in names)
            err, (images,), _ = await tool(alice, "images_list")
            assert not err and IMAGE in [i["name"] for i in json.loads(images)]

            # both tenants create a VM from the same shared base image, in parallel
            t0 = time.monotonic()
            (ea, ta, _), (eb, tb, _) = await asyncio.gather(tool(alice, "vm_create", image=IMAGE, name="box"),
                                                            tool(bob, "vm_create", image=IMAGE, name="box"))
            assert not ea and not eb, (ta, tb)
            va, vb = json.loads(ta[0]), json.loads(tb[0])
            print(f"\nparallel create: {time.monotonic() - t0:.1f}s ids {va['id']} {vb['id']}")
            assert va["id"] != vb["id"] and va["credentials"]["user"]

            # parallel serial + screenshots on both VMs
            results = await asyncio.gather(
                tool(alice, "serial_expect", vm="box", regex=r"login: ?$", timeout_s=180),
                tool(bob, "serial_expect", vm="box", regex=r"login: ?$", timeout_s=180))
            for err, texts, _ in results:
                assert not err and json.loads(texts[0])["matched"], texts
            print(f"both at login prompt after {time.monotonic() - t0:.1f}s")
            (_, ta, ia), (_, tb, ib) = await asyncio.gather(tool(alice, "screenshot", vm="box"),
                                                            tool(bob, "screenshot", vm=vb["id"]))
            assert png_size(base64.b64decode(ia[0].data)) == (1280, 800) and "1280x800" in ta[0]
            assert len(ib) == 1

            # serial interaction through MCP
            await asyncio.sleep(2)
            err, (w,), _ = await tool(alice, "serial_write", vm="box", text="root")
            await tool(alice, "serial_expect", vm="box", regex="Password", timeout_s=30)
            await tool(alice, "serial_write", vm="box", text="root")
            await tool(alice, "serial_expect", vm="box", regex=r"# ?$", timeout_s=30)
            err, (w,), _ = await tool(alice, "serial_write", vm="box", text="echo mcp-$((20+22))")
            err, (m,), _ = await tool(alice, "serial_expect", vm="box", regex=r"mcp-(\d+)",
                                      cursor=json.loads(w)["cursor"])
            assert json.loads(m)["groups"] == ["42"]

            # host capabilities + readiness + binary file transfer
            _, (hi,), _ = await tool(alice, "host_info")
            hi = json.loads(hi)
            assert hi["shares"] == [{"name": "app", "readonly": True}] and str(d.share) not in json.dumps(hi)
            assert hi["kvm"] is True and "tpm" in hi and hi["lab_networks"] is True
            err, (txt,), _ = await tool(alice, "vm_info", vm="box")
            info = json.loads(txt)
            if info["boot_state"] != "agent_ready":
                err, (txt,), _ = await tool(alice, "guest_exec", vm="box", command="true", wait_agent_s=120)
                assert not err, txt
            blob = os.urandom(1_500_000)  # > 1 chunk, not UTF-8
            err, (txt,), _ = await tool(alice, "guest_file_write", vm="box", path="/root/blob", mode="0755",
                                        content=base64.b64encode(blob).decode(), encoding="base64")
            assert not err and json.loads(txt)["written"] == len(blob), txt
            err, (txt,), _ = await tool(alice, "guest_exec", vm="box",
                                        command="sha256sum /root/blob; stat -c %a /root/blob")
            out = json.loads(txt)["stdout"]
            assert hashlib.sha256(blob).hexdigest() in out and "755" in out, out
            err, (txt,), _ = await tool(alice, "guest_file_read", vm="box", path="/root/blob", max_bytes=2_000_000)
            r = json.loads(txt)
            assert r["encoding"] == "base64" and base64.b64decode(r["content"]) == blob
            err, (txt,), _ = await tool(alice, "guest_copy_from_share", vm="box", share="app", path="bin/tool",
                                        dest="/usr/local/bin/tool", mode="0755")
            assert not err, txt
            err, (txt,), _ = await tool(alice, "guest_exec", vm="box", command="sha256sum /usr/local/bin/tool")
            assert hashlib.sha256((d.share / "bin" / "tool").read_bytes()).hexdigest() in json.loads(txt)["stdout"]
            for bad in ("../outside", "escape"):
                err, (txt,), _ = await tool(alice, "guest_copy_from_share", vm="box", share="app", path=bad,
                                            dest="/tmp/x")
                assert err and "escapes" in txt, txt
            print("binary transfer + share copy: ok")

            # isolation: bob cannot see or touch alice's VM, even by id
            err, (txt,), _ = await tool(bob, "vm_info", vm=va["id"])
            assert err and "no such VM" in txt
            err, (txt,), _ = await tool(bob, "vm_destroy", vm=va["id"])
            assert err and "no such VM" in txt
            err, (txt,), _ = await tool(bob, "screenshot", vm=va["id"])
            assert err
            _, (lst,), _ = await tool(bob, "vm_list")
            assert [v["id"] for v in json.loads(lst)] == [vb["id"]]

            # admission control: optional per-tenant RAM cap (2048 MB; one VM uses 1536 MB)
            err, (txt,), _ = await tool(alice, "vm_create", image=IMAGE)
            assert err and "RAM cap" in txt and "request needs" in txt, txt
            print("admission control:", txt)

            # daemon restart: VMs keep running and are re-attached
            pids_before = sorted(qemu_pids(d.state))
            d.stop()
            assert len(pids_before) == 2 and sorted(qemu_pids(d.state)) == pids_before
            d.start()

        async with d.client(tok_a) as alice, d.client(tok_b) as bob:
            _, (lst,), _ = await tool(alice, "vm_list")
            assert [v["id"] for v in json.loads(lst)] == [va["id"]]
            err, (w,), _ = await tool(alice, "serial_write", vm="box", text="echo again-$((1+1))")
            err, (m,), _ = await tool(alice, "serial_expect", vm="box", regex=r"again-2",
                                      cursor=json.loads(w)["cursor"], timeout_s=20)
            assert json.loads(m)["matched"]
            for c in (alice, bob):
                err, _, _ = await tool(c, "vm_destroy", vm="box")
                assert not err
            _, (lst,), _ = await tool(alice, "vm_list")
            assert json.loads(lst) == []
        assert qemu_pids(d.state) == []
        assert list((d.state / "vms").iterdir()) == []
    finally:
        d.stop()
        for pid in qemu_pids(d.state):  # never leave strays behind
            os.kill(pid, signal.SIGKILL)
