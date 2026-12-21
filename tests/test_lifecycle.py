import time

import pytest

from mcp_qemu_lab import dhcp
from mcp_qemu_lab.api import CALLER, Api
from mcp_qemu_lab.config import Config
from mcp_qemu_lab.labnet import LabNet, LabNetError, LabNetRegistry, Switch
from mcp_qemu_lab.lifecycle import expiry_reason, idle_expires_in
from mcp_qemu_lab.manager import Manager, NotFound
from mcp_qemu_lab.qemu import VMSpec, build_cmdline, nat_mac
from mcp_qemu_lab.vm import VM, VMError

T0 = 1_000_000.0


def reason(now, **kw):
    args = dict(now=now, expires_at=T0 + 3600, persist=False, last_activity=T0, idle_s=1800,
                session_ended_at=None, grace_s=300)
    args.update(kw)
    return expiry_reason(**args)


def test_expiry_rules_with_fake_clock():
    assert reason(T0 + 60) is None
    assert "idle" in reason(T0 + 1800)
    assert reason(T0 + 1800, persist=True) is None  # persistent: no idle timeout
    assert reason(T0 + 3600, persist=True) == "TTL reached"
    assert reason(T0 + 200, session_ended_at=T0 + 100) is None  # inside the grace period
    assert "session" in reason(T0 + 400, session_ended_at=T0 + 100)
    assert reason(T0 + 400, session_ended_at=T0 + 100, persist=True) is None
    assert idle_expires_in(now=T0 + 600, persist=False, last_activity=T0, idle_s=1800) == 1200
    assert idle_expires_in(now=T0, persist=True, last_activity=T0, idle_s=1800) is None


class FakeVM(VM):
    async def destroy(self):
        self.destroyed = True


def fake(m, vm_id, tenant, session, persist=False):
    spec = VMSpec(vm_id=vm_id, dir=str(m.store.vm_dir(vm_id)))
    meta = {"id": vm_id, "name": vm_id, "tenant": tenant, "spec": spec.to_dict(), "expires_at": time.time() + 3600,
            "persist": persist, "owner": {"session": session, "client": "test/1"}}
    vm = FakeVM(meta, m.store)
    vm.save_meta = lambda: None
    m.vms[vm_id] = vm
    return vm


@pytest.fixture
def m(tmp_path):
    return Manager(Config(pool_dir=tmp_path / "p", state_dir=tmp_path / "s", config_dir=tmp_path / "c",
                          idle_minutes=30, session_grace_minutes=5))


async def test_reap_idle_and_session_end(m):
    now = time.time()
    fake(m, "a", "t", "s1")
    b = fake(m, "b", "t", "s2")
    fake(m, "p", "t", "s1", persist=True)
    m.session_seen("s1")
    m.session_seen("s2")
    m.session_ended("s1")
    assert await m.reap(now + 60) == []  # grace period
    done = dict(await m.reap(now + 301))
    assert list(done) == ["a"] and "session" in done["a"]  # p is persistent, b's session is alive
    b.last_activity = now - 1801
    assert [d[0] for d in await m.reap(now)] == ["b"]
    assert list(m.vms) == ["p"]
    with pytest.raises(NotFound, match="destroyed 0 min ago: no tool call"):
        m.get("t", "b")


async def test_shutdown_does_not_count_as_session_end(m):
    fake(m, "a", "t", "s1")
    await m.begin_shutdown()
    m.session_ended("s1")
    assert m.ended_sessions == {}


async def test_mine_adoption_and_destroy_mine(m):
    api = Api(m)
    fake(m, "a1", "t", "s1")
    fake(m, "a2", "t", "s1")
    fake(m, "b1", "t", "s2")
    fake(m, "old", "t", None)  # created before session tracking (re-attached)
    m.destroy = lambda tenant, ref: _drop(m, ref)
    for s in ("s1", "s2"):
        m.session_seen(s)
    tok = CALLER.set({"session": "s1", "client": "c"})
    try:
        mine = {v["id"]: v["mine"] for v in await api.vm_list("t")}
        assert mine == {"a1": True, "a2": True, "b1": False, "old": False}
        api._vm("t", "b1")  # touching another live session's VM does not steal it
        assert m.vms["b1"].meta["owner"]["session"] == "s2"
        api._vm("t", "old")  # an orphan is adopted by the first session that uses it
        assert m.vms["old"].meta["owner"]["session"] == "s1"
        r = await api.vm_destroy_mine("t")
        assert sorted(x["id"] for x in r["destroyed"]) == ["a1", "a2", "old"] and list(m.vms) == ["b1"]
        assert [v["id"] for v in await api.vm_list("t", mine_only=True)] == []
    finally:
        CALLER.reset(tok)


async def _drop(m, ref):
    m.vms.pop(ref)
    return ref


def test_nat_mac_unique_and_in_cmdline():
    assert nat_mac("aaaa0001") != nat_mac("aaaa0002") and nat_mac("x").startswith("52:54:00:")
    argv = build_cmdline(VMSpec(vm_id="x", dir="/s", ovmf_code="/fw", nat_mac=nat_mac("x")))
    assert f"virtio-net-pci,netdev=net0,mac={nat_mac('x')}" in argv
    assert "virtio-net-pci,netdev=net0" in build_cmdline(VMSpec(vm_id="x", dir="/s", ovmf_code="/fw"))


class Port:
    def __init__(self):
        self.frames = []

    def send(self, f):
        self.frames.append(f)


def test_static_lab_network_forwards_dhcp_instead_of_answering(tmp_path):
    (tmp_path / "1").mkdir()
    net = LabNet(tmp_path / "1", "t", "fw", 1, dhcp=False)
    sw = Switch(net)
    a, b = Port(), Port()
    sw.ports = {a, b}
    sw.handle_frame(a, dhcp.build_request(bytes.fromhex("525401aaaaaa"), dhcp.DISCOVER))
    assert a.frames == [] and len(b.frames) == 1  # flooded like any broadcast (a VM may run its own DHCP)


async def test_lab_dhcp_decided_by_first_member(tmp_path):
    reg = LabNetRegistry(tmp_path / "labnets")
    try:
        await reg.get_or_create("t", "fw", dhcp=False)
        with pytest.raises(LabNetError, match="lab_dhcp=false"):
            await reg.get_or_create("t", "fw", dhcp=True)
        assert (await reg.get_or_create("t", "fw", dhcp=False)).dhcp is False
    finally:
        await reg.stop()


def test_owner_resolution(tmp_path):
    from mcp_qemu_lab.store import Store
    spec = VMSpec(vm_id="x", dir=str(tmp_path / "x"))
    vm = VM({"id": "x", "name": "x", "tenant": "t", "spec": spec.to_dict(), "expires_at": 0,
             "manifest": {"user": "tester"}}, Store(tmp_path))
    assert vm.resolve_owner("user") == "tester:" and vm.resolve_owner("root") == "root:root"
    assert vm.resolve_owner("www-data:adm") == "www-data:adm" and vm.resolve_owner(None) is None
    for bad in ("../x", "a b", "a;rm"):
        with pytest.raises(VMError):
            vm.resolve_owner(bad)


async def test_blocking_exec_limit(m):
    api = Api(m)
    with pytest.raises(VMError, match="background=true"):
        await api.guest_exec("t", "nope", "make", timeout_s=1500)


async def test_stdio_session_hold_signals_end_when_proxy_dies(m, tmp_path):
    import asyncio
    import json as _json

    from mcp_qemu_lab.api import serve_socket
    sock = tmp_path / "api.sock"
    server = await serve_socket(Api(m), sock)
    try:
        reader, writer = await asyncio.open_unix_connection(str(sock))
        writer.write(_json.dumps({"method": "session_hold", "params": {"session": "stdio-abc"}}).encode() + b"\n")
        assert _json.loads(await reader.readline())["ok"]
        assert "stdio-abc" in m.live_sessions and "stdio-abc" not in m.ended_sessions
        writer.close()  # the proxy process went away (any way, even SIGKILL)
        for _ in range(50):
            if "stdio-abc" in m.ended_sessions:
                break
            await asyncio.sleep(0.02)
        assert "stdio-abc" in m.ended_sessions
    finally:
        server.close()
