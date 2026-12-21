import asyncio
import json
import struct

import pytest

from mcp_qemu_lab import dhcp
from mcp_qemu_lab.config import Config, Share
from mcp_qemu_lab.labnet import LabNet, LabNetError, LabNetRegistry, Switch, hosts_block, vm_mac
from mcp_qemu_lab.manager import Manager
from mcp_qemu_lab.qemu import VMSpec, build_cmdline
from mcp_qemu_lab.vm import VMError

MAC_A = bytes.fromhex("525401aaaaaa")
MAC_B = bytes.fromhex("525401bbbbbb")


def eth(dst: bytes, src: bytes, payload: bytes = b"x" * 50) -> bytes:
    return dst + src + b"\x88\xb5" + payload


class FakePort:
    def __init__(self):
        self.frames = []

    def send(self, frame):
        self.frames.append(frame)


def make_net(tmp_path, index=3) -> LabNet:
    d = tmp_path / str(index)
    d.mkdir()
    return LabNet(d, "alice", "lab", index)


# ---- DHCP --------------------------------------------------------------------------------------

def test_dhcp_discover_offer_request_ack(tmp_path):
    net = make_net(tmp_path)
    req = dhcp.parse_request(dhcp.build_request(MAC_A, dhcp.DISCOVER, xid=0xABCD))
    assert req.msg_type == dhcp.DISCOVER and req.chaddr == MAC_A and req.xid == 0xABCD
    offer = dhcp.parse_reply(net.dhcp_reply(req))
    assert offer["yiaddr"] == "10.77.3.2" and offer["xid"] == 0xABCD and offer["ip_checksum_ok"]
    opts = offer["options"]
    assert opts[53] == bytes([dhcp.OFFER]) and opts[54] == bytes([10, 77, 3, 1]) and opts[1] == bytes([255, 255, 255, 0])
    assert 3 not in opts and 6 not in opts  # no router, no DNS
    ack = dhcp.parse_reply(net.dhcp_reply(dhcp.parse_request(
        dhcp.build_request(MAC_A, dhcp.REQUEST, requested_ip="10.77.3.2"))))
    assert ack["options"][53] == bytes([dhcp.ACK]) and ack["yiaddr"] == "10.77.3.2"
    assert struct.unpack("!I", ack["options"][51])[0] == 86400


def test_dhcp_nak_for_foreign_address_and_stable_leases(tmp_path):
    net = make_net(tmp_path)
    ip_a, ip_b = net.assign("52:54:01:aa:aa:aa"), net.assign("52:54:01:bb:bb:bb")
    assert (ip_a, ip_b) == ("10.77.3.2", "10.77.3.3")
    nak = dhcp.parse_reply(net.dhcp_reply(dhcp.parse_request(
        dhcp.build_request(MAC_A, dhcp.REQUEST, requested_ip="10.77.3.99"))))
    assert nak["options"][53] == bytes([dhcp.NAK])
    saved = json.loads((net.dir / "net.json").read_text())
    assert saved["leases"] == {"52:54:01:aa:aa:aa": ip_a, "52:54:01:bb:bb:bb": ip_b}
    net.release("52:54:01:aa:aa:aa")
    assert net.assign("52:54:01:cc:cc:cc") == "10.77.3.2"  # freed address is reused


def test_non_dhcp_frames_are_ignored():
    assert dhcp.parse_request(eth(b"\xff" * 6, MAC_A)) is None
    assert dhcp.parse_request(b"short") is None


# ---- switch ------------------------------------------------------------------------------------

def test_switch_floods_unknown_then_learns(tmp_path):
    sw = Switch(make_net(tmp_path))
    a, b, c = FakePort(), FakePort(), FakePort()
    sw.ports = {a, b, c}
    sw.handle_frame(a, eth(MAC_B, MAC_A))  # unknown destination → flood
    assert len(b.frames) == 1 and len(c.frames) == 1 and a.frames == []
    sw.handle_frame(b, eth(MAC_A, MAC_B))  # A was learned → unicast only to a
    assert len(a.frames) == 1 and len(c.frames) == 1
    sw.handle_frame(a, eth(MAC_B, MAC_A))  # B learned too
    assert len(b.frames) == 2 and len(c.frames) == 1
    sw.handle_frame(c, eth(b"\xff" * 6, bytes.fromhex("525401cccccc")))  # broadcast
    assert len(a.frames) == 2 and len(b.frames) == 3


def test_switch_answers_dhcp_only_to_requester(tmp_path):
    sw = Switch(make_net(tmp_path))
    a, b = FakePort(), FakePort()
    sw.ports = {a, b}
    sw.handle_frame(a, dhcp.build_request(MAC_A, dhcp.DISCOVER))
    assert len(a.frames) == 1 and b.frames == []
    assert dhcp.parse_reply(a.frames[0])["chaddr"] == "52:54:01:aa:aa:aa"


async def test_switch_over_unix_socket(tmp_path):
    reg = LabNetRegistry(tmp_path / "labnets")
    net = await reg.get_or_create("alice", "lab")
    try:
        conns = [await asyncio.open_unix_connection(str(net.socket)) for _ in range(2)]
        await asyncio.sleep(0.05)
        (ra, wa), (rb, wb) = conns
        frame = eth(b"\xff" * 6, MAC_A)
        wa.write(struct.pack("!I", len(frame)) + frame)
        await wa.drain()
        (n,) = struct.unpack("!I", await asyncio.wait_for(rb.readexactly(4), 2))
        assert await rb.readexactly(n) == frame
        req = dhcp.build_request(MAC_B, dhcp.DISCOVER)
        wb.write(struct.pack("!I", len(req)) + req)
        (n,) = struct.unpack("!I", await asyncio.wait_for(rb.readexactly(4), 2))
        assert dhcp.parse_reply(await rb.readexactly(n))["yiaddr"] == "10.77.1.2"
        for _, w in conns:
            w.close()
    finally:
        await reg.stop()


async def test_registry_isolation_persistence_and_reload(tmp_path):
    reg = LabNetRegistry(tmp_path / "labnets")
    a = await reg.get_or_create("alice", "lab")
    b = await reg.get_or_create("bob", "lab")  # same name, other tenant → separate segment
    assert a is not b and a.subnet != b.subnet and a.socket != b.socket
    assert await reg.get_or_create("alice", "lab") is a
    ip = a.assign("52:54:01:00:00:01")
    with pytest.raises(LabNetError):
        await reg.get_or_create("alice", "Bad Name")
    await reg.stop()
    reg2 = LabNetRegistry(tmp_path / "labnets")
    await reg2.load()
    try:
        again = reg2.get("alice", "lab")
        assert again.assign("52:54:01:00:00:01") == ip and again.socket.exists()
        await reg2.remove(again)
        assert reg2.get("alice", "lab") is None and not again.dir.exists()
    finally:
        await reg2.stop()


def test_mac_and_hosts_block():
    assert vm_mac("abcd1234") == vm_mac("abcd1234") != vm_mac("abcd1234", 1)
    assert vm_mac("abcd1234").startswith("52:54:01:")
    block = hosts_block([("web", "10.77.1.3"), ("db", "10.77.1.2")])
    assert block.splitlines()[1] == "10.77.1.2\tdb db.lab" and block.startswith("# BEGIN qemu-lab")


def test_lab_nic_in_cmdline():
    spec = VMSpec(vm_id="abcd1234", dir="/s/vms/abcd1234", ovmf_code="/fw", lab_socket="/s/labnets/1/sw.sock",
                  lab_mac="52:54:01:01:02:03", network="none")
    argv = build_cmdline(spec)
    joined = " ".join(argv)
    assert "stream,id=lab0,server=off,addr.type=unix,addr.path=/s/labnets/1/sw.sock,reconnect-ms=1000" in joined
    assert "virtio-net-pci,netdev=lab0,mac=52:54:01:01:02:03" in joined
    assert "netdev=net0" not in joined


# ---- shares ------------------------------------------------------------------------------------

def test_share_file_rejects_escapes(tmp_path):
    share = tmp_path / "share"
    (share / "sub").mkdir(parents=True)
    (share / "sub" / "app.bin").write_bytes(b"\x00\x01")
    (tmp_path / "secret").write_text("x")
    (share / "link").symlink_to(tmp_path / "secret")
    cfg = Config(pool_dir=tmp_path / "pool", state_dir=tmp_path / "state", config_dir=tmp_path / "cfg",
                 shares={"app": Share("app", share)})
    m = Manager(cfg)
    assert m.share_file("app", "sub/app.bin") == share / "sub" / "app.bin"
    assert m.share_file("app", "/sub/app.bin") == share / "sub" / "app.bin"
    for bad in ("../secret", "link", "sub/../../secret", "nope"):
        with pytest.raises(VMError):
            m.share_file("app", bad)
    with pytest.raises(VMError, match="unknown share"):
        m.share_file("other", "x")
    info = m.host_info()
    assert info["shares"] == [{"name": "app", "readonly": True}]
    assert str(share) not in json.dumps(info)  # host paths never exposed
    assert {"kvm", "tpm", "passt", "display_device", "secure_boot_firmware", "lab_networks"} <= set(info)


async def test_concurrent_creates_get_distinct_subnets(tmp_path):
    reg = LabNetRegistry(tmp_path / "labnets")
    try:
        nets = await asyncio.gather(*(reg.get_or_create(t, "lab") for t in ("a", "b", "c")))
        assert len({n.index for n in nets}) == 3
    finally:
        await reg.stop()


def test_hosts_update_command(tmp_path):
    import subprocess
    from mcp_qemu_lab.labnet import HOSTS_UPDATE_CMD
    hosts = tmp_path / "hosts"
    cmd = HOSTS_UPDATE_CMD.replace("/etc/hosts", str(hosts))
    subprocess.run(["sh", "-c", cmd], input=hosts_block([("a", "10.77.1.2")]), text=True, check=True)
    hosts.write_text("127.0.0.1 localhost\n" + hosts.read_text())
    subprocess.run(["sh", "-c", cmd], input=hosts_block([("b", "10.77.1.3")]), text=True, check=True)
    text = hosts.read_text()
    assert "127.0.0.1 localhost" in text and "b.lab" in text and "a.lab" not in text
    assert text.count("BEGIN qemu-lab") == 1
