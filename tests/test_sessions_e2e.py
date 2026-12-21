"""Session ownership, ephemeral VMs and graceful daemon restart over real MCP/HTTP.

pytest -m integration -s tests/test_sessions_e2e.py
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import time

import pytest

from mcp_qemu_lab.auth import TokenStore
from test_e2e_mcp import POOL, Daemon, qemu_pids, tool  # noqa: E402

pytestmark = pytest.mark.integration
IMAGE = os.environ.get("QEMU_LAB_TEST_IMAGE", "debian-minimal")


async def ok(client, name, /, **args):
    err, texts, images = await tool(client, name, **args)
    assert not err, f"{name}: {texts}"
    return json.loads(texts[-1]) if texts else None


@pytest.mark.skipif(not (POOL / f"{IMAGE}.qcow2").exists(), reason=f"pool image {IMAGE} missing")
async def test_sessions_ephemeral_vms_and_graceful_restart(tmp_path):
    d = Daemon(tmp_path)
    cfg = d.cfg_dir / "config.toml"
    cfg.write_text("session_grace_minutes = 0\n"  # top-level keys must precede the [shares.*] table
                   + cfg.read_text().replace("tenant_max_ram_mb = 2048", "tenant_max_ram_mb = 0"))
    d.start()
    try:
        token = TokenStore(d.cfg_dir / "tokens.json").create("alice")
        async with d.client(token) as a:
            async with d.client(token) as b:
                a1, b1, bp = await asyncio.gather(
                    ok(a, "vm_create", image=IMAGE, name="a1", label="from A"),
                    ok(b, "vm_create", image=IMAGE, name="b1"),
                    ok(b, "vm_create", image=IMAGE, name="bp", persist=True, wait_for_agent=True))
                assert a1["mine"] and a1["owner"]["label"] == "from A" and a1["owner"]["session"]
                assert a1["owner"]["session"] != b1["owner"]["session"] and bp["persist"]
                assert a1["expires_in_minutes"] <= 60 and a1["idle_expires_in_minutes"] > 29
                seen = {v["name"]: v["mine"] for v in await ok(a, "vm_list")}
                assert seen == {"a1": True, "b1": False, "bp": False}, seen
                assert [v["name"] for v in await ok(a, "vm_list", mine_only=True)] == ["a1"]
                r = await ok(a, "vm_destroy_mine")
                assert [x["name"] for x in r["destroyed"]] == ["a1"]
                assert sorted(v["name"] for v in await ok(b, "vm_list")) == ["b1", "bp"]
            # B closed its session (HTTP DELETE): b1 goes after the (0 min) grace, bp is persistent
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                names = sorted(v["name"] for v in await ok(a, "vm_list"))
                if names == ["bp"]:
                    break
                await asyncio.sleep(2)
            assert names == ["bp"], names
            err, (txt,), _ = await tool(a, "vm_info", vm="b1")
            assert err and "session that created it ended" in txt, txt
            print("\nsession end destroyed b1, kept bp; vm_info(b1):", txt)

            # graceful restart: a long blocking guest_exec gets a proper result, not an HTTP 500
            call = asyncio.create_task(tool(a, "guest_exec", vm="bp", timeout_s=120,
                                            command="echo begin; sleep 25; echo done"))
            await asyncio.sleep(4)
            t0 = time.monotonic()
            d.proc.send_signal(signal.SIGTERM)
            err, texts, _ = await asyncio.wait_for(call, 30)
            assert not err, texts
            r = json.loads(texts[-1])
            assert r["interrupted"] and r["pid"] and r["stdout"] == "begin\n" and "restarting" in r["hint"], r
            d.proc.wait(20)
            print(f"interrupted after {time.monotonic() - t0:.1f}s:", r)
        log = (tmp_path / "daemon.log").read_text()
        assert "Traceback" not in log and "CancelledError" not in log, log[-2000:]
        assert d.proc.returncode == 0

        d.start()
        async with d.client(token) as c:
            info = await ok(c, "vm_info", vm="bp")  # adopted by the new session (old one is gone)
            assert info["mine"] and info["persist"]
            for _ in range(30):
                st = await ok(c, "guest_exec_status", vm="bp", pid=r["pid"])
                if st["exited"]:
                    break
                await asyncio.sleep(1)
            assert st["exited"] and st["exit_code"] == 0 and st["stdout"] == "begin\ndone\n", st
            print("after restart guest_exec_status:", st)
            await ok(c, "vm_destroy_mine")
        assert qemu_pids(d.state) == []
    finally:
        d.stop()
        for pid in qemu_pids(d.state):
            os.kill(pid, signal.SIGKILL)
