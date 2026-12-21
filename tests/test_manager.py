import asyncio
import json
import subprocess
import time

import pytest

from mcp_qemu_lab.config import Config
from mcp_qemu_lab.manager import CapacityError, Manager, NotFound
from mcp_qemu_lab.qemu import VMSpec
from mcp_qemu_lab.vm import VM


def cfg_for(tmp_path, **kw):
    return Config(pool_dir=tmp_path / "pool", state_dir=tmp_path / "state", config_dir=tmp_path / "cfg", **kw)


def fake_vm(m, vm_id, tenant, name, mem=1024, cpus=1):
    spec = VMSpec(vm_id=vm_id, dir=str(m.store.vm_dir(vm_id)), memory_mb=mem, cpus=cpus)
    meta = {"id": vm_id, "name": name, "tenant": tenant, "spec": spec.to_dict(), "expires_at": time.time() + 60}
    vm = VM(meta, m.store)
    m.vms[vm_id] = vm
    return vm


async def test_tenant_isolation(tmp_path):
    m = Manager(cfg_for(tmp_path))
    a = fake_vm(m, "aaaa0001", "alice", "web")
    fake_vm(m, "bbbb0001", "bob", "web")
    assert m.get("alice", "web") is a and m.get("alice", "aaaa0001") is a
    with pytest.raises(NotFound):
        m.get("bob", "aaaa0001")  # other tenant's id is invisible
    assert m.get("bob", "web").id == "bbbb0001"
    assert [v.id for v in m.list("alice")] == ["aaaa0001"]
    assert len(m.list(None)) == 2  # admin view


async def test_admission_control_messages(tmp_path):
    m = Manager(cfg_for(tmp_path, tenant_max_vms=2, min_free_disk_mb=0))
    m.host_mem_mb, m.host_cpus = 8192, 2
    fake_vm(m, "a1", "alice", "x", mem=2048)
    fake_vm(m, "a2", "alice", "y", mem=1024)
    assert "already has 2/2 VMs" in m._check_capacity("alice", 512, 1)
    msg = m._check_capacity("bob", 2048, 1)  # 8192-4096 reserve = 4096 limit, 3072 used
    assert msg and "not enough host RAM" in msg and "1024 MB free" in msg and "2 VMs" in msg
    assert "not enough vCPUs" in m._check_capacity("bob", 512, 3)
    assert m._check_capacity("bob", 512, 1) is None
    with pytest.raises(CapacityError, match="pass wait_s"):
        await m._reserve("new", "bob", 4096, 1, wait_s=0)


async def test_reserve_waits_for_capacity(tmp_path):
    m = Manager(cfg_for(tmp_path, min_free_disk_mb=0))
    m.host_mem_mb, m.host_cpus = 6144, 4
    vm = fake_vm(m, "a1", "alice", "x", mem=1536)

    async def free_later():
        await asyncio.sleep(0.3)
        m.vms.pop(vm.id)
        await m._release()

    asyncio.create_task(free_later())
    t = time.monotonic()
    await m._reserve("new", "bob", 1024, 1, wait_s=5)
    assert 0.2 < time.monotonic() - t < 3 and "new" in m._reserved


async def test_reconcile_cleans_dead_and_incomplete(tmp_path):
    cfg = cfg_for(tmp_path)
    m = Manager(cfg)
    incomplete = cfg.vms_dir / "inc00001"
    incomplete.mkdir()
    dead = cfg.vms_dir / "dead0001"
    dead.mkdir()
    spec = VMSpec(vm_id="dead0001", dir=str(dead))
    # a live process whose cmdline does NOT carry the VM marker: PID reuse must not be mistaken for QEMU
    sleeper = subprocess.Popen(["sleep", "30"])
    try:
        (dead / "meta.json").write_text(json.dumps({"id": "dead0001", "name": "d", "tenant": "t",
                                                    "spec": spec.to_dict(), "qemu_pid": sleeper.pid,
                                                    "expires_at": time.time() + 60}))
        await m.reconcile()
        assert not incomplete.exists() and not dead.exists() and m.vms == {}
        assert sleeper.poll() is None  # unrelated process untouched
    finally:
        sleeper.kill()
