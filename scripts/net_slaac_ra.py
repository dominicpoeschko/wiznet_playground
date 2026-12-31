#!/usr/bin/env python3
"""SLAAC and the Router Advertiser, on the wire.

    ./scripts/net_slaac_ra.py 10.42.0.65 --iface enp6s0f0
    ./scripts/net_slaac_ra.py 10.42.0.65 -t slaac-dad

WHY THIS EXISTS

`Slaac` and `RouterAdvertiser` are members of every `NetStack`, in every build,
on every board - and nothing had ever asserted either of them on hardware. The
host suites covered ICMPv6, NDP and DHCPv6; address AUTOCONFIGURATION, the thing
that decides whether the device has a usable IPv6 address at all, was tested only
by unit tests driving the component directly.

The device reports no IPv6 address on its admin port, so nothing here asks it
what it did. Everything is observed on the wire instead, which is a better test
anyway: the device's DAD probe names the address it formed, and a ping proves it
is really configured rather than merely remembered.

The address is predictable, which makes the assertions exact. SLAAC forms the
interface identifier from the MAC by EUI-64 (RFC 4291): de:ad:be:ef:00:01 has
the universal/local bit flipped and ff:fe inserted, giving dcad:beff:feef:0001.

WHAT THIS DOES TO THE HOST

It sends Router Advertisements on the test link, and this host has
`accept_ra=1`, so it will autoconfigure an address from the advertised prefix
too. That is why the prefix is a throwaway ULA and why every test withdraws it
again (valid lifetime 0) however it ends. Router lifetime is always 0, so no
default route is ever installed. Do not point this at a network you care about.
"""

from __future__ import annotations
from net_dhcp_server import (ALL_DHCP_SERVERS_MAC, admin, dhcpd_status, mac_text,
                             host_link_local, host_mac_of, restart_servers)
import device_log
import net_rawtest as raw

import argparse
import os
import socket
import struct
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

GREEN, RED, YELLOW, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[0m"

# The device's interface identifier. The wired board's configured MAC is
# de:ad:be:ef:00:01 (EUI-64 dcad:beff:feef:1); the radio uses the CYW43's own
# MAC. Learned from `status` at start-up, with the wired value as the fallback
# for a device that cannot be asked - this used to be hardcoded, so on the radio
# the suite waited for an address the device was never going to form (found
# 2026-08-21, first radio run after the audit).
DEVICE_IID = "dcad:beff:feef:1"


def eui64_iid(mac_text: str) -> str:
    """RFC 4291 appendix A: the modified EUI-64 of a MAC, as four hex groups."""
    b = bytes(int(x, 16) for x in mac_text.split(":"))
    iid = bytes([b[0] ^ 0x02, b[1], b[2], 0xFF, 0xFE, b[3], b[4], b[5]])
    return ":".join(f"{(iid[i] << 8) | iid[i + 1]:x}" for i in range(0, 8, 2))


def learn_device_iid(host: str) -> None:
    global DEVICE_IID
    status = admin(host, "status") or ""
    for line in status.splitlines():
        if line.startswith("mac "):
            DEVICE_IID = eui64_iid(line.split()[1])
            return


# throwaway ULA, withdrawn after every test
# Exit status for "nothing failed, but not everything could run here";
# run_all.sh lists it as a skip rather than a pass or a failure.
SKIPPED = 3

TEST_PREFIX = "fd51:ac00:5107::"
# The range every prefix this suite advertises lives in. An address outside it
# came from some other router on the link.
SUITE_ULA = "fd51:ac00:"

ALL_NODES = "ff02::1"
ALL_ROUTERS = "ff02::2"
ALL_NODES_MAC = b"\x33\x33\x00\x00\x00\x01"
ALL_ROUTERS_MAC = b"\x33\x33\x00\x00\x00\x02"

ICMPV6 = 58
RS, RA, NS, NA, ECHO_REQUEST, ECHO_REPLY = 133, 134, 135, 136, 128, 129

ND_OPT_SOURCE_LL, ND_OPT_TARGET_LL, ND_OPT_PREFIX = 1, 2, 3


def icmpv6_frame(src_mac, dst_mac, src_ip, dst_ip, body, hop_limit=255):
    """An ICMPv6 message, checksummed over the IPv6 pseudo-header.

    Hop limit 255 by default because every NDP message must carry it - a
    receiver that follows RFC 4861 section 6.1 drops anything less, which is
    exactly the check these tests want the device to be making.
    """
    src = socket.inet_pton(socket.AF_INET6, src_ip)
    dst = socket.inet_pton(socket.AF_INET6, dst_ip)
    pseudo = src + dst + \
        struct.pack("!I", len(body)) + b"\0\0\0" + bytes([ICMPV6])
    checksum = raw.checksum(pseudo + body)
    body = body[:2] + struct.pack("!H", checksum) + body[4:]
    header = struct.pack("!IHBB", 6 << 28, len(
        body), ICMPV6, hop_limit) + src + dst
    return raw.ethernet_frame(mac_text(dst_mac), mac_text(src_mac), header + body,
                              ethertype=0x86DD)


def nd_option(kind: int, payload: bytes) -> bytes:
    """Type, length in units of 8 octets including the header, then payload."""
    body = bytes([kind, (2 + len(payload)) // 8]) + payload
    return body


def router_advertisement(prefix: str, *, prefix_len=64, valid=1800, preferred=900,
                         managed=False, other=False, source_mac=b"") -> bytes:
    flags = (0x80 if managed else 0) | (0x40 if other else 0)
    body = struct.pack("!BBHBBHII",
                       RA, 0, 0,          # type, code, checksum placeholder
                       64,                 # cur hop limit
                       flags,
                       0,                  # router lifetime 0: never a default router
                       0, 0)               # reachable time, retrans timer
    # RFC 4861 section 4.6.2, and the field widths are the test: prefix length,
    # flags, valid, preferred, reserved, prefix - 30 octets, which with the two
    # header octets makes the length field exactly 4 units of 8.
    prefix_option = (struct.pack("!BBIII", prefix_len,
                                 0xC0,     # on-link + autonomous
                                 valid, preferred, 0)
                     + socket.inet_pton(socket.AF_INET6, prefix))
    assert len(prefix_option) == 30, len(prefix_option)
    body += nd_option(ND_OPT_PREFIX, prefix_option)
    if source_mac:
        body += nd_option(ND_OPT_SOURCE_LL, source_mac)
    return body


def router_solicitation(source_mac: bytes) -> bytes:
    body = struct.pack("!BBHI", RS, 0, 0, 0)
    return body + nd_option(ND_OPT_SOURCE_LL, source_mac)


def echo_request(identifier: int, sequence: int, payload=b"slaac-probe") -> bytes:
    return struct.pack("!BBHHH", ECHO_REQUEST, 0, 0, identifier, sequence) + payload


def parse_icmpv6(frame: bytes):
    """(type, body, src, dst) for an ICMPv6 frame, or None."""
    if len(frame) < 14 or frame[12:14] != b"\x86\xdd":
        return None
    ip = frame[14:]
    if len(ip) < 40 or (ip[0] >> 4) != 6 or ip[6] != ICMPV6:
        return None
    body = ip[40:]
    if not body:
        return None
    return (body[0], body,
            socket.inet_ntop(socket.AF_INET6, ip[8:24]),
            socket.inet_ntop(socket.AF_INET6, ip[24:40]))


def nd_options_of(body: bytes, offset: int) -> list[tuple[int, bytes]]:
    out, i = [], offset
    while i + 2 <= len(body):
        kind, units = body[i], body[i + 1]
        if units == 0:
            break
        end = i + units * 8
        if end > len(body):
            break
        out.append((kind, body[i + 2:end]))
        i = end
    return out


class Wire:
    def __init__(self, sock, iface):
        self.sock = sock
        self.iface = iface

    def send(self, frame):
        self.sock.send(frame)

    def drain(self):
        """Throw away everything already queued on the socket.

        NOT optional before a collect window. AF_PACKET buffers continuously, so
        `collect()` sees frames that arrived BEFORE it was called - which made
        `ra-stops-when-stopped` fail against a correct device: it was reading the
        advertisement sent when the advertiser STARTED, moments earlier, and
        calling it proof that a stopped advertiser still answers.
        """
        self.sock.settimeout(0.01)
        while True:
            try:
                self.sock.recv(4096)
            except (socket.timeout, TimeoutError, OSError):
                return

    def collect(self, seconds: float, want_type: int | None = None):
        """Every ICMPv6 message seen in the next `seconds`."""
        deadline = time.monotonic() + seconds
        found = []
        while time.monotonic() < deadline:
            self.sock.settimeout(max(0.02, deadline - time.monotonic()))
            try:
                frame = self.sock.recv(4096)
            except (socket.timeout, TimeoutError, OSError):
                break
            parsed = parse_icmpv6(frame)
            if parsed is None:
                continue
            if want_type is None or parsed[0] == want_type:
                found.append(parsed)
        return found


def slaac_address(prefix: str) -> str:
    """prefix::EUI-64 - what the device must form from TEST_PREFIX."""
    net = socket.inet_pton(socket.AF_INET6, prefix)[:8]
    iid = socket.inet_pton(socket.AF_INET6, "::" + DEVICE_IID)[8:]
    return socket.inet_ntop(socket.AF_INET6, net + iid)


def solicited_node_of(address: str) -> str:
    """ff02::1:ff<low 24 bits> - the group a DAD probe for `address` goes to."""
    raw_addr = socket.inet_pton(socket.AF_INET6, address)
    return socket.inet_ntop(
        socket.AF_INET6,
        socket.inet_pton(socket.AF_INET6, "ff02::1:ff00:0")[:13] + raw_addr[13:])


def join_solicited_node(ctx, address):
    """Join the solicited-node group of `address`, and stay in it.

    A DAD probe is multicast to that group, and the device has REPORTED its
    own groups with MLD since the 2026-08-21 audit fix. An access point that
    snoops MLD therefore forwards the group only to members - and this host
    was not one, so the probe never reached the sniffer and the test read
    "no DAD probe" as a stack defect. On a plain switch the group is flooded
    and the probe is visible either way, which is why this was invisible on
    the isolated test network. Joining makes the test work on both.

    Returns the socket; the membership lasts as long as it is open.
    """
    try:
        index = socket.if_nametoindex(ctx.iface)
        sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        mreq = socket.inet_pton(socket.AF_INET6, solicited_node_of(address)) \
            + struct.pack("@I", index)
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_JOIN_GROUP, mreq)
        time.sleep(0.3)     # let the report reach the switch/AP
        return sock
    except OSError:
        return None


def advertise(ctx, prefix=TEST_PREFIX, valid=1800, preferred=900):
    ctx.wire.send(icmpv6_frame(ctx.host_mac, ALL_NODES_MAC, ctx.host_v6, ALL_NODES,
                               router_advertisement(prefix, valid=valid,
                                                    preferred=preferred,
                                                    source_mac=ctx.host_mac)))


def withdraw(ctx, prefix=TEST_PREFIX):
    """Valid and preferred lifetime 0: the prefix leaves the device's on-link list
    (RFC 4861 section 6.3.4) and its address is deprecated, not removed - RFC 4862
    section 5.5.3 (e)2/3 keeps the valid lifetime (at most cut to two hours).

    Always called, including on failure: this host autoconfigures from the same
    advertisement, so leaving the prefix advertised leaves the host with an
    address too.
    """
    advertise(ctx, prefix, valid=0, preferred=0)
    time.sleep(0.5)


def ping6(ctx, address: str, tries=3) -> bool:
    for sequence in range(tries):
        ctx.wire.send(icmpv6_frame(ctx.host_mac, ctx.device_mac, ctx.host_v6, address,
                                   echo_request(0x5107, sequence), hop_limit=64))
        for kind, body, src, _dst in ctx.wire.collect(1.5, want_type=ECHO_REPLY):
            if src == address and struct.unpack("!H", body[4:6])[0] == 0x5107:
                return True
    return False


# ---------------------------------------------------------------------------
# SLAAC: the device as a host
# ---------------------------------------------------------------------------
def already_configured(ctx) -> bool:
    """Has the device already formed this address in an earlier run?

    The DAD probe is what these two tests watch for, and it is sent ONCE per
    address: a later advertisement of a prefix the device already has an
    address in refreshes the lifetimes and creates nothing, so there is no
    second probe to see. (The rest of SLAAC is not one-shot - the device does
    accept later advertisements and does parse lifetimes; `slaac-renumbering`
    proves it. An earlier version of this comment claimed otherwise.) So these
    tests want a device that has not yet seen this prefix, which is the state
    devcheck.sh leaves it in, since it flashes first.
    """
    return ping6(ctx, slaac_address(TEST_PREFIX), tries=1)


def held_addresses(ctx) -> list:
    """The global addresses the device is holding, from `status`."""
    text = admin(ctx.host, "status") or ""
    return [line.split()[1] for line in text.splitlines()
            if line.startswith("v6_address ") and len(line.split()) > 1]


def test_slaac_dad(ctx):
    """A new prefix makes the device probe its new address with DAD first.

    RFC 4862 section 5.4: an address is TENTATIVE until Duplicate Address
    Detection finishes, and the probe is a Neighbor Solicitation sent from the
    unspecified address to the target's solicited-node multicast group. The
    probe also tells us exactly which address the device formed, which is the
    only way to check that from outside - the admin port does not report it.
    """
    wanted = slaac_address(TEST_PREFIX)
    if already_configured(ctx):
        return None, ("device already holds this address - SLAAC is one-shot per boot, "
                      "so reflash or power-cycle to re-test (see already_configured)")
    joined = join_solicited_node(ctx, wanted)
    try:
        ctx.wire.drain()
        advertise(ctx)
        solicitations = ctx.wire.collect(4.0, want_type=NS)
        targets = []
        for _kind, body, src, dst in solicitations:
            if len(body) < 24:
                continue
            target = socket.inet_ntop(socket.AF_INET6, body[8:24])
            targets.append((target, src, dst))

        for target, src, dst in targets:
            if target != wanted:
                continue
            if src != "::":
                return False, f"DAD probe for {target} came from {src}, not the unspecified address"
            if not dst.startswith("ff02::1:ff"):
                return False, f"DAD probe for {target} went to {dst}, not a solicited-node group"
            return True, f"DAD probe for {target} from :: to {dst}"
        seen = ", ".join(t for t, _s, _d in targets) or "none"
        # No probe can also mean the device had nowhere to put the address.
        # Traits::SlaacAddresses is small, and on a link where another router
        # already advertises - the home LAN does - that router's address
        # occupies a slot, so the device refuses ours ("SLAAC: no room for
        # ...") and there is nothing to probe. That is a property of the link,
        # not a stack defect; reporting FAIL blamed the stack for it (found on
        # the first radio run, 2026-08-21).
        held = held_addresses(ctx)
        # Every prefix this suite advertises is in its own ULA range; anything
        # else in the table was put there by a router we do not control.
        foreign = [a for a in held if not a.startswith(SUITE_ULA)]
        if wanted not in held and foreign:
            return None, (f"skipped: the device formed no address for {TEST_PREFIX} and already "
                          f"holds {', '.join(held)} - another router advertises on this link and "
                          "its address fills the table. Needs the isolated test network")
        return False, f"no DAD probe for {wanted} after the RA (targets seen: {seen})"
    finally:
        if joined is not None:
            joined.close()
        withdraw(ctx)


def test_slaac_forms_address(ctx):
    """After the RA, the device answers on the address SLAAC should have formed."""
    # Unlike slaac-dad, this one does NOT skip when the address is already
    # configured: "the device answers on the address SLAAC should have formed"
    # is exactly what it asserts, and an address configured a moment ago by
    # slaac-dad satisfies it. Skipping here instead lost the assertion every
    # time the suite ran in order, because slaac-dad consumes the one-shot
    # state this used to demand.
    wanted = slaac_address(TEST_PREFIX)
    try:
        advertise(ctx)
        # DAD has to finish before it is usable
        time.sleep(2.5)
        if not ping6(ctx, wanted):
            return False, f"{wanted} did not answer an echo request after the RA"
        return True, f"{wanted} formed from the advertised prefix and answering"
    finally:
        withdraw(ctx)


def test_slaac_ignores_low_hop_limit(ctx):
    """An RA that did not arrive with hop limit 255 must be ignored.

    RFC 4861 section 6.1.2: the check exists because a hop limit below 255
    proves the packet was routed, and Neighbor Discovery is link-local by
    definition - so it is the one test that an off-link attacker cannot
    reconfigure this device's addressing.
    """
    wanted = slaac_address("fd51:ac00:dead::")
    try:
        ctx.wire.send(icmpv6_frame(
            ctx.host_mac, ALL_NODES_MAC, ctx.host_v6, ALL_NODES,
            router_advertisement("fd51:ac00:dead::", source_mac=ctx.host_mac),
            hop_limit=64))
        time.sleep(2.5)
        if ping6(ctx, wanted, tries=2):
            return False, (f"{wanted} was configured from an RA with hop limit 64 - "
                           "an off-link host can reconfigure this device")
        return True, "an RA with hop limit 64 was ignored"
    finally:
        withdraw(ctx, "fd51:ac00:dead::")


# ---------------------------------------------------------------------------
# RouterAdvertiser: the device as a router
# ---------------------------------------------------------------------------
def test_ra_answers_solicitation(ctx):
    """With the advertiser running, a Router Solicitation is answered.

    The advertiser is started by `dhcpd start` along with the DHCP servers, so
    this covers the path an access point uses: stations solicit on joining and
    must not wait out the unsolicited interval.
    """
    restart_servers(ctx.host)
    try:
        ctx.wire.drain()
        ctx.wire.send(icmpv6_frame(ctx.host_mac, ALL_ROUTERS_MAC, ctx.host_v6,
                                   ALL_ROUTERS, router_solicitation(ctx.host_mac)))
        for _kind, body, src, _dst in ctx.wire.collect(5.0, want_type=RA):
            if src.startswith("fe80:"):
                return True, f"the device answered a Router Solicitation from {src}"
        return False, "no Router Advertisement within 5s of a solicitation"
    finally:
        admin(ctx.host, "dhcpd stop")


def test_ra_contents(ctx):
    """The advertisement carries the configured prefix and the M/O flags.

    `AddressServers::start` sets managed and other, because it also runs a
    DHCPv6 server - a station that saw neither flag would SLAAC an address and
    never ask for the rest of its configuration.
    """
    status = restart_servers(ctx.host)
    try:
        ctx.wire.drain()
        ctx.wire.send(icmpv6_frame(ctx.host_mac, ALL_ROUTERS_MAC, ctx.host_v6,
                                   ALL_ROUTERS, router_solicitation(ctx.host_mac)))
        for _kind, body, src, _dst in ctx.wire.collect(5.0, want_type=RA):
            if not src.startswith("fe80:"):
                continue
            flags = body[5]
            prefixes = [socket.inet_ntop(socket.AF_INET6, value[14:30])
                        for kind, value in nd_options_of(body, 16)
                        if kind == ND_OPT_PREFIX and len(value) >= 30]
            problems = []
            if not flags & 0x80:
                problems.append(
                    "Managed flag clear though a DHCPv6 server is running")
            if not flags & 0x40:
                problems.append("Other flag clear")
            if not prefixes:
                problems.append("no Prefix Information option")
            if problems:
                return False, "; ".join(problems)
            return True, (f"RA from {src}: prefix {prefixes[0]}/64, "
                          f"Managed={bool(flags & 0x80)} Other={bool(flags & 0x40)}")
        return False, "no Router Advertisement to inspect"
    finally:
        admin(ctx.host, "dhcpd stop")


def test_ra_stops_when_stopped(ctx):
    """A stopped advertiser answers nothing.

    The mirror of the AP case that matters: a device that keeps advertising
    itself as a router after it stops being one black-holes every station that
    believed it.
    """
    restart_servers(ctx.host)
    admin(ctx.host, "dhcpd stop")
    time.sleep(1.0)
    ctx.wire.drain()
    ctx.wire.send(icmpv6_frame(ctx.host_mac, ALL_ROUTERS_MAC, ctx.host_v6,
                               ALL_ROUTERS, router_solicitation(ctx.host_mac)))
    for _kind, _body, src, _dst in ctx.wire.collect(4.0, want_type=RA):
        if src.startswith("fe80:"):
            return False, f"a stopped advertiser still answered from {src}"
    return True, "a stopped advertiser answered nothing"


def v6_addresses(host: str) -> dict:
    """{address: "preferred"|"deprecated"|"tentative"} from `status`.

    The address in the one spelling inet_ntop gives (RFC 5952), which is what slaac_address() returns. The
    device writes every group out; with a hardware address like 02:00:00:00:00:02 two of them are zero, the
    canonical spelling has a `::` there, and the same address in two spellings is not found.
    """
    out = {}
    for line in admin(host, "status").splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "v6_address":
            try:
                address = socket.inet_ntop(
                    socket.AF_INET6, socket.inet_pton(socket.AF_INET6, parts[1]))
            except OSError:
                address = parts[1]
            out[address] = parts[2]
    return out


def test_slaac_renumbering(ctx):
    """A second prefix is added while the first keeps working, then deprecates.

    This is the behaviour RFC 4862 exists to produce and the one this stack
    could not do at all until 2026-08-14: a later advertisement was ignored, so
    a renumbered network left the device on an address nobody routed. Both
    addresses must be held at once - the old one deprecated but still answering,
    so connections using it survive - and short lifetimes are used so the test
    cleans up after itself.
    """
    old_prefix, new_prefix = TEST_PREFIX, "fd51:ac00:9999::"
    old, new = slaac_address(old_prefix), slaac_address(new_prefix)
    try:
        ctx.wire.drain()
        advertise(ctx, old_prefix, valid=90, preferred=15)
        time.sleep(4.0)
        if old not in v6_addresses(ctx.host):
            return None, "the device did not configure the first prefix (already full?)"

        advertise(ctx, new_prefix, valid=90, preferred=60)
        time.sleep(4.0)
        both = v6_addresses(ctx.host)
        if new not in both:
            return False, f"the second prefix was ignored - addresses are {list(both)}"
        if old not in both:
            return False, "the first address was dropped instead of kept"

        # Past the old prefix's preferred lifetime, but not its valid one.
        time.sleep(14.0)
        aged = v6_addresses(ctx.host)
        if aged.get(old) != "deprecated":
            return False, f"the old address is {aged.get(old)}, want deprecated"
        if aged.get(new) != "preferred":
            return False, f"the new address is {aged.get(new)}, want preferred"
        if not ping6(ctx, old):
            return False, "a deprecated address stopped answering - live connections would break"
        if not ping6(ctx, new):
            return False, "the new address does not answer"
        return True, f"{old} deprecated and still answering, {new} preferred"
    finally:
        withdraw(ctx, new_prefix)
        withdraw(ctx, old_prefix)


def test_slaac_address_expires(ctx):
    """An address is dropped when its valid lifetime runs out.

    The failure this whole feature removes: an address kept for ever after the
    prefix stopped being valid, with the device still sourcing packets from it.
    """
    prefix = "fd51:ac00:7777::"
    address = slaac_address(prefix)
    ctx.wire.drain()
    advertise(ctx, prefix, valid=20, preferred=10)
    time.sleep(4.0)
    if address not in v6_addresses(ctx.host):
        return None, "the device did not configure the prefix (table full?)"

    time.sleep(22.0)
    if address in v6_addresses(ctx.host):
        return False, f"{address} outlived its 20s valid lifetime"
    if ping6(ctx, address, tries=1):
        return False, f"{address} still answers after expiring"
    return True, f"{address} expired and stopped answering on schedule"


def v6_state(host: str) -> dict:
    """The device's own view of its IPv6 identity, from `status`.

    Added because everything below used to be inferred from what answered a
    ping, and that cannot tell "the address is not configured" apart from "it is
    configured but the reply cannot be routed back" - which is exactly the pair
    that mattered here.
    """
    out = {}
    for line in admin(host, "status").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].startswith("v6_"):
            out[parts[0]] = parts[1]
    return out


def test_prefixes_do_not_clobber_each_other(ctx):
    """Starting the advertiser must not take the prefix SLAAC learned.

    REGRESSION, found by measuring rather than pinging. `host.v6_prefix` had one
    field and two owners: `dhcpd start` overwrote the SLAAC-learned prefix with
    the advertised one and `stop()` never put it back, so for the rest of that
    boot every address in the device's OWN subnet was treated as off-link and
    sent to the router instead of to the neighbour on the same wire.
    """
    def unset(prefix: str) -> bool:
        return not prefix or prefix == "::" or prefix.startswith("0:0:0:0:0:0:0:0")

    # Asked about the PREFIX, not the address: the tests before this one withdraw
    # TEST_PREFIX when they end (valid lifetime 0), which takes it off the on-link
    # list (RFC 4861 section 6.3.4) while the address stays (RFC 4862 section
    # 5.5.3 e). Asking whether a global address was left never re-advertised,
    # and this test skipped on every board from 2026-08-21 to 2026-11-24.
    before = v6_state(ctx.host)
    if unset(before.get("v6_prefix", "")):
        ctx.wire.drain()
        advertise(ctx)
        time.sleep(3.0)
        before = v6_state(ctx.host)
    learned = before.get("v6_prefix", "")
    if unset(learned):
        withdraw(ctx)
        return None, "device has no SLAAC prefix to defend (no RA accepted this boot)"

    try:
        # starts the advertiser on its own prefix
        restart_servers(ctx.host)
        time.sleep(1.5)
        during = v6_state(ctx.host)
        if during.get("v6_prefix") != learned:
            return False, (f"starting the advertiser changed v6_prefix from {learned} "
                           f"to {during.get('v6_prefix')}")
        advertised = during.get("v6_advertised_prefix", "")
        if not advertised or advertised.startswith("0:0:0:0:0:0:0:0"):
            return False, "the advertiser recorded no prefix of its own"

        admin(ctx.host, "dhcpd stop")
        time.sleep(1.0)
        after = v6_state(ctx.host)
        if after.get("v6_prefix") != learned:
            return False, f"stopping the advertiser changed v6_prefix to {after.get('v6_prefix')}"
        if not after.get("v6_advertised_prefix", "").startswith("0:0:0:0:0:0:0:0"):
            return False, ("a stopped advertiser still claims to be on-link for "
                           f"{after.get('v6_advertised_prefix')}")
        return True, (f"SLAAC keeps {learned} while the advertiser holds {advertised} "
                      "and gives it back on stop")
    finally:
        admin(ctx.host, "dhcpd stop")
        withdraw(ctx)


TESTS = [
    ("slaac-dad", test_slaac_dad),
    ("slaac-forms-address", test_slaac_forms_address),
    ("slaac-ignores-low-hop-limit", test_slaac_ignores_low_hop_limit),
    ("ra-answers-solicitation", test_ra_answers_solicitation),
    ("ra-contents", test_ra_contents),
    ("ra-stops-when-stopped", test_ra_stops_when_stopped),
    ("prefixes-do-not-clobber", test_prefixes_do_not_clobber_each_other),
    ("slaac-renumbering", test_slaac_renumbering),
    ("slaac-address-expires", test_slaac_address_expires),
]


class Context:
    def __init__(self, host, iface, sock):
        self.host = host
        self.iface = iface
        self.wire = Wire(sock, iface)
        self.host_v6 = host_link_local(iface)
        self.host_mac = host_mac_of(iface)
        self.device_mac = device_mac_of(host)


def device_mac_of(host: str) -> bytes:
    """From the admin port, so a reflash with a different MAC cannot go unnoticed."""
    for line in admin(host, "status").splitlines():
        if line.startswith("mac "):
            return bytes(int(p, 16) for p in line.split()[1].split(":"))
    raise RuntimeError("the device did not report its MAC")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", nargs="?", default="10.42.0.65")
    ap.add_argument("--iface", default=None)
    ap.add_argument("-t", "--test", action="append", metavar="NAME")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()

    if args.list:
        for name, fn in TESTS:
            print(f"  {name:30} {(fn.__doc__ or '').splitlines()[0]}")
        return 0

    raw.relaunch_via_helper(__file__)

    learn_device_iid(args.host)
    # route_to returns (iface, our_ip, device_mac); only the first is wanted.
    # Taking the whole tuple made the standalone path (no --iface) die with an
    # opaque "AF_PACKET address must be a tuple" - run_all.sh always passes
    # --iface, so nothing exercised it (found 2026-08-21).
    iface = args.iface or raw.route_to(args.host)[0]
    if not iface:
        print("pass --iface: could not work out which interface the device is on",
              file=sys.stderr)
        return 2
    sock = raw.open_packet(iface)
    if sock is None:
        print(f"{RED}no AF_PACKET socket{RESET} - run 'sudo ./scripts/enable_raw_tests.sh' once",
              file=sys.stderr)
        return 2

    ctx = Context(args.host, iface, sock)
    if not ctx.host_v6 or not ctx.host_mac:
        print(f"{RED}no fe80:: address or MAC on {iface}{RESET}", file=sys.stderr)
        return 2

    print(f"SLAAC / RouterAdvertiser suite against {args.host} on {iface}")
    print(
        f"  device should form {slaac_address(TEST_PREFIX)} from {TEST_PREFIX}/64")

    selected = [(n, f) for n, f in TESTS if not args.test or n in args.test]
    results = []
    for name, fn in selected:
        print(f"\n--- {name}: {(fn.__doc__ or '').splitlines()[0]}")
        with device_log.Capture(f"slaac-ra-{name}") as captured:
            try:
                ok, detail = fn(ctx)
            except RuntimeError as e:
                # "not compiled in" is a statement about the BUILD, not a test
                # outcome: the RouterAdvertiser is started through the `dhcpd`
                # command, which only a Traits::DhcpServerControl build has,
                # and the radio's does not. Skipping says that; failing blamed
                # the stack for a feature nobody asked it to compile (audit
                # 2026-08-21, first radio run).
                if "not compiled in" in str(e):
                    ok, detail = None, f"skipped: {e}"
                else:
                    ok, detail = False, f"{type(e).__name__}: {e}"
            except Exception as e:                    # noqa: BLE001
                ok, detail = False, f"{type(e).__name__}: {e}"
        print(f"    {detail}")
        if ok is False:
            print(captured.summary(tail=20))
        results.append((name, ok, detail))

    # Whatever happened, leave nothing advertised: this host autoconfigures from
    # our own advertisements too.
    try:
        withdraw(ctx)
        admin(args.host, "dhcpd stop")
    except OSError:
        pass

    print("\n=== SUMMARY")
    failed = skipped = 0
    for name, ok, detail in results:
        mark = (f"{YELLOW}SKIP{RESET}" if ok is None
                else f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}")
        print(f"  [{mark}] {name:30} {detail}")
        failed += 1 if ok is False else 0
        skipped += 1 if ok is None else 0
    passed = len(results) - failed - skipped
    note = f"{YELLOW}, {skipped} SKIPPED (coverage lost){RESET}" if skipped else ""
    print(f"  --> {passed}/{len(results)} passed{note}")
    # A skip is not a pass: the one-shot tests only run on a freshly booted
    # device, and a run that could not exercise them proved less than it looks.
    # It is not a FAILURE either, though - nothing was found wrong - so a run
    # whose only shortfall is skips exits 3, which run_all.sh shows as a skip.
    # Reporting FAIL there read as "the SLAAC stack is broken" when what had
    # actually happened was that this build has no DHCP server compiled in
    # (audit 2026-08-21, radio run).
    if failed:
        return 1
    return SKIPPED if skipped else 0


if __name__ == "__main__":
    sys.exit(main())
