"""guest_exec timeouts keep the output; guest_exec_status / guest_exec_kill. pytest -m integration -s"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from mcp_qemu_lab.api import Api
from mcp_qemu_lab.config import Config
from mcp_qemu_lab.manager import Manager

pytestmark = pytest.mark.integration
POOL = Path(os.environ.get("QEMU_LAB_TEST_POOL", Path(__file__).resolve().parent.parent / "pool"))
IMAGE = os.environ.get("QEMU_LAB_TEST_IMAGE", "debian-minimal")


@pytest.mark.skipif(not (POOL / f"{IMAGE}.qcow2").exists(), reason="pool image missing")
async def test_guest_exec_timeout_status_kill(tmp_path):
    m = Manager(Config(pool_dir=POOL, state_dir=tmp_path / "state", config_dir=tmp_path / "cfg"))
    await m.start()
    api = Api(m)
    try:
        info = await api.vm_create("t", IMAGE, name="x", wait_ready="login")
        assert info["ready"]["reached"], info
        png = await api.screenshot("t", "x")
        assert png["stale"] is False and (png["width"], png["height"]) == (1280, 800)

        r = await api.guest_exec("t", "x", "echo out; echo err >&2; cat; exit 3", stdin="from-stdin")
        assert (r["exit_code"], r["stdout"], r["stderr"]) == (3, "out\nfrom-stdin", "err\n"), r

        r = await api.guest_exec("t", "x", "echo start; sleep 6; echo end", timeout_s=2)
        assert r["timed_out"] and not r["exited"] and r["stdout"] == "start\n" and r["pid"], r
        pid = r["pid"]
        for _ in range(20):
            await asyncio.sleep(1)
            st = await api.guest_exec_status("t", "x", pid)
            if st["exited"]:
                break
        assert st["exited"] and st["exit_code"] == 0 and st["stdout"] == "start\nend\n", st
        print("\ntimeout keeps output:", r["stdout"].strip(), "→", st["stdout"].split())

        r = await api.guest_exec("t", "x", "echo running; sleep 300", timeout_s=1)
        k = await api.guest_exec_kill("t", "x", r["pid"])
        assert k["exited"] and k["stdout"] == "running\n" and (k.get("signal") or k.get("exit_code")), k
        leftovers = await api.guest_exec("t", "x", "ls /run/qemu-lab/exec | wc -l; pgrep -c -x sleep || true")
        assert leftovers["stdout"].split() == ["1", "0"], leftovers  # only this command's own dir
        print("kill:", k)

        r = await api.guest_exec("t", "x", "sleep 2; echo bg-done", background=True)
        assert set(r) >= {"pid", "started"}, r
        await asyncio.sleep(4)
        st = await api.guest_exec_status("t", "x", r["pid"])
        assert st["exited"] and st["stdout"] == "bg-done\n", st

        # file write: new files 0644 (QGA alone gives 0666), parents, owner
        user = info["credentials"]["user"]
        with pytest.raises(Exception, match="create_parents"):
            await api.guest_file_write("t", "x", "/home/x/no/such/dir/f", "data")
        await api.guest_file_write("t", "x", "/opt/new/dir/conf", "a=1\n", create_parents=True)
        await api.guest_file_write("t", "x", f"/home/{user}/pkg/PKGBUILD", "x", create_parents=True, owner="user")
        await api.guest_file_write("t", "x", "/usr/local/bin/tool", "#!/bin/sh\necho hi\n", mode="0755")
        r = await api.guest_exec("t", "x", f"stat -c '%a %U %n' /opt/new/dir/conf /home/{user}/pkg/PKGBUILD "
                                           "/usr/local/bin/tool; /usr/local/bin/tool")
        assert r["stdout"].splitlines() == ["644 root /opt/new/dir/conf", f"644 {user} /home/{user}/pkg/PKGBUILD",
                                            "755 root /usr/local/bin/tool", "hi"], r
        print("file write modes/owner:", r["stdout"].splitlines()[:3])
    finally:
        await m.destroy_all()
        await m.stop()
