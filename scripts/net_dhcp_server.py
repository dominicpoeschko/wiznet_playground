#!/usr/bin/env python3
"""The device's DHCPv4 and DHCPv6 servers, driven by a real client over the wire.

    ./scripts/net_dhcp_server.py 10.42.0.65
    ./scripts/net_dhcp_server.py 10.42.0.65 --iface enp6s0f0
    ./scripts/net_dhcp_server.py 10.42.0.65 -t release-foreign-server-id

WHY THIS EXISTS

`DhcpServer` and `Dhcpv6Server` have the worst bug history in the stack, and
until now not one line of either had ever run on hardware:

  * the DHCPv4 server had never handed out a lease at all
  * the v6 pool wrapped onto the subnet-router anycast address
  * RELEASE was unauthenticated - anyone could free anyone's lease
  * an over-long DUID burned a lease permanently

Every one of those was found by READING the code. They ship only in the access
point path, so exercising them meant a radio, a second board and a station
willing to join. `Traits::DhcpServerControl` and the `dhcpd` admin command
removed that barrier: the servers now start on whatever link the board is on,
so an ordinary wired host can be the client.

Each test below that maps to one of those bugs says so, and is written to FAIL
if the fix is reverted - not merely to observe that something was returned.

HOW IT TALKS

DHCP replies go to UDP port 68, which is privileged, and the server L2-unicasts
them to the client's hardware address. So this uses the AF_PACKET socket from
`enable_raw_tests.sh` (shared with net_rawtest.py) and sets the RFC 2131
BROADCAST flag on every request: that makes the server broadcast its reply,
which arrives regardless of what synthetic MAC the test invented.

THERE IS ANOTHER DHCP SERVER ON THIS LINK. The host's own dnsmasq answers too,
which is legal and normal - a client picks whichever it likes. Every reply here
is therefore filtered on the server-identifier option being the device, and a
test that ignored that would pass against dnsmasq while the device said nothing
at all.
"""

from __future__ import annotations
from devlib import admin_strict as _admin
from devlib import ADMIN_PORT
import functools
import net_rawtest as raw

import argparse
import os
import random
import socket
import struct
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# The admin port lives in devlib: this file used to carry its own copy of
# `admin()`, and the eight copies had drifted apart in ways that mattered.
# See devlib.py.


# A connect failure is fatal here, but a read that times out returns what
# it got - this file's contract since it was written. See devlib.
admin = functools.partial(_admin, partial_on_timeout=True)


SERVER_PORT = 67
CLIENT_PORT = 68

DISCOVER, OFFER, REQUEST, DECLINE, ACK, NAK, RELEASE, INFORM = range(1, 9)

OPT_SUBNET = 1
OPT_ROUTER = 3
OPT_DNS = 6
OPT_LEASE_TIME = 51
OPT_MSG_TYPE = 53
OPT_SERVER_ID = 54
OPT_REQUESTED_IP = 50
OPT_END = 255

MAGIC_COOKIE = bytes([99, 130, 83, 99])
BROADCAST_FLAG = 0x8000
BROADCAST_MAC = b"\xff" * 6

GREEN, RED, YELLOW, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[0m"

# Exit status for "this build cannot be tested for this"; run_all.sh lists it
# as a skip rather than a pass or a failure.
SKIPPED = 3


# ---------------------------------------------------------------------------
# The admin port, for starting the servers and reading lease counts
# ---------------------------------------------------------------------------
def dhcpd_status(host: str) -> dict:
    """Parse `dhcpd` into a dict. Raises if the command is not compiled in."""
    text = admin(host, "dhcpd")
    if "not compiled in" in text:
        raise RuntimeError(
            "dhcpd not compiled in (set Traits::DhcpServerControl = true)")
    fields = text.split()
    # dhcpd <running|stopped> pool <base>/<size> leases <n> v6leases <n>
    out: dict = {"running": "running" in fields[:2]}
    for key in ("leases", "v6leases"):
        if key in fields:
            out[key] = int(fields[fields.index(key) + 1])
    if "pool" in fields:
        base, _, size = fields[fields.index("pool") + 1].partition("/")
        out["pool_base"] = base
        out["pool_size"] = int(size)
    return out


def restart_servers(host: str, size: int | None = None) -> dict:
    """Stop and start, so every test begins with an empty lease table.

    Not optional: leases persist across tests, and a test that assumed a clean
    pool would pass or fail depending on what ran before it.

    And CHECKED, not assumed: `admin` here returns whatever it read, also
    nothing when the session was reset - and the admin port resets a session
    over its rate (Traits::adminSessionRate), which a suite that asks in
    bursts reaches. A stop/start that did not happen left the last case's
    leases in the pool, and the next case read them as its own failure: with
    the restart taken out, v6-overlong-duid fails "a conforming 130-octet DUID
    was refused", the T1S board's message of 2026-08-27 that no one could
    explain. So the reply of each step is read, the pool must be empty and
    running afterwards, and a refused step is tried again after a pause; a
    restart that never takes raises, which fails the case with that reason.
    """
    last = ""
    for _ in range(5):
        stopped = admin(host, "dhcpd stop")
        started = admin(host, f"dhcpd start {size}" if size else "dhcpd start")
        status = dhcpd_status(host)
        if ("dhcpd stopped" in stopped and "dhcpd started" in started and status["running"]
                and status.get("leases", 0) == 0 and status.get("v6leases", 0) == 0):
            return status
        last = f"stop {stopped.strip()!r}, start {started.strip()!r}, then {status}"
        time.sleep(0.5)   # past the admin port's rate window
    raise RuntimeError(f"dhcpd stop/start did not take: {last}")


# ---------------------------------------------------------------------------
# DHCPv4 codec
# ---------------------------------------------------------------------------
def build_options(pairs) -> bytes:
    out = b""
    for code, value in pairs:
        out += bytes([code, len(value)]) + value
    return out + bytes([OPT_END])


def build_dhcp4(msg_type, mac, xid, *, ciaddr="0.0.0.0", extra=(), broadcast=True):
    options = [(OPT_MSG_TYPE, bytes([msg_type]))] + list(extra)
    packet = struct.pack(
        "!BBBBIHH4s4s4s4s16s64s128s4s",
        1,                                   # op: BOOTREQUEST
        1,                                   # htype: Ethernet
        6,                                   # hlen
        0,                                   # hops
        xid,
        0,                                   # secs
        BROADCAST_FLAG if broadcast else 0,
        socket.inet_aton(ciaddr),            # ciaddr
        b"\0" * 4,                           # yiaddr
        b"\0" * 4,                           # siaddr
        b"\0" * 4,                           # giaddr
        mac + b"\0" * 10,                    # chaddr
        b"\0" * 64,                          # sname
        b"\0" * 128,                         # file
        MAGIC_COOKIE,
    )
    return packet + build_options(options)


def parse_dhcp4(payload: bytes):
    if len(payload) < 240 or payload[236:240] != MAGIC_COOKIE:
        return None
    out = {
        "op": payload[0],
        "xid": struct.unpack("!I", payload[4:8])[0],
        "ciaddr": socket.inet_ntoa(payload[12:16]),
        "yiaddr": socket.inet_ntoa(payload[16:20]),
        "chaddr": payload[28:34],
        "options": {},
    }
    i = 240
    while i < len(payload):
        code = payload[i]
        if code == OPT_END:
            break
        if code == 0:                    # pad
            i += 1
            continue
        if i + 2 > len(payload):
            break
        length = payload[i + 1]
        out["options"][code] = payload[i + 2: i + 2 + length]
        i += 2 + length
    out["type"] = out["options"].get(OPT_MSG_TYPE, b"\0")[0]
    out["server_id"] = (
        socket.inet_ntoa(out["options"][OPT_SERVER_ID])
        if OPT_SERVER_ID in out["options"] and len(out["options"][OPT_SERVER_ID]) == 4
        else None
    )
    return out


# ---------------------------------------------------------------------------
# Wire
# ---------------------------------------------------------------------------
def mac_text(mac: bytes) -> str:
    """net_rawtest.ethernet_frame takes MACs as "aa:bb:..", the DHCP chaddr is
    raw bytes. Keeping the bytes as the canonical form and converting here means
    only one place knows about the difference."""
    return ":".join(f"{octet:02x}" for octet in mac)


def udp4_frame(src_mac, dst_mac, src_ip, dst_ip, src_port, dst_port, payload):
    # Checksum zero: permitted for IPv4 UDP by RFC 768, and the device accepts
    # it (there is a host test asserting exactly that exemption). Computing one
    # would only test this script's arithmetic.
    udp = struct.pack("!HHHH", src_port, dst_port,
                      8 + len(payload), 0) + payload
    ip = raw.ipv4_header(src_ip, dst_ip, socket.IPPROTO_UDP, len(udp))
    return raw.ethernet_frame(mac_text(dst_mac), mac_text(src_mac), ip + udp)


class Client:
    """One DHCP client identity on the wire."""

    def __init__(self, sock, iface, mac: bytes, device_ip: str):
        self.sock = sock
        self.iface = iface
        self.mac = mac
        self.device_ip = device_ip

    def send(self, packet, src_ip="0.0.0.0", dst_ip="255.255.255.255"):
        frame = udp4_frame(self.mac, BROADCAST_MAC, src_ip, dst_ip,
                           CLIENT_PORT, SERVER_PORT, packet)
        self.sock.send(frame)

    def await_reply(self, xid, wanted_types, timeout=4.0):
        """The device's reply with this xid, ignoring dnsmasq's and everything else.

        Filtering on the server identifier is the whole point: the host runs a
        DHCP server on this link too, and a test that took the first OFFER it
        saw would be testing dnsmasq.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.sock.settimeout(max(0.05, deadline - time.monotonic()))
            try:
                frame = self.sock.recv(4096)
            except (socket.timeout, TimeoutError):
                break
            except OSError:
                break
            payload = udp_payload_of(frame, SERVER_PORT, CLIENT_PORT)
            if payload is None:
                continue
            reply = parse_dhcp4(payload)
            if reply is None or reply["xid"] != xid:
                continue
            if reply["server_id"] != self.device_ip:
                continue
            if reply["type"] in wanted_types:
                return reply
        return None


def udp_payload_of(frame: bytes, src_port: int, dst_port: int):
    """The UDP payload of an Ethernet/IPv4 frame, or None if it is not one."""
    if len(frame) < 14 or frame[12:14] != b"\x08\x00":
        return None
    ip = frame[14:]
    if len(ip) < 20 or (ip[0] >> 4) != 4:
        return None
    ihl = (ip[0] & 0x0F) * 4
    if ip[9] != socket.IPPROTO_UDP or len(ip) < ihl + 8:
        return None
    udp = ip[ihl:]
    sport, dport, length = struct.unpack("!HHH", udp[0:6])
    if sport != src_port or dport != dst_port:
        return None
    return udp[8: max(8, length)]


def new_mac() -> bytes:
    """A locally-administered unicast MAC, unique per call."""
    return bytes([0x02, 0x00, 0x5A]) + bytes(random.getrandbits(8) for _ in range(3))


def in_pool(address: str, base: str, size: int) -> bool:
    first = struct.unpack("!I", socket.inet_aton(base))[0]
    value = struct.unpack("!I", socket.inet_aton(address))[0]
    return first <= value < first + size


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
def lease_once(client, requested=None):
    """DISCOVER/OFFER/REQUEST/ACK. Returns (offer, ack)."""
    xid = random.getrandbits(32)
    client.send(build_dhcp4(DISCOVER, client.mac, xid))
    offer = client.await_reply(xid, {OFFER})
    if offer is None:
        return None, None

    want = requested or offer["yiaddr"]
    xid2 = random.getrandbits(32)
    client.send(build_dhcp4(
        REQUEST, client.mac, xid2,
        extra=[(OPT_REQUESTED_IP, socket.inet_aton(want)),
               (OPT_SERVER_ID, socket.inet_aton(client.device_ip))]))
    ack = client.await_reply(xid2, {ACK, NAK})
    return offer, ack


def test_discover_offer(ctx):
    """The server answers a DISCOVER at all, with an address from its pool.

    This is the regression test for a server that had never handed out a single
    lease. It asserts the address is IN the configured pool, not merely that
    four bytes came back: an OFFER of 0.0.0.0 is a reply too.
    """
    status = restart_servers(ctx.host)
    client = Client(ctx.sock, ctx.iface, new_mac(), ctx.host)
    xid = random.getrandbits(32)
    client.send(build_dhcp4(DISCOVER, client.mac, xid))
    offer = client.await_reply(xid, {OFFER})
    if offer is None:
        return False, "no OFFER from the device (dnsmasq's replies are filtered out)"
    if not in_pool(offer["yiaddr"], status["pool_base"], status["pool_size"]):
        return False, (f"offered {offer['yiaddr']}, outside the pool "
                       f"{status['pool_base']}/{status['pool_size']}")
    if offer["chaddr"][:6] != client.mac:
        return False, "the OFFER carried a different client hardware address"
    return True, f"OFFER {offer['yiaddr']} from pool {status['pool_base']}/{status['pool_size']}"


def test_request_ack(ctx):
    """A REQUEST for the offered address is acknowledged and consumes a lease."""
    restart_servers(ctx.host)
    client = Client(ctx.sock, ctx.iface, new_mac(), ctx.host)
    offer, ack = lease_once(client)
    if offer is None:
        return False, "no OFFER"
    if ack is None:
        return False, "no ACK for a REQUEST of the address just offered"
    if ack["type"] == NAK:
        return False, "the server NAKed the address it had just offered"
    if ack["yiaddr"] != offer["yiaddr"]:
        return False, f"ACKed {ack['yiaddr']} but offered {offer['yiaddr']}"

    after = dhcpd_status(ctx.host)
    if after.get("leases", 0) != 1:
        return False, f"lease table shows {after.get('leases')} leases after one ACK, want 1"
    for option, name in ((OPT_SUBNET, "subnet"), (OPT_ROUTER, "router"),
                         (OPT_LEASE_TIME, "lease time")):
        if option not in ack["options"]:
            return False, f"the ACK carried no {name} option"
    return True, f"ACK {ack['yiaddr']}, one lease held, subnet/router/lease-time present"


def test_lease_stability(ctx):
    """The same client coming back gets the same address.

    A server that allocated a fresh address per DISCOVER would exhaust an
    eight-address pool after eight reboots of one device.
    """
    restart_servers(ctx.host)
    mac = new_mac()
    first, ack = lease_once(Client(ctx.sock, ctx.iface, mac, ctx.host))
    if ack is None or ack["type"] != ACK:
        return False, "could not take the first lease"
    if first is None:
        return False, "no OFFER on the first approach"
    second, _ = lease_once(Client(ctx.sock, ctx.iface, mac, ctx.host))
    if second is None:
        return False, "no OFFER on the second approach"
    if second["yiaddr"] != first["yiaddr"]:
        return False, f"same MAC offered {first['yiaddr']} then {second['yiaddr']}"
    status = dhcpd_status(ctx.host)
    if status.get("leases", 0) != 1:
        return False, f"one client holds {status.get('leases')} leases"
    return True, f"the same MAC got {second['yiaddr']} twice, one lease used"


def test_release(ctx):
    """RELEASE frees the lease."""
    restart_servers(ctx.host)
    client = Client(ctx.sock, ctx.iface, new_mac(), ctx.host)
    _, ack = lease_once(client)
    if ack is None or ack["type"] != ACK:
        return False, "could not take a lease to release"
    leased = ack["yiaddr"]

    client.send(
        build_dhcp4(RELEASE, client.mac, random.getrandbits(32), ciaddr=leased,
                    extra=[(OPT_SERVER_ID, socket.inet_aton(ctx.host))], broadcast=False),
        src_ip=leased, dst_ip=ctx.host)
    time.sleep(0.5)

    status = dhcpd_status(ctx.host)
    if status.get("leases", 1) != 0:
        return False, f"RELEASE left {status.get('leases')} leases held"
    return True, f"{leased} released, lease table empty"


def test_release_foreign_server_id(ctx):
    """A RELEASE naming a DIFFERENT server must not free our lease.

    REGRESSION: RELEASE was unauthenticated. Any host on the link could free
    any other host's lease, and the address would then be handed to someone
    else while the original holder still used it. Revert the server-id check
    and this test fails.
    """
    restart_servers(ctx.host)
    client = Client(ctx.sock, ctx.iface, new_mac(), ctx.host)
    _, ack = lease_once(client)
    if ack is None or ack["type"] != ACK:
        return False, "could not take a lease"
    leased = ack["yiaddr"]

    # Same client, same address, but the RELEASE is addressed to another server.
    client.send(
        build_dhcp4(RELEASE, client.mac, random.getrandbits(32), ciaddr=leased,
                    extra=[(OPT_SERVER_ID, socket.inet_aton("10.42.0.1"))], broadcast=False),
        src_ip=leased, dst_ip=ctx.host)
    time.sleep(0.5)

    status = dhcpd_status(ctx.host)
    if status.get("leases", 0) != 1:
        return False, ("a RELEASE naming server 10.42.0.1 freed a lease held by "
                       f"{ctx.host} - leases now {status.get('leases')}")
    return True, f"{leased} kept: a RELEASE naming another server was refused"


def test_request_outside_pool(ctx):
    """A REQUEST for an address the server does not own is NAKed, not granted."""
    restart_servers(ctx.host)
    client = Client(ctx.sock, ctx.iface, new_mac(), ctx.host)
    xid = random.getrandbits(32)
    client.send(build_dhcp4(
        REQUEST, client.mac, xid,
        extra=[(OPT_REQUESTED_IP, socket.inet_aton("10.42.0.200")),
               (OPT_SERVER_ID, socket.inet_aton(ctx.host))]))
    reply = client.await_reply(xid, {ACK, NAK})
    if reply is None:
        return True, "10.42.0.200 (outside the pool) was ignored"
    if reply["type"] == ACK:
        return False, "the server ACKed 10.42.0.200, an address outside its pool"
    return True, "10.42.0.200 (outside the pool) was NAKed"


def test_pool_exhaustion(ctx):
    """With a pool of one, the second client gets nothing rather than a duplicate.

    Handing the same address to two clients is worse than refusing the second:
    the first one keeps using it and both break.
    """
    restart_servers(ctx.host, size=1)
    first = Client(ctx.sock, ctx.iface, new_mac(), ctx.host)
    _, ack = lease_once(first)
    if ack is None or ack["type"] != ACK:
        return False, "the first client could not take the only address"
    taken = ack["yiaddr"]

    second = Client(ctx.sock, ctx.iface, new_mac(), ctx.host)
    xid = random.getrandbits(32)
    second.send(build_dhcp4(DISCOVER, second.mac, xid))
    offer = second.await_reply(xid, {OFFER})
    restart_servers(ctx.host)          # leave the pool as we found it

    if offer is None:
        return True, f"pool of 1: {taken} held, the second client was refused"
    if offer["yiaddr"] == taken:
        return False, f"the exhausted pool offered {taken} to a second client"
    return False, f"a pool of 1 offered a second address: {offer['yiaddr']}"


# ---------------------------------------------------------------------------
# DHCPv6 (RFC 8415)
# ---------------------------------------------------------------------------
# Addressed differently from v4 in three ways that all matter here:
#
#   * requests go to the multicast group ff02::1:2, so the device only sees them
#     if it joined - AddressServers::start() does, and forgetting to would make
#     every test below time out rather than fail loudly.
#   * the UDP checksum is MANDATORY over IPv6, so it is computed rather than
#     left zero as in the v4 half.
#   * clients are told apart by DUID, not by hardware address. That is what lets
#     every test here share the HOST's real MAC and link-local address: the
#     device answers to that address, so the kernel handles the neighbour
#     solicitation for us and no NDP has to be written into this script. Vary
#     the DUID, not the address, to be a different client.

V6_SOLICIT, V6_ADVERTISE, V6_REQUEST, V6_REPLY, V6_RELEASE = 1, 2, 3, 7, 8

V6_OPT_CLIENTID = 1
V6_OPT_SERVERID = 2
V6_OPT_IA_NA = 3
V6_OPT_IAADDR = 5
V6_OPT_STATUS = 13
V6_OPT_RAPID_COMMIT = 14

ALL_DHCP_SERVERS = "ff02::1:2"
# The multicast MAC for ff02::1:2: 33:33 then the low 32 bits of the address.
ALL_DHCP_SERVERS_MAC = b"\x33\x33\x00\x01\x00\x02"
V6_SERVER_PORT, V6_CLIENT_PORT = 547, 546


def v6_options(pairs) -> bytes:
    return b"".join(struct.pack("!HH", code, len(value)) + value for code, value in pairs)


def parse_v6_options(blob: bytes) -> list:
    """Every option, in order, as (code, value). A list rather than a dict:
    IA_NA nests IAADDR and a duplicated code is meaningful, not an accident."""
    out, i = [], 0
    while i + 4 <= len(blob):
        code, length = struct.unpack("!HH", blob[i: i + 4])
        if i + 4 + length > len(blob):
            break
        out.append((code, blob[i + 4: i + 4 + length]))
        i += 4 + length
    return out


def build_dhcp6(msg_type, xid: bytes, options) -> bytes:
    return bytes([msg_type]) + xid + v6_options(options)


def ia_na(iaid: int, sub=b"") -> bytes:
    """IA_NA with T1/T2 left to the server."""
    return struct.pack("!III", iaid, 0, 0) + sub


def iaaddr(address: str) -> bytes:
    return struct.pack("!HH", V6_OPT_IAADDR, 24) + socket.inet_pton(
        socket.AF_INET6, address) + struct.pack("!II", 3600, 7200)


def udp6_frame(src_mac, dst_mac, src_ip, dst_ip, src_port, dst_port, payload):
    src = socket.inet_pton(socket.AF_INET6, src_ip)
    dst = socket.inet_pton(socket.AF_INET6, dst_ip)
    length = 8 + len(payload)
    udp = struct.pack("!HHHH", src_port, dst_port, length, 0) + payload

    # The IPv6 pseudo-header checksum is not optional (RFC 8200 section 8.1) -
    # a zero checksum is a malformed datagram here, not the v4 exemption.
    pseudo = src + dst + \
        struct.pack("!I", length) + b"\0\0\0" + bytes([socket.IPPROTO_UDP])
    checksum = raw.checksum(pseudo + udp)
    udp = udp[:6] + struct.pack("!H", checksum or 0xFFFF) + udp[8:]

    header = struct.pack("!IHBB", 6 << 28, length,
                         socket.IPPROTO_UDP, 64) + src + dst
    return raw.ethernet_frame(mac_text(dst_mac), mac_text(src_mac), header + udp,
                              ethertype=0x86DD)


class V6Client:
    """One DHCPv6 client identity: a DUID, sent from the host's own address."""

    def __init__(self, ctx, duid: bytes | None = None):
        self.ctx = ctx
        self.duid = duid if duid is not None else (
            b"\x00\x03\x00\x01" + bytes(random.getrandbits(8) for _ in range(6)))
        self.iaid = random.getrandbits(32)

    def send(self, msg_type, xid, options, dst=ALL_DHCP_SERVERS):
        packet = build_dhcp6(
            msg_type, xid, [(V6_OPT_CLIENTID, self.duid)] + list(options))
        frame = udp6_frame(self.ctx.host_mac, ALL_DHCP_SERVERS_MAC, self.ctx.host_v6,
                           dst, V6_CLIENT_PORT, V6_SERVER_PORT, packet)
        self.ctx.sock.send(frame)

    def await_reply(self, xid, wanted, timeout=4.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.ctx.sock.settimeout(max(0.05, deadline - time.monotonic()))
            try:
                frame = self.ctx.sock.recv(4096)
            except (socket.timeout, TimeoutError, OSError):
                break
            payload = udp6_payload_of(frame, V6_SERVER_PORT, V6_CLIENT_PORT)
            if payload is None or len(payload) < 4:
                continue
            if payload[0] not in wanted or payload[1:4] != xid:
                continue
            return {"type": payload[0], "options": parse_v6_options(payload[4:])}
        return None


def udp6_payload_of(frame: bytes, src_port: int, dst_port: int):
    if len(frame) < 14 or frame[12:14] != b"\x86\xdd":
        return None
    ip = frame[14:]
    if len(ip) < 40 or (ip[0] >> 4) != 6 or ip[6] != socket.IPPROTO_UDP:
        return None
    udp = ip[40:]
    if len(udp) < 8:
        return None
    sport, dport, length = struct.unpack("!HHH", udp[0:6])
    if sport != src_port or dport != dst_port:
        return None
    return udp[8: max(8, length)]


def leased_address_of(reply) -> str | None:
    """The address inside the IA_NA of an ADVERTISE or REPLY, if there is one."""
    for code, value in reply["options"]:
        if code != V6_OPT_IA_NA or len(value) < 12:
            continue
        for sub_code, sub in parse_v6_options(value[12:]):
            if sub_code == V6_OPT_IAADDR and len(sub) >= 16:
                return socket.inet_ntop(socket.AF_INET6, sub[:16])
    return None


def server_duid_of(reply) -> bytes | None:
    for code, value in reply["options"]:
        if code == V6_OPT_SERVERID:
            return value
    return None


def v6_lease_once(client):
    """SOLICIT/ADVERTISE/REQUEST/REPLY. Returns (advertise, reply)."""
    xid = bytes(random.getrandbits(8) for _ in range(3))
    client.send(V6_SOLICIT, xid, [(V6_OPT_IA_NA, ia_na(client.iaid))])
    advertise = client.await_reply(xid, {V6_ADVERTISE})
    if advertise is None:
        return None, None

    address = leased_address_of(advertise)
    duid = server_duid_of(advertise)
    if address is None or duid is None:
        return advertise, None

    xid2 = bytes(random.getrandbits(8) for _ in range(3))
    client.send(V6_REQUEST, xid2,
                [(V6_OPT_SERVERID, duid),
                 (V6_OPT_IA_NA, ia_na(client.iaid, iaaddr(address)))])
    return advertise, client.await_reply(xid2, {V6_REPLY})


def test_v6_solicit_advertise(ctx):
    """The DHCPv6 server answers a SOLICIT with an address from its pool.

    Also the only check that the device joined ff02::1:2 - a server that did not
    would simply never see the SOLICIT.
    """
    restart_servers(ctx.host)
    client = V6Client(ctx)
    xid = bytes(random.getrandbits(8) for _ in range(3))
    client.send(V6_SOLICIT, xid, [(V6_OPT_IA_NA, ia_na(client.iaid))])
    advertise = client.await_reply(xid, {V6_ADVERTISE})
    if advertise is None:
        return False, "no ADVERTISE (is the device joined to ff02::1:2?)"
    address = leased_address_of(advertise)
    if address is None:
        return False, "the ADVERTISE carried no IA_NA/IAADDR"
    if server_duid_of(advertise) is None:
        return False, "the ADVERTISE carried no Server Identifier"

    # REGRESSION: the pool once wrapped onto the subnet-router anycast address,
    # which is the all-zero host part of the prefix and belongs to no client.
    packed = socket.inet_pton(socket.AF_INET6, address)
    if packed[8:] == b"\0" * 8:
        return False, f"advertised {address}, the subnet-router anycast address"
    return True, f"ADVERTISE {address}"


def test_v6_request_reply(ctx):
    """A REQUEST for the advertised address is REPLYed and consumes a lease."""
    restart_servers(ctx.host)
    client = V6Client(ctx)
    advertise, reply = v6_lease_once(client)
    if advertise is None:
        return False, "no ADVERTISE"
    if reply is None:
        return False, "no REPLY to a REQUEST for the advertised address"
    address = leased_address_of(reply)
    if address is None:
        return False, "the REPLY carried no address"
    if address != leased_address_of(advertise):
        return False, f"REPLY gave {address}, ADVERTISE offered {leased_address_of(advertise)}"

    status = dhcpd_status(ctx.host)
    if status.get("v6leases", 0) != 1:
        return False, f"v6 lease table shows {status.get('v6leases')} after one REPLY, want 1"
    return True, f"REPLY {address}, one v6 lease held"


def test_v6_release(ctx):
    """RELEASE naming the right server frees the v6 lease."""
    restart_servers(ctx.host)
    client = V6Client(ctx)
    advertise, reply = v6_lease_once(client)
    if reply is None:
        return False, "could not take a v6 lease to release"
    address = leased_address_of(reply)
    duid = server_duid_of(reply) or server_duid_of(advertise)
    if address is None or duid is None:
        return False, "the REPLY carried no address or no server identifier"

    xid = bytes(random.getrandbits(8) for _ in range(3))
    client.send(V6_RELEASE, xid,
                [(V6_OPT_SERVERID, duid),
                 (V6_OPT_IA_NA, ia_na(client.iaid, iaaddr(address)))])
    client.await_reply(xid, {V6_REPLY})
    time.sleep(0.5)

    status = dhcpd_status(ctx.host)
    if status.get("v6leases", 1) != 0:
        return False, f"RELEASE left {status.get('v6leases')} v6 leases held"
    return True, f"{address} released, v6 lease table empty"


def test_v6_release_foreign_server_id(ctx):
    """A RELEASE naming a different server DUID must not free our v6 lease.

    REGRESSION, and the v4 half of this suite found the same hole open on the
    v4 side: RELEASE was unauthenticated here until 2026-08-11. Corrupt the
    server DUID by one byte and the server must ignore the message entirely.
    """
    restart_servers(ctx.host)
    client = V6Client(ctx)
    advertise, reply = v6_lease_once(client)
    if reply is None:
        return False, "could not take a v6 lease"
    address = leased_address_of(reply)
    original = server_duid_of(reply) or server_duid_of(advertise)
    if address is None or not original:
        return False, "the REPLY carried no address or no server identifier"
    duid = bytearray(original)
    duid[-1] ^= 0xFF                      # somebody else's server identifier

    xid = bytes(random.getrandbits(8) for _ in range(3))
    client.send(V6_RELEASE, xid,
                [(V6_OPT_SERVERID, bytes(duid)),
                 (V6_OPT_IA_NA, ia_na(client.iaid, iaaddr(address)))])
    time.sleep(0.5)

    status = dhcpd_status(ctx.host)
    if status.get("v6leases", 0) != 1:
        return False, ("a RELEASE naming another server's DUID freed the lease - "
                       f"v6leases now {status.get('v6leases')}")
    return True, f"{address} kept: a RELEASE naming another server was refused"


def test_v6_overlong_duid(ctx):
    """A DUID longer than RFC 8415 allows must not consume a lease.

    REGRESSION: a DUID over 128 octets was accepted, a lease was committed, and
    the REPLY could not carry the client id back - so every client discarded it
    and the address was spent for ever. One leaked per attempt, and clients
    retry, so a handful of malformed SOLICITs emptied the pool permanently.
    """
    restart_servers(ctx.host)
    before = dhcpd_status(ctx.host).get("v6leases", 0)
    # The test's isolation, checked rather than assumed: this case once failed only after the v6 cases before it
    # (T1S, 2026-08-27), and "the pool filled across tests" was the guess. A restart empties the pool
    # (Dhcpv6Server::start resets it); one that did not would show here, by name.
    if before != 0:
        return False, (f"the restart left {before} v6 lease(s) held: the cases before this one leak into it "
                       "(dhcpd stop/start did not reach the device?)")

    # RAPID COMMIT, and that detail is the whole test.
    #
    # A plain SOLICIT is answered with an ADVERTISE and commits NOTHING, so a
    # version of this test that sent one passed just as happily with the length
    # cap removed - it was watching a path that never allocates. Rapid commit
    # (RFC 8415 section 18.2.1) makes the server allocate and REPLY from the
    # single message, which is the path that burned the lease.
    # The cap is MaxDuidOctets = 130 on the wire (a 128-octet identifier plus
    # the 2 type octets, RFC 8415 section 11.1). 131 is the first length the
    # server must refuse; 129/130 are CONFORMING and belong in the positive
    # case below, not here - this test asserted on 129 until 2026-08-17, when
    # the cap moved from a home-grown 128 to the RFC's 130 and a conforming
    # 129-octet DUID rightly started being served.
    for length in (131, 200, 400):
        client = V6Client(ctx, duid=bytes([0xAB]) * length)
        xid = bytes(random.getrandbits(8) for _ in range(3))
        client.send(V6_SOLICIT, xid,
                    [(V6_OPT_IA_NA, ia_na(client.iaid)), (V6_OPT_RAPID_COMMIT, b"")])
        client.await_reply(xid, {V6_ADVERTISE, V6_REPLY}, timeout=1.0)
    time.sleep(0.5)

    after = dhcpd_status(ctx.host).get("v6leases", 0)
    if after != before:
        return False, (f"three over-long DUIDs burned {after - before} lease(s) "
                       "that no client can ever use")

    # The boundary from the other side: a maximum-size CONFORMING DUID must be
    # served, and the REPLY must echo the full client id back - that echo is
    # what proves the reply buffer really fits the worst case, which was the
    # original failure mode (lease committed, id not echoed, client discards).
    # Four seconds, as every other wait of this suite: the REPLY goes to the host's link-local address, and a
    # device that has to resolve it first (one NDP retry is a second) may answer after the two seconds that stood
    # here. An ADVERTISE is taken too, so that a refusal says which one it was.
    boundary = V6Client(ctx, duid=bytes([0xCD]) * 130)
    xid = bytes(random.getrandbits(8) for _ in range(3))
    boundary.send(V6_SOLICIT, xid,
                  [(V6_OPT_IA_NA, ia_na(boundary.iaid)), (V6_OPT_RAPID_COMMIT, b"")])
    reply = boundary.await_reply(xid, {V6_REPLY, V6_ADVERTISE}, timeout=4.0)
    if reply is None:
        held = dhcpd_status(ctx.host).get("v6leases", "?")
        return False, (f"a conforming 130-octet DUID got no answer in 4 s ({held} v6 lease(s) held): "
                       "the SOLICIT or its REPLY was lost, or the cap is off by one")
    if reply["type"] != V6_REPLY:
        status = next((int.from_bytes(value[:2], "big") for code, value in reply["options"]
                       if code == V6_OPT_STATUS and len(value) >= 2), None)
        held = dhcpd_status(ctx.host).get("v6leases", "?")
        return False, (f"a conforming 130-octet DUID got an ADVERTISE, not the rapid-commit REPLY (status "
                       f"{status}, 2 = NoAddrsAvail; {held} v6 lease(s) held)")
    echoed = next(
        (value for code, value in reply["options"] if code == V6_OPT_CLIENTID), None)
    if echoed != boundary.duid:
        return False, "the REPLY did not echo the full 130-octet client id back"

    # And the server must still be usable afterwards.
    ok_client = V6Client(ctx)
    _, reply = v6_lease_once(ok_client)
    if reply is None:
        return False, "the server stopped answering after over-long DUIDs"
    return True, ("131/200/400-octet DUIDs burned no lease; a conforming 130-octet "
                  "DUID is served with its id echoed; the server still serves")


TESTS = [
    ("discover-offer", test_discover_offer),
    ("request-ack", test_request_ack),
    ("lease-stability", test_lease_stability),
    ("release", test_release),
    ("release-foreign-server-id", test_release_foreign_server_id),
    ("request-outside-pool", test_request_outside_pool),
    ("pool-exhaustion", test_pool_exhaustion),
    ("v6-solicit-advertise", test_v6_solicit_advertise),
    ("v6-request-reply", test_v6_request_reply),
    ("v6-release", test_v6_release),
    ("v6-release-foreign-server-id", test_v6_release_foreign_server_id),
    ("v6-overlong-duid", test_v6_overlong_duid),
]


def host_link_local(iface: str) -> str | None:
    """This host's fe80:: address on `iface`.

    The v6 tests source their packets from it rather than from an invented
    address, so the device's replies are neighbour-solicited for an address the
    kernel already defends. Inventing one would mean answering NDP by hand, and
    DHCPv6 tells clients apart by DUID anyway - so sharing one address across
    every synthetic client costs nothing.
    """
    try:
        out = subprocess.run(["ip", "-6", "addr", "show", "dev", iface],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[0] == "inet6" and fields[1].startswith("fe80:"):
            return fields[1].split("/")[0]
    return None


def host_mac_of(iface: str) -> bytes | None:
    try:
        with open(f"/sys/class/net/{iface}/address") as f:
            return bytes(int(part, 16) for part in f.read().strip().split(":"))
    except OSError:
        return None


def ctx_probe_v6_missing(iface: str) -> bool:
    return host_link_local(iface) is None or host_mac_of(iface) is None


class Context:
    def __init__(self, host, iface, sock):
        self.host = host
        self.iface = iface
        self.sock = sock
        self.host_v6 = host_link_local(iface)
        self.host_mac = host_mac_of(iface)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", nargs="?", default="10.42.0.65")
    ap.add_argument("--iface", default=None, help="interface the device is on")
    ap.add_argument("-t", "--test", action="append", metavar="NAME",
                    help="run only these tests")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()

    if args.list:
        for name, fn in TESTS:
            print(f"  {name:28} {(fn.__doc__ or '').splitlines()[0]}")
        return 0

    raw.relaunch_via_helper(__file__)

    # Every test here drives the device's own DHCP servers over the admin
    # port, and only a build with Traits::DhcpServerControl has them - the
    # radio's does not. That is a property of the firmware, not a defect, so
    # it is a SKIP: reporting FAIL blames the stack for a feature nobody asked
    # it to compile, and reporting PASS would claim coverage that never ran
    # (audit 2026-08-21, first radio run).
    try:
        dhcpd_status(args.host)
    except RuntimeError as why:
        print(f"    [{YELLOW}skip{RESET}] {why}")
        return SKIPPED
    except OSError:
        pass    # unreachable is a real failure; let the tests report it

    # route_to returns (iface, our_ip, device_mac); only the first is wanted.
    # Taking the whole tuple made the standalone path (no --iface) die with an
    # opaque "AF_PACKET address must be a tuple" - run_all.sh always passes
    # --iface, so nothing exercised it (found 2026-08-21).
    iface = args.iface or raw.route_to(args.host)[0]
    if not iface:
        print("could not work out which interface the device is on; pass --iface",
              file=sys.stderr)
        return 2

    sock = raw.open_packet(iface)
    if sock is None:
        print(f"{RED}no AF_PACKET socket{RESET} - run 'sudo ./scripts/enable_raw_tests.sh' once",
              file=sys.stderr)
        return 2

    print(f"DHCP server suite against {args.host} on {iface}")
    try:
        status = dhcpd_status(args.host)
    except (RuntimeError, OSError) as e:
        print(f"{RED}{e}{RESET}", file=sys.stderr)
        return 2
    print(f"  device pool {status.get('pool_base')}/{status.get('pool_size')}, "
          f"currently {'running' if status['running'] else 'stopped'}")
    selected = [(n, f) for n, f in TESTS if not args.test or n in args.test]
    # The v6 tests source their packets from this host's fe80:: address; without one they cannot
    # run - but the v4 tests need no IPv6 at all, so they still run and the v6 ones are SKIPPED
    # (reported, not passed and not failed).
    skipped = []
    if ctx_probe_v6_missing(iface):
        skipped = [n for n, _ in selected if n.startswith("v6-")]
        selected = [(n, f) for n, f in selected if not n.startswith("v6-")]
        print(
            f"{YELLOW}no fe80:: address or MAC on {iface}{RESET} - skipping {len(skipped)} v6 test(s)")
    ctx = Context(args.host, iface, sock)
    results = []
    for name, fn in selected:
        print(f"\n--- {name}: {(fn.__doc__ or '').splitlines()[0]}")
        try:
            ok, detail = fn(ctx)
        except Exception as e:                       # noqa: BLE001 - report, do not abort
            ok, detail = False, f"{type(e).__name__}: {e}"
        print(f"    {detail}")
        results.append((name, ok, detail))

    # However this ends, do not leave a DHCP server running on the link.
    try:
        admin(args.host, "dhcpd stop")
    except OSError:
        print(f"{YELLOW}could not stop the device's DHCP server - do it by hand{RESET}",
              file=sys.stderr)

    print("\n=== SUMMARY")
    failed = 0
    for name, ok, detail in results:
        mark = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
        print(f"  [{mark}] {name:28} {detail}")
        failed += 0 if ok else 1
    for name in skipped:
        print(f"  [{YELLOW}skip{RESET}] {name:28} no fe80:: address on {iface}")
    print(f"  --> {len(results) - failed}/{len(results)} passed" +
          (f", {len(skipped)} skipped" if skipped else ""))
    if failed:
        return 1
    return SKIPPED if skipped and not results else 0


if __name__ == "__main__":
    sys.exit(main())
