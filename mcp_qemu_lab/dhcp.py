"""Minimal DHCPv4 server logic for lab networks: parse client frames, build OFFER/ACK/NAK frames.

Only what systemd-networkd/dhclient need: subnet mask, lease times, server id. Deliberately no router
and no DNS option, so the NAT NIC keeps the default route and resolver.
"""

from __future__ import annotations

import ipaddress
import struct
from dataclasses import dataclass

MAGIC = b"\x63\x82\x53\x63"
DISCOVER, OFFER, REQUEST, DECLINE, ACK, NAK, RELEASE, INFORM = 1, 2, 3, 4, 5, 6, 7, 8
BROADCAST_MAC = b"\xff" * 6


def mac_str(mac: bytes) -> str:
    return ":".join(f"{b:02x}" for b in mac)


def mac_bytes(mac: str) -> bytes:
    return bytes(int(x, 16) for x in mac.split(":"))


@dataclass
class DhcpRequest:
    msg_type: int
    xid: int
    flags: int
    chaddr: bytes  # 6-byte client MAC
    ciaddr: str
    requested_ip: str | None


def ip_checksum(header: bytes) -> int:
    s = sum(struct.unpack(f"!{len(header) // 2}H", header))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return ~s & 0xFFFF


def parse_request(frame: bytes) -> DhcpRequest | None:
    """Return the DHCP request carried by an Ethernet frame, or None if it isn't one."""
    if len(frame) < 14 + 20 + 8 + 240 or frame[12:14] != b"\x08\x00":
        return None
    ip = frame[14:]
    ihl = (ip[0] & 0x0F) * 4
    if ip[0] >> 4 != 4 or ip[9] != 17 or len(ip) < ihl + 8 + 240:
        return None
    sport, dport = struct.unpack("!HH", ip[ihl:ihl + 4])
    if (sport, dport) != (68, 67):
        return None
    bootp = ip[ihl + 8:]
    if bootp[0] != 1 or bootp[236:240] != MAGIC:
        return None
    xid, _secs, flags = struct.unpack("!IHH", bootp[4:12])
    ciaddr = str(ipaddress.IPv4Address(bootp[12:16]))
    chaddr = bootp[28:34]
    msg_type, requested = None, None
    i = 240
    while i < len(bootp):
        code = bootp[i]
        if code == 255:
            break
        if code == 0:
            i += 1
            continue
        if i + 1 >= len(bootp):
            break
        length = bootp[i + 1]
        val = bootp[i + 2:i + 2 + length]
        if code == 53 and length >= 1:
            msg_type = val[0]
        elif code == 50 and length == 4:
            requested = str(ipaddress.IPv4Address(val))
        i += 2 + length
    if msg_type is None:
        return None
    return DhcpRequest(msg_type, xid, flags, chaddr, ciaddr, requested)


def build_reply(req: DhcpRequest, msg_type: int, yiaddr: str, server_ip: str, server_mac: bytes,
                netmask: str, lease_s: int) -> bytes:
    """Build a complete Ethernet frame (broadcast) carrying a DHCP OFFER/ACK/NAK."""
    yi = ipaddress.IPv4Address(yiaddr if msg_type != NAK else "0.0.0.0").packed
    sid = ipaddress.IPv4Address(server_ip).packed
    bootp = struct.pack("!BBBBIHH", 2, 1, 6, 0, req.xid, 0, req.flags)
    bootp += b"\x00" * 4 + yi + (sid if msg_type != NAK else b"\x00" * 4) + b"\x00" * 4
    bootp += req.chaddr + b"\x00" * 10 + b"\x00" * 64 + b"\x00" * 128 + MAGIC
    opts = bytes([53, 1, msg_type, 54, 4]) + sid
    if msg_type != NAK:
        opts += bytes([1, 4]) + ipaddress.IPv4Address(netmask).packed
        opts += bytes([51, 4]) + struct.pack("!I", lease_s)
        opts += bytes([58, 4]) + struct.pack("!I", lease_s // 2)
        opts += bytes([59, 4]) + struct.pack("!I", lease_s * 7 // 8)
    bootp += opts + b"\xff"
    bootp += b"\x00" * max(0, 300 - len(bootp))  # BOOTP minimum size
    udp = struct.pack("!HHHH", 67, 68, 8 + len(bootp), 0) + bootp
    hdr = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 0, 0, 64, 17, 0, sid,
                      ipaddress.IPv4Address("255.255.255.255").packed)
    hdr = hdr[:10] + struct.pack("!H", ip_checksum(hdr)) + hdr[12:]
    return BROADCAST_MAC + server_mac + b"\x08\x00" + hdr + udp


def build_request(mac: bytes, msg_type: int, xid: int = 0x1234, requested_ip: str | None = None) -> bytes:
    """Client-side DISCOVER/REQUEST frame (used by tests)."""
    bootp = struct.pack("!BBBBIHH", 1, 1, 6, 0, xid, 0, 0x8000) + b"\x00" * 16
    bootp += mac + b"\x00" * 10 + b"\x00" * 192 + MAGIC + bytes([53, 1, msg_type])
    if requested_ip:
        bootp += bytes([50, 4]) + ipaddress.IPv4Address(requested_ip).packed
    bootp += b"\xff"
    udp = struct.pack("!HHHH", 68, 67, 8 + len(bootp), 0) + bootp
    hdr = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 0, 0, 64, 17, 0, b"\x00" * 4, b"\xff" * 4)
    hdr = hdr[:10] + struct.pack("!H", ip_checksum(hdr)) + hdr[12:]
    return BROADCAST_MAC + mac + b"\x08\x00" + hdr + udp


def parse_reply(frame: bytes) -> dict:
    """Decode a server reply frame (used by tests)."""
    ip = frame[14:]
    ihl = (ip[0] & 0x0F) * 4
    bootp = ip[ihl + 8:]
    out = {"yiaddr": str(ipaddress.IPv4Address(bootp[16:20])), "xid": struct.unpack("!I", bootp[4:8])[0],
           "chaddr": mac_str(bootp[28:34]), "ip_checksum_ok": ip_checksum(ip[:ihl]) == 0, "options": {}}
    i = 240
    while i < len(bootp) and bootp[i] != 255:
        if bootp[i] == 0:
            i += 1
            continue
        code, length = bootp[i], bootp[i + 1]
        out["options"][code] = bootp[i + 2:i + 2 + length]
        i += 2 + length
    return out
