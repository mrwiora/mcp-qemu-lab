"""labtest end to end with real VMs, a private daemon and the real front-ends (CLI and stdio proxy).

pytest -m integration -s tests/test_labtest_integration.py
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

from mcp_qemu_lab.api import SocketClient
from mcp_qemu_lab.labtest.results import validate_record
from mcp_qemu_lab.project import project_root, tenant_for

pytestmark = pytest.mark.integration
REPO = Path(__file__).resolve().parent.parent
POOL = REPO / "pool"
QL = Path(sys.executable).parent / "qemu-lab"
SELFTEST = REPO / "tests" / "labtest" / "selftest.yaml"
TENANT = tenant_for(project_root(REPO, env={}))

EXPECTED = {  # selftest result id -> status
    "basic/checks/hostname": "pass", "basic/checks/artifacts": "pass", "basic/checks/no-ignored": "pass",
    "basic/checks/env-arrived": "pass",
    "basic/checks/secret-copied": "pass", "basic/checks/server-up": "pass", "basic/checks/by-ip": "pass",
    "basic/checks/demo/helper works on cli": "pass", "basic/checks/demo/intentional failure": "fail",
    "basic/checks/demo/not applicable here": "skip", "basic/checks/demo/known gap": "todo",
    "basic/checks/demo/measured thing": "pass", "basic/checks/never-runs": "skip",
    "matrix[s]/reach/ping": "pass", "matrix[c]/reach/ping": "pass",
    "matrix[s]/slow/too-slow": "fail", "matrix[c]/slow/too-slow": "fail",
}


def qemu_pids(state: Path) -> list[int]:
    out = []
    for p in Path("/proc").iterdir():
        if p.name.isdigit():
            try:
                cmd = (p / "cmdline").read_bytes()
            except OSError:
                continue
            if str(state).encode() in cmd and b"qemu-system" in cmd:
                out.append(int(p.name))
    return out


class Daemon:
    def __init__(self, tmp: Path):
        self.tmp, self.state, self.cfg = tmp, tmp / "state", tmp / "cfg"
        self.cfg.mkdir(exist_ok=True)
        (self.cfg / "config.toml").write_text("http_enabled = false\nmin_free_disk_mb = 0\n")
        self.env = {**os.environ, "QEMU_LAB_CONFIG_DIR": str(self.cfg), "QEMU_LAB_STATE_DIR": str(self.state)}
        self.env.pop("CLAUDE_PROJECT_DIR", None)
        self.proc = None

    def start(self):
        self.proc = subprocess.Popen([str(QL), "serve"], env=self.env, stdout=open(self.tmp / "daemon.log", "ab"),
                                     stderr=subprocess.STDOUT)
        for _ in range(100):
            if (self.state / "daemon.sock").exists():
                return
            time.sleep(0.1)
        raise RuntimeError((self.tmp / "daemon.log").read_text())

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            self.proc.wait(120)

    def cli(self, *args, timeout=1500) -> subprocess.CompletedProcess:
        return subprocess.run([str(QL), *args], env=self.env, cwd=REPO, capture_output=True, text=True,
                              timeout=timeout)

    def client(self) -> SocketClient:
        return SocketClient(self.state / "daemon.sock", tenant=TENANT)

    def record(self, run_id: str) -> dict:
        return json.loads((self.state / "runs" / run_id / "record.json").read_text())


@pytest.fixture
def daemon(tmp_path):
    d = Daemon(tmp_path)
    d.start()
    yield d
    d.stop()
    for pid in qemu_pids(d.state):
        os.kill(pid, signal.SIGKILL)


def check_selftest_record(d: Daemon, rec: dict) -> None:
    assert validate_record(rec) == [] and rec["verdict"] == "failed" and rec["warnings"] == []
    got = {r["id"]: r["status"] for r in rec["results"] if r["kind"] in ("check", "wait", "tap")}
    assert got == EXPECTED, {k: (got.get(k), v) for k, v in EXPECTED.items() if got.get(k) != v}
    assert rec["summary"] == {"pass": 11, "fail": 3, "skip": 2, "todo": 1, "error": 0}
    files = next(a for a in rec["artifacts"] if a["id"] == "files")
    assert files["files"] == 4  # .gitignore, data.txt, note.txt, tap-demo.sh (no ignored.log, no scratch.tmp)
    by_id = {r["id"]: r for r in rec["results"]}
    assert by_id["basic/checks/server-up"]["measure"]["server_up_s"] > 0
    assert by_id["basic/checks/demo/measured thing"]["measure"] == {"took_ms": 42}
    assert by_id["basic/checks/never-runs"]["reason"] == "prior step 'demo' failed"
    caps = rec["captures"]
    assert caps["secret-gen.TOKEN_ID"] == "tok-srv"
    assert caps["secret-gen.SECRET"] == {"secret": True, "length": 32} and caps["share-secret"]["secret"]
    ev = {e["id"]: e for e in rec["evidence"]}
    text = (d.state / "runs" / rec["run_id"] / ev["env-echo"]["path"]).read_text()
    assert text.startswith("tok-srv") and "[REDACTED]" in text and len(text.strip()) == len("tok-srv\n[REDACTED]")
    assert "note for srv" in (d.state / "runs" / rec["run_id"] / ev["notes"]["path"]).read_text()
    blob = json.dumps(rec)
    assert "/home/" not in blob and "tester" not in blob  # no host paths, no credentials
    rdir = d.state / "runs" / rec["run_id"]
    assert stat.S_IMODE(rdir.stat().st_mode) == 0o700 and not (rdir / "bundle.tar").exists()
    assert {v["id"]: v["image"] for v in rec["vms"]} == {"srv": "debian-minimal", "cli": "arch-minimal"}


@pytest.fixture
def ignored_files():
    """A git-ignored and an excluded file inside the directory artifact: neither may reach the guests."""
    files = [REPO / "tests/labtest/selftest-files/ignored.log", REPO / "tests/labtest/selftest-files/scratch.tmp"]
    for f in files:
        f.write_text("must not be shipped\n")
    yield
    for f in files:
        f.unlink(missing_ok=True)


def test_selftest_via_cli(daemon, tmp_path, ignored_files):
    assert daemon.cli("test", "validate", str(SELFTEST)).returncode == 0
    t0 = time.monotonic()
    r = daemon.cli("test", "run", str(SELFTEST), "--dest", str(tmp_path / "out"))
    print(r.stdout[-1500:], r.stderr[-500:])
    assert r.returncode == 1, r.stdout  # FAILED on purpose
    l0 = next(x for x in r.stdout.splitlines() if x.startswith("labtest "))
    assert "FAILED: 11 pass, 3 fail, 2 skip, 1 todo" in l0, l0
    assert "fail basic/checks/demo/intentional failure" in r.stdout  # live progress names failing TAP points
    run_id = l0.split()[2]
    check_selftest_record(daemon, daemon.record(run_id))
    out = tmp_path / "out"
    assert sorted(p.name for p in out.iterdir()) == ["ctrf.json", "evidence", "junit.xml", "record.json",
                                                    "results.tap"]
    rec = json.loads((out / "record.json").read_text())
    assert rec["evidence"] and sorted(f"evidence/{p.name}" for p in (out / "evidence").iterdir()) == \
        sorted(e["path"] for e in rec["evidence"])
    assert all(stat.S_IMODE((out / e["path"]).stat().st_mode) == 0o600 for e in rec["evidence"])
    assert qemu_pids(daemon.state) == []  # teardown destroyed both VMs
    rep = daemon.cli("test", "report", run_id, "--format", "junit")
    assert rep.returncode == 1 and "<testsuites" in rep.stdout
    print(f"selftest via CLI: {time.monotonic() - t0:.0f}s, {l0}")


async def test_selftest_via_mcp_stdio_proxy(daemon, ignored_files):
    env = {**daemon.env, "HERDR_PANE_ID": "pane-T"}
    dest = REPO / "tests" / "labtest" / ".out-mcp-test"
    shutil.rmtree(dest, ignore_errors=True)
    try:
        async with Client(StdioServerParameters(command=str(QL), args=["mcp-stdio"], env=env, cwd=str(REPO))) as c:
            async def call(name, **args):
                res = await c.call_tool(name, args)
                text = res.content[0].text
                assert not res.is_error, text
                return json.loads(text)
            v = await call("test_validate", path="tests/labtest/selftest.yaml")
            assert v["valid"], v
            bad = await call("test_validate", definition={"apiVersion": "labtest/v1", "name": "x", "vms": []})
            assert not bad["valid"] and bad["errors"][0]["pointer"] == "/vms"
            run = await call("test_run", path="tests/labtest/selftest.yaml", params={"greeting": "hello"})
            cursor, states, live_fails = 0, [], []
            while True:
                st = await call("test_status", run_id=run["run_id"], since_cursor=cursor, wait_s=20)
                states += [e.get("state") for e in st["events"] if e["type"] == "state"]
                live_fails += [f for e in st["events"] if e["type"] == "tap" for f in e.get("failed", [])]
                cursor = st["cursor"]
                if st["done"]:
                    break
            assert st["verdict"] == "failed" and "FAILED: 11 pass, 3 fail" in st["l0"]
            assert states[:3] == ["starting", "booting", "artifacts"], states
            assert live_fails == ["intentional failure"], live_fails
            rep = await call("test_report", run_id=run["run_id"], format="summary", dest="tests/labtest/.out-mcp-test")
            assert {p["id"] for p in rep["problems"] if p["status"] == "fail"} == {
                "basic/checks/demo/intentional failure", "matrix[s]/slow/too-slow", "matrix[c]/slow/too-slow"}
            assert (dest / ".gitignore").read_text() == "*\n" and (dest / "junit.xml").exists()
            git = subprocess.run(["git", "-C", str(REPO), "status", "--porcelain", "tests/labtest"],
                                 capture_output=True, text=True).stdout
            assert ".out-mcp-test" not in git
            check_selftest_record(daemon, daemon.record(run["run_id"]))
            lst = await call("test_list")
            assert lst[0]["id"] == run["run_id"] and lst[0]["verdict"] == "failed"
        print("selftest via MCP:", st["l0"])
    finally:
        shutil.rmtree(dest, ignore_errors=True)


PARAM_DEF = REPO / "tests" / "labtest" / "param-image.yaml"


def check_param_record(rec: dict, image: str, cpus: int, params: dict) -> None:
    validate_record(rec)
    assert rec["verdict"] == "passed", rec["summary"]
    assert rec["definition"]["params"] == params
    vm = rec["vms"][0]
    assert (vm["image"], vm["cpus"], vm["memory_mb"]) == (image, cpus, int(params["memory"]))
    assert vm["image_version"]


async def test_param_image_via_cli_and_mcp(daemon, tmp_path):
    """${param.*} in vms[]: CLI run on arch-minimal, MCP validate/run on debian-minimal; evidence in dest."""
    bad = daemon.cli("test", "validate", str(PARAM_DEF), "--param", "image=debian-minmal")
    assert bad.returncode == 64 and "/vms/0/image" in bad.stderr and "${param.image}" in bad.stderr, bad.stderr
    print(bad.stderr.strip())
    r = daemon.cli("test", "run", str(PARAM_DEF), "--param", "image=arch-minimal", "--dest", str(tmp_path / "o"))
    print(r.stdout[-800:], r.stderr[-300:])
    assert r.returncode == 0, r.stdout + r.stderr
    rec = json.loads((tmp_path / "o" / "record.json").read_text())
    check_param_record(rec, "arch-minimal", 2, {"image": "arch-minimal", "memory": "1536", "cpus": "2"})
    ev = tmp_path / "o" / "evidence" / "os-release.txt"
    assert "ID=arch" in ev.read_text() and stat.S_IMODE(ev.stat().st_mode) == 0o600
    dest = REPO / "tests" / "labtest" / ".out-param-test"
    shutil.rmtree(dest, ignore_errors=True)
    try:
        async with Client(StdioServerParameters(command=str(QL), args=["mcp-stdio"], env=daemon.env,
                                                cwd=str(REPO))) as c:
            async def call(name, **args):
                res = await c.call_tool(name, args)
                text = res.content[0].text
                assert not res.is_error, text
                return json.loads(text)
            v = await call("test_validate", path="tests/labtest/param-image.yaml", params={"cpus": "0"})
            assert not v["valid"] and v["errors"][0]["pointer"] == "/vms/0/cpus" and v["errors"][0]["line"], v
            v = await call("test_validate", path="tests/labtest/param-image.yaml",
                           params={"image": "debian-minimal", "cpus": "1"})
            assert v["valid"] and "note" not in v, v
            run = await call("test_run", path="tests/labtest/param-image.yaml",
                             params={"image": "debian-minimal", "cpus": "1"})
            cursor = 0
            while True:
                st = await call("test_status", run_id=run["run_id"], since_cursor=cursor, wait_s=20)
                cursor = st["cursor"]
                if st["done"]:
                    break
            print("param-image via MCP:", st["l0"])
            await call("test_report", run_id=run["run_id"], dest="tests/labtest/.out-param-test")
            rec = json.loads((dest / "record.json").read_text())
            check_param_record(rec, "debian-minimal", 1, {"image": "debian-minimal", "memory": "1536", "cpus": "1"})
            assert "ID=debian" in (dest / "evidence" / "os-release.txt").read_text()
            assert (dest / ".gitignore").read_text() == "*\n"
    finally:
        shutil.rmtree(dest, ignore_errors=True)
    assert qemu_pids(daemon.state) == []


SMALL = """apiVersion: labtest/v1
name: small
timeout: 10m
vms:
  - {id: one, image: debian-minimal}
suites:
  - id: s
    scenarios:
      - id: c
        steps:
          - id: ok
            check: {vm: one, run: "true"}
          - id: hold
            check: {vm: one, run: "sleep %s", timeout: 10m}
          - id: broken
            check: {vm: one, run: "%s"}
teardown:
  keep_on_failure: %s
"""


def small(tmp_path: Path, name: str, sleep: int, last: str, keep: bool) -> Path:
    p = tmp_path / f"{name}.yaml"
    p.write_text(SMALL % (sleep, last, str(keep).lower()))
    return p


async def wait_state(client, run_id: str, state: str, timeout: float = 300, passes: int = 0) -> dict:
    t = time.monotonic()
    while time.monotonic() - t < timeout:
        st = await client.call("test_status", run_id=run_id)
        if (st["state"] == state and (st.get("summary") or {}).get("pass", 0) >= passes) or st["done"]:
            return st
        await asyncio.sleep(2)
    raise TimeoutError(state)


async def test_cancel_keep_on_failure_isolation_restart_and_drain(daemon, tmp_path):
    c = daemon.client()
    # keep_on_failure: a failing run keeps its VM as an ordinary ownerless VM of the project
    r = daemon.cli("test", "run", str(small(tmp_path, "keep", 1, "false", True)), "-q")
    assert r.returncode == 1, r.stdout + r.stderr
    kept_id = r.stdout.strip().splitlines()[-1].split()[2]
    vms = await c.call("vm_list")
    assert len(vms) == 1 and vms[0]["owner"]["label"] == f"kept from labtest run {kept_id}"
    assert not vms[0]["persist"] and vms[0]["expires_in_minutes"] <= 60

    # a new run destroys the kept VMs first; while active, its VM is read-only for sessions
    r = daemon.cli("test", "run", str(small(tmp_path, "cancel", 600, "true", False)), "--detach")
    run_id = r.stdout.strip()
    await wait_state(c, run_id, "running", passes=1)  # step "ok" passed, "hold" is sleeping
    vms = await c.call("vm_list")
    assert [v["name"] for v in vms] == [f"lt-{run_id}-one"], vms  # kept VM is gone
    await c.call("vm_info", vm=vms[0]["id"])  # read-only works
    with pytest.raises(Exception, match="belongs to active labtest run"):
        await c.call("guest_exec", vm=vms[0]["id"], command="true")
    with pytest.raises(Exception, match="belongs to active labtest run"):
        await c.call("vm_destroy", vm=vms[0]["id"])
    other = SocketClient(daemon.state / "daemon.sock", tenant="someone-else")
    with pytest.raises(Exception, match="no such run"):
        await other.call("test_status", run_id=run_id)
    await c.call("test_cancel", run_id=run_id)
    st = await wait_state(c, run_id, "done")
    rec = daemon.record(run_id)
    assert rec["verdict"] == "aborted" and rec["exit_reason"] == "cancelled", rec["exit_reason"]
    assert {x["id"]: x["status"] for x in rec["results"]}["s/c/ok"] == "pass"
    assert await c.call("vm_list") == [] and qemu_pids(daemon.state) == []
    print("cancel:", st["l0"])

    # unplanned daemon restart during a run → verdict error, VMs cleaned up
    r = daemon.cli("test", "run", str(small(tmp_path, "restart", 600, "true", False)), "--detach")
    run_id = r.stdout.strip()
    await wait_state(c, run_id, "running")
    daemon.stop()
    daemon.start()
    rec = daemon.record(run_id)
    assert rec["verdict"] == "error" and rec["exit_reason"].startswith("daemon restarted"), rec["exit_reason"]
    assert qemu_pids(daemon.state) == []
    print("restart:", rec["exit_reason"])

    # drain: refuses new runs, lets the active one finish, then the daemon exits
    r = daemon.cli("test", "run", str(small(tmp_path, "drain", 5, "true", False)), "--detach")
    run_id = r.stdout.strip()
    await wait_state(c, run_id, "running")
    drain = subprocess.Popen([str(QL), "drain"], env=daemon.env, stdout=subprocess.PIPE, text=True)
    await asyncio.sleep(2)
    refused = daemon.cli("test", "run", str(small(tmp_path, "late", 1, "true", False)), "--detach")
    assert refused.returncode != 0 and "draining" in refused.stderr, refused.stderr
    assert drain.wait(300) == 0
    daemon.proc.wait(30)
    rec = daemon.record(run_id)
    assert rec["verdict"] == "passed", rec
    print("drain:", rec["summary"])
