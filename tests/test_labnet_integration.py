"""Two real VMs on one lab network (+ a foreign tenant's VM with the same lab name).

Run with: pytest -m integration -s tests/test_labnet_integration.py
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest

from mcp_qemu_lab.api import Api
from mcp_qemu_lab.config import Config
from mcp_qemu_lab.manager import Manager

pytestmark = pytest.mark.integration

POOL = Path(os.environ.get("QEMU_LAB_TEST_POOL", Path(__file__).resolve().parent.parent / "pool"))
SERVER_IMAGE = os.environ.get("QEMU_LAB_LAB_SERVER", "debian-minimal")
CLIENT_IMAGE = os.environ.get("QEMU_LAB_LAB_CLIENT", "arch-minimal")


def have(image: str) -> bool:
    return (POOL / f"{image}.qcow2").exists()


async def sh(vm, cmd: str, timeout: float = 30) -> dict:
    return await vm.guest_exec(cmd, timeout)


async def until(vm, cmd: str, ok, timeout: float = 90) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        r = await sh(vm, cmd)
        if ok(r) or time.monotonic() > deadline:
            return r
        await asyncio.sleep(2)


@pytest.mark.skipif(not (have(SERVER_IMAGE) and have(CLIENT_IMAGE)), reason="pool images missing")
async def test_lab_network_two_vms_and_isolation(tmp_path):
    m = Manager(Config(pool_dir=POOL, state_dir=tmp_path / "state", config_dir=tmp_path / "cfg"))
    await m.start()
    api = Api(m)
    try:
        t0 = time.monotonic()
        srv, cli, spy = await asyncio.gather(
            api.vm_create("alice", SERVER_IMAGE, name="srv", lab_network="lab", wait_for_agent=True),
            api.vm_create("alice", CLIENT_IMAGE, name="cli", lab_network="lab", network="none",
                          wait_for_agent=True),
            api.vm_create("bob", SERVER_IMAGE, name="spy", lab_network="lab", wait_for_agent=True))
        print(f"\n3 VMs agent_ready after {time.monotonic() - t0:.0f}s:",
              {v["name"]: (v["boot_state"], v["lab"]["ip"]) for v in (srv, cli, spy)})
        assert all(v["boot_state"] == "agent_ready" for v in (srv, cli, spy))
        vs, vc, vx = m.get("alice", "srv"), m.get("alice", "cli"), m.get("bob", "spy")
        ip_s, ip_c, ip_x = srv["lab"]["ip"], cli["lab"]["ip"], spy["lab"]["ip"]
        assert ip_s.rsplit(".", 1)[0] == ip_c.rsplit(".", 1)[0] != ip_x.rsplit(".", 1)[0]

        # DHCP from the switch gives each VM its announced address
        for v, ip in ((vs, ip_s), (vc, ip_c), (vx, ip_x)):
            r = await until(v, "ip -4 -o addr show", lambda r, ip=ip: f"{ip}/24" in r["stdout"])
            assert f"{ip}/24" in r["stdout"], (v.name, r)
        r = await sh(vs, "ip route show default")
        assert "10.77." not in r["stdout"] and "default" in r["stdout"]  # NAT NIC keeps the default route

        # names via the managed /etc/hosts block
        r = await until(vc, "getent hosts srv.lab", lambda r: ip_s in r["stdout"])
        assert ip_s in r["stdout"], r
        r = await until(vs, "getent hosts cli", lambda r: ip_c in r["stdout"])
        assert ip_c in r["stdout"], r

        # ICMP by IP and by name (if ping is installed)
        if (await sh(vc, "command -v ping"))["exit_code"] == 0:
            for target in (ip_s, "srv", "srv.lab"):
                r = await sh(vc, f"ping -c1 -W3 {target}")
                assert r["exit_code"] == 0, (target, r)
            print("ping by ip/name: ok")

        # TCP: listener on srv, bash /dev/tcp client on cli
        assert (await sh(vs, "command -v nc"))["exit_code"] == 0, "nc missing on server image"
        await sh(vs, "(timeout 60 nc -l 7777 > /tmp/got 2>/tmp/nc.err &) ; sleep 1")
        r = await sh(vc, "echo hello-over-lab > /dev/tcp/srv.lab/7777 && echo sent", 20)
        if r["exit_code"] != 0:  # client image without bash /dev/tcp → try nc
            r = await sh(vc, "echo hello-over-lab | nc -N srv.lab 7777 && echo sent", 20)
        assert "sent" in r["stdout"], r
        r = await until(vs, "cat /tmp/got", lambda r: "hello-over-lab" in r["stdout"], 15)
        assert "hello-over-lab" in r["stdout"], r
        print("tcp cli -> srv.lab:7777: ok")

        # isolation: bob's VM with the same lab name is on another segment
        await sh(vs, "(timeout 30 nc -l 7778 > /tmp/spy 2>&1 &) ; sleep 1")
        r = await sh(vx, f"timeout 5 bash -c 'echo leak > /dev/tcp/{ip_s}/7778' && echo sent", 20)
        assert "sent" not in r["stdout"], r
        r = await sh(vx, "getent hosts srv.lab srv")
        assert ip_s not in r["stdout"]
        assert [x["name"] for x in (await api.lab_network_info("bob", "lab"))["members"]] == ["spy"]
        alice_members = {x["name"]: x["ip"] for x in (await api.lab_network_info("alice", "lab"))["members"]}
        assert alice_members == {"srv": ip_s, "cli": ip_c}
        print("isolation: ok")

        # leaving updates the others' hosts; last member removes the network
        await api.vm_destroy("alice", "cli")
        r = await until(vs, "getent hosts cli", lambda r: r["exit_code"] != 0, 30)
        assert r["exit_code"] != 0
        await api.vm_destroy("alice", "srv")
        assert m.labnets.get("alice", "lab") is None and m.labnets.get("bob", "lab") is not None
    finally:
        await m.destroy_all()
        await m.stop()
    assert list((tmp_path / "state" / "labnets").iterdir()) == []


@pytest.mark.skipif(not have(SERVER_IMAGE), reason="pool image missing")
async def test_lab_nic_survives_daemon_restart(tmp_path):
    cfg = Config(pool_dir=POOL, state_dir=tmp_path / "state", config_dir=tmp_path / "cfg")
    m = Manager(cfg)
    await m.start()
    api = Api(m)
    try:
        a = await api.vm_create("alice", SERVER_IMAGE, name="a", lab_network="net1", wait_for_agent=True)
        b = await api.vm_create("alice", SERVER_IMAGE, name="b", lab_network="net1", wait_for_agent=True)
        await m.stop()  # daemon "restart": switches go away, QEMU keeps running and reconnects
        m = Manager(cfg)
        await m.start()
        api = Api(m)
        va, vb = m.get("alice", "a"), m.get("alice", "b")
        members = {x["name"]: x["ip"] for x in (await api.lab_network_info("alice", "net1"))["members"]}
        assert members == {"a": a["lab"]["ip"], "b": b["lab"]["ip"]}
        assert await va.wait_agent(60)
        await sh(vb, "(timeout 60 nc -l 7779 > /tmp/got &) ; sleep 1")
        r = await until(va, f"echo after-restart | nc -N -w3 {b['lab']['ip']} 7779 && echo sent", lambda r: "sent" in r["stdout"], 30)
        assert "sent" in r["stdout"], r
        r = await until(vb, "cat /tmp/got", lambda r: "after-restart" in r["stdout"], 10)
        assert "after-restart" in r["stdout"]
    finally:
        await m.destroy_all()
        await m.stop()


@pytest.mark.skipif(not have(SERVER_IMAGE), reason="pool image missing")
async def test_static_lab_network_without_dhcp(tmp_path):
    m = Manager(Config(pool_dir=POOL, state_dir=tmp_path / "state", config_dir=tmp_path / "cfg"))
    await m.start()
    api = Api(m)
    try:
        a, b = await asyncio.gather(
            api.vm_create("t", SERVER_IMAGE, name="fw", lab_network="static", lab_dhcp=False, wait_for_agent=True),
            api.vm_create("t", SERVER_IMAGE, name="ctl", lab_network="static", lab_dhcp=False,
                          wait_for_agent=True))
        with pytest.raises(Exception, match="lab_dhcp=false"):
            await api.vm_create("t", SERVER_IMAGE, name="x", lab_network="static")
        assert a["lab"]["dhcp"] is False and "ip" not in a["lab"] and a["lab"]["suggested_ip"]
        assert a["lab"]["mac"] != b["lab"]["mac"]
        info = await api.lab_network_info("t", "static")
        assert info["dhcp"] is False and info["dhcp_server"] is None
        await asyncio.sleep(15)  # give networkd time to (not) get a lease
        for name, lab in (("fw", a["lab"]), ("ctl", b["lab"])):
            v = m.get("t", name)
            r = await sh(v, f"ip -o -4 addr show | grep -c {lab['subnet'].rsplit('.', 1)[0]}. || true")
            assert r["stdout"].strip() == "0", r  # no DHCP answer
            nic = (await sh(v, f"ip -o link | grep -i {lab['mac']} | cut -d: -f2 | tr -d ' '"))["stdout"].strip()
            r = await sh(v, f"ip addr add {lab['suggested_ip']}/24 dev {nic} && ip link set {nic} up")
            assert r["exit_code"] == 0, r
        r = await until(m.get("t", "ctl"), f"ping -c1 -W2 {a['lab']['suggested_ip']}", lambda r: r["exit_code"] == 0, 20)
        assert r["exit_code"] == 0, r
        hosts = await sh(m.get("t", "ctl"), "cat /etc/hosts 2>/dev/null | grep -c qemu-lab || true")
        assert hosts["stdout"].strip() == "0"  # no names pushed on static networks
        nat_macs = [(await sh(m.get("t", n), "cat /sys/class/net/*/address"))["stdout"] for n in ("fw", "ctl")]
        assert nat_macs[0] != nat_macs[1] and "52:54:00:12:34:56" not in "".join(nat_macs)
        print("\nstatic lab network: ping by configured IP ok; NAT MACs unique")
    finally:
        await m.destroy_all()
        await m.stop()
