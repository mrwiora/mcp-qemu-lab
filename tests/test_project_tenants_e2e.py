"""Two stdio proxies in different project directories = two tenants. pytest -m integration -s"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

from mcp_qemu_lab.api import SocketClient
from mcp_qemu_lab.project import tenant_for
from test_e2e_mcp import POOL, Daemon, qemu_pids, tool  # noqa: E402

pytestmark = pytest.mark.integration
IMAGE = os.environ.get("QEMU_LAB_TEST_IMAGE", "debian-minimal")
QEMU_LAB = Path(sys.executable).parent / "qemu-lab"


def proxy(d: Daemon, cwd: Path, pane: str) -> Client:
    env = {**os.environ, "QEMU_LAB_STATE_DIR": str(d.state), "QEMU_LAB_CONFIG_DIR": str(d.cfg_dir),
           "HERDR_PANE_ID": pane}
    env.pop("CLAUDE_PROJECT_DIR", None)
    return Client(StdioServerParameters(command=str(QEMU_LAB), args=["mcp-stdio", "--tenant", "auto"],
                                        env=env, cwd=str(cwd)))


async def ok(c, name, /, **args):
    err, texts, _ = await tool(c, name, **args)
    assert not err, f"{name}: {texts}"
    return json.loads(texts[-1])


@pytest.mark.skipif(not (POOL / f"{IMAGE}.qcow2").exists(), reason=f"pool image {IMAGE} missing")
async def test_projects_are_separate_tenants(tmp_path):
    projects = []
    for name in ("app", "app"):  # same basename, different places
        root = tmp_path / f"p{len(projects)}" / name
        (root / "src").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        projects.append(root.resolve())
    d = Daemon(tmp_path)
    d.start()
    try:
        async with proxy(d, projects[0] / "src", "pane-A") as a, proxy(d, projects[1], "pane-B") as b:
            ta, tb = (await ok(a, "capacity"))["tenant"]["name"], (await ok(b, "capacity"))["tenant"]["name"]
            assert ta == tenant_for(projects[0]) and tb == tenant_for(projects[1]) and ta != tb
            va = await ok(a, "vm_create", image=IMAGE, name="box", memory_mb=512)
            assert va["owner"]["project"] == str(projects[0]) and va["owner"]["pane"] == "pane-A" and va["mine"]
            assert await ok(b, "vm_list") == []
            err, (txt,), _ = await tool(b, "vm_info", vm=va["id"])
            assert err and "no such VM" in txt
            vb = await ok(b, "vm_create", image=IMAGE, name="box", memory_mb=512)  # same name, other tenant
            assert [v["id"] for v in await ok(a, "vm_list")] == [va["id"]]
            assert [v["id"] for v in await ok(b, "vm_list")] == [vb["id"]]
            admin = await SocketClient(d.state / "daemon.sock").call("vm_list")
            assert {(v["tenant"], v["owner"]["pane"]) for v in admin} == {(ta, "pane-A"), (tb, "pane-B")}
            out = subprocess.run([str(QEMU_LAB), "--state-dir", str(d.state), "ls"], capture_output=True, text=True,
                                 env={**os.environ, "QEMU_LAB_CONFIG_DIR": str(d.cfg_dir)}).stdout
            print("\n" + out)
            assert ta in out and tb in out and "pane-A" in out
            await ok(a, "vm_destroy_mine")
            await ok(b, "vm_destroy_mine")
        assert qemu_pids(d.state) == []
        log = (tmp_path / "daemon.log").read_text()
        assert log.count("MCP session stdio-") >= 2, log[-1500:]  # both proxies signalled their end
    finally:
        d.stop()
        for pid in qemu_pids(d.state):
            os.kill(pid, signal.SIGKILL)
