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


async def test_admission_control_is_resource_based(tmp_path):
    m = Manager(cfg_for(tmp_path, min_free_disk_mb=0))
    m.host_mem_mb, m.host_cpus = 8192, 8
    for i in range(6):  # no VM count limit: many small VMs fit
        fake_vm(m, f"a{i}", "alice", f"x{i}", mem=256)
    assert m._check_capacity("alice", 512, 1) is None
    msg = m._check_capacity("bob", 4096, 1)  # 8192-4096 reserve = 4096 usable, 1536 committed
    assert "not enough host RAM: request needs 4096 MB, 2560 MB free" in msg and "6 VMs" in msg
    assert "not enough vCPUs: request needs 11, 10 free" in m._check_capacity("bob", 256, 11)
    with pytest.raises(CapacityError, match="pass wait_s"):
        await m._reserve("new", "bob", 4096, 1, wait_s=0)
    cap = m.capacity("alice")
    assert cap["memory_mb"]["free"] == 2560 and cap["running_vms"] == 6 and "vms" not in cap
    assert cap["tenant"]["memory_cap_mb"] is None


async def test_optional_tenant_ram_cap(tmp_path):
    m = Manager(cfg_for(tmp_path, min_free_disk_mb=0, tenant_max_ram_mb=1024))
    m.host_mem_mb, m.host_cpus = 65536, 16
    fake_vm(m, "a1", "alice", "x", mem=768)
    assert "RAM cap" in m._check_capacity("alice", 512, 1)
    assert m._check_capacity("bob", 512, 1) is None


def test_deprecated_count_limits_are_ignored(tmp_path):
    from mcp_qemu_lab.config import Config
    p = tmp_path / "c.toml"
    p.write_text("max_vms = 3\ntenant_max_vms = 1\nidle_minutes = 7\n")
    with pytest.warns(UserWarning, match="max_vms"):
        cfg = Config.load(p)
    assert cfg.idle_minutes == 7 and not hasattr(cfg, "max_vms")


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
