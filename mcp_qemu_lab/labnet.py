"""Lab networks: a private L2 segment per (tenant, name), served by an in-daemon learning switch.

Each member VM gets a second NIC (`-netdev stream` client on the switch's UNIX socket; QEMU frames
packets with a 4-byte big-endian length and reconnects after a daemon restart). The switch answers
DHCP itself with a stable address per MAC from 10.77.<index>.0/24 (no router, no DNS).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import json
import logging
import re
import shutil
import struct
from pathlib import Path

from . import dhcp
from .store import ensure_private_dir, write_json_atomic

log = logging.getLogger(__name__)

LAB_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
MAX_FRAME = 70000
MAX_BUFFERED = 4 * 2**20
LEASE_S = 86400


class LabNetError(Exception):
    pass


def vm_mac(vm_id: str, salt: int = 0) -> str:
    """Deterministic, locally administered MAC for a VM's lab NIC."""
    h = hashlib.sha256(f"{vm_id}/{salt}".encode()).digest()
    return "52:54:01:" + ":".join(f"{b:02x}" for b in h[:3])


class _Port:
    def __init__(self, writer: asyncio.StreamWriter):
        self.writer = writer

    def send(self, frame: bytes) -> None:
        t = self.writer.transport
        if t.is_closing() or t.get_write_buffer_size() > MAX_BUFFERED:
            return  # slow or dead peer: drop rather than buffer without bound
        self.writer.write(struct.pack("!I", len(frame)) + frame)


class Switch:
    """Learning Ethernet switch with a built-in DHCP responder."""

    def __init__(self, net: "LabNet"):
        self.net = net
        self.ports: set[_Port] = set()
        self.macs: dict[bytes, _Port] = {}
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        path = self.net.socket
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        self._server = await asyncio.start_unix_server(self._handle, str(path))
        path.chmod(0o600)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
        for p in list(self.ports):
            p.writer.close()
        self.ports.clear()
        self.macs.clear()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        port = _Port(writer)
        self.ports.add(port)
        try:
            while True:
                (length,) = struct.unpack("!I", await reader.readexactly(4))
                if length > MAX_FRAME:
                    break
                self.handle_frame(port, await reader.readexactly(length))
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            self.ports.discard(port)
            for mac in [m for m, p in self.macs.items() if p is port]:
                del self.macs[mac]
            writer.close()

    def handle_frame(self, port: _Port, frame: bytes) -> None:
        if len(frame) < 14:
            return
        dst, src = frame[0:6], frame[6:12]
        if not src[0] & 1:
            self.macs[src] = port
        req = dhcp.parse_request(frame) if self.net.dhcp else None
        if req is not None:
            reply = self.net.dhcp_reply(req)
            if reply:
                port.send(reply)
            return
        target = self.macs.get(dst)
        if target is not None and not dst[0] & 1:
            if target is not port:
                target.send(frame)
            return
        for p in self.ports:  # broadcast, multicast, unknown unicast
            if p is not port:
                p.send(frame)


class LabNet:
    """Persistent state (`<state>/labnets/<index>/net.json`) plus the running switch."""

    def __init__(self, directory: Path, tenant: str, name: str, index: int, leases: dict[str, str] | None = None,
                 prefix: str = "10.77", dhcp: bool = True):
        self.dhcp = dhcp  # False: static addressing, the switch stays silent
        self.dir = directory
        self.tenant = tenant
        self.name = name
        self.index = index
        self.leases: dict[str, str] = dict(leases or {})
        self.subnet = ipaddress.IPv4Network(f"{prefix}.{index}.0/24")
        self.server_ip = str(self.subnet.network_address + 1)
        self.server_mac = bytes([0x02, 0x51, 0x4C, 0x00, index >> 8 & 0xFF, index & 0xFF])
        self.switch = Switch(self)

    @property
    def socket(self) -> Path:
        return self.dir / "sw.sock"

    @property
    def key(self) -> tuple[str, str]:
        return self.tenant, self.name

    def save(self) -> None:
        write_json_atomic(self.dir / "net.json", {"tenant": self.tenant, "name": self.name, "index": self.index,
                                                  "subnet": str(self.subnet), "dhcp": self.dhcp,
                                                  "leases": self.leases})

    def assign(self, mac: str) -> str:
        """Stable address for a MAC (allocated on first use, persisted)."""
        if mac in self.leases:
            return self.leases[mac]
        used = set(self.leases.values()) | {self.server_ip}
        for host in self.subnet.hosts():
            ip = str(host)
            if ip not in used:
                self.leases[mac] = ip
                self.save()
                return ip
        raise LabNetError(f"lab network {self.name!r} is full")

    def release(self, mac: str) -> None:
        if self.leases.pop(mac, None) is not None:
            self.save()

    def dhcp_reply(self, req: dhcp.DhcpRequest) -> bytes | None:
        ip = self.assign(dhcp.mac_str(req.chaddr))
        mask = str(self.subnet.netmask)
        if req.msg_type == dhcp.DISCOVER:
            kind = dhcp.OFFER
        elif req.msg_type == dhcp.REQUEST:
            wanted = req.requested_ip or (req.ciaddr if req.ciaddr != "0.0.0.0" else None)
            kind = dhcp.NAK if wanted and wanted != ip else dhcp.ACK
        else:
            return None  # RELEASE/DECLINE/INFORM: addresses stay fixed
        return dhcp.build_reply(req, kind, ip, self.server_ip, self.server_mac, mask, LEASE_S)


class LabNetRegistry:
    """All lab networks of the daemon, keyed by (tenant, name)."""

    def __init__(self, root: Path, prefix: str = "10.77"):
        self.root = ensure_private_dir(root)
        self.prefix = prefix
        self.nets: dict[tuple[str, str], LabNet] = {}
        self._lock = asyncio.Lock()  # concurrent creates must not pick the same subnet

    async def load(self) -> None:
        """Recreate switches for persisted networks (QEMU clients reconnect on their own)."""
        for d in sorted(self.root.iterdir()):
            data = None
            with contextlib.suppress(OSError, ValueError):
                data = json.loads((d / "net.json").read_text())
            if not data:
                shutil.rmtree(d, ignore_errors=True)
                continue
            net = LabNet(d, data["tenant"], data["name"], data["index"], data.get("leases"), self.prefix,
                         data.get("dhcp", True))
            await net.switch.start()
            self.nets[net.key] = net

    async def get_or_create(self, tenant: str, name: str, dhcp: bool = True) -> LabNet:
        if not LAB_NAME_RE.match(name):
            raise LabNetError("lab_network must match [a-z0-9][a-z0-9-]{0,31}")
        async with self._lock:
            return await self._get_or_create(tenant, name, dhcp)

    async def _get_or_create(self, tenant: str, name: str, dhcp: bool) -> LabNet:
        if (tenant, name) in self.nets:
            net = self.nets[(tenant, name)]
            if net.dhcp != dhcp:
                raise LabNetError(f"lab network {name!r} already exists with lab_dhcp={str(net.dhcp).lower()} "
                                  "(decided by its first member); use the same value or another network name")
            return net
        used = {n.index for n in self.nets.values()}
        index = next((i for i in range(1, 255) if i not in used), None)
        if index is None:
            raise LabNetError("no free lab subnets left")
        d = self.root / str(index)
        shutil.rmtree(d, ignore_errors=True)
        ensure_private_dir(d)
        net = LabNet(d, tenant, name, index, prefix=self.prefix, dhcp=dhcp)
        net.save()
        await net.switch.start()
        self.nets[net.key] = net
        return net

    def get(self, tenant: str, name: str) -> LabNet | None:
        return self.nets.get((tenant, name))

    async def remove(self, net: LabNet) -> None:
        await net.switch.stop()
        self.nets.pop(net.key, None)
        shutil.rmtree(net.dir, ignore_errors=True)

    async def stop(self) -> None:
        for net in self.nets.values():
            await net.switch.stop()


def hosts_block(entries: list[tuple]) -> str:
    """Managed /etc/hosts block: `ip name name.lab [alias alias.lab]` per member."""
    lines = ["# BEGIN qemu-lab lab network (managed, do not edit)"]
    for name, ip, *rest in sorted(entries):
        names = [name, f"{name}.lab"]
        if rest and rest[0]:
            names += [rest[0], f"{rest[0]}.lab"]
        lines.append(f"{ip}\t{' '.join(names)}")
    lines.append("# END qemu-lab lab network")
    return "\n".join(lines) + "\n"


# Minimal images may have no /etc/hosts at all (nss-myhostname still resolves localhost).
HOSTS_UPDATE_CMD = (
    "t=$(mktemp) && { if [ -f /etc/hosts ]; then "
    "sed '/^# BEGIN qemu-lab lab network/,/^# END qemu-lab lab network/d' /etc/hosts; fi; } > \"$t\" "
    "&& cat >> \"$t\" && cat \"$t\" > /etc/hosts; rc=$?; rm -f \"$t\"; exit $rc"
)
