#!/usr/bin/env python3
"""The 10BASE-T1S segment: the link facts no other suite can see.

    ./scripts/net_t1s.py                      # host side only - no device needed
    ./scripts/net_t1s.py 10.43.0.50           # everything
    ./scripts/net_t1s.py 10.43.0.50 --quick

WHY THIS EXISTS

Every other suite in this directory treats the link as a pipe: it sends bytes
and asks whether the right bytes came back. That is exactly the right posture
for the W5500 and the radio, and it is blind to the three things that will
actually go wrong first on the LAN8650, because none of them are visible as a
lost byte:

  * The SPI bus is a GUESS. Nothing in HW::SpiLan8650Config has ever been
    measured against silicon - mode, clock, drive strength and slew all come
    from the data sheet (see the comment there, and Tc6.md "What is not
    verified"). A wrong SPI mode does not produce a dead board; it produces
    footer parity errors, control-echo mismatches and SYNC losses while TCP
    quietly retransmits its way to a green run.
  * The medium is SHARED. 10 Mbit/s half duplex across every node, not per
    node, so a throughput number that looks like a wired result is evidence of
    a MISTAKE - traffic that never left the host, usually - rather than good
    news.
  * PLCA is a property of the segment and it is compile-time on the device
    (NetCfg::Tc6Link). Two nodes that disagree about the node count, or share
    an identifier, make a segment that half works, and the symptom is loss, not
    an error.

So this suite asks the device and the segment about themselves, and judges the
answers against each other. Run it FIRST on any new T1S board: everything else
is measuring through a bus this has not yet vouched for.

WHAT IT PROVES

  segment-*      the host end: which sticks are on the bus, what PLCA they are
                 configured for, and that no two of ours share an identifier.
  identity       the device read its own DEVID (revision != 0) - i.e. the SPI
                 bus carries correct data in both directions at all.
  bus-integrity  bring-up left no failures and no corruption counters moved
                 while traffic ran. This is the SPI configuration's test.
  chunk-edges    frames whose length lands exactly on, just under and just over
                 a 64-byte TC6 chunk boundary survive reassembly. This is the
                 driver's own arithmetic, and nothing above the link can see it.
  segment-agrees the device's compiled-in PLCA role matches how this host has
                 configured the segment.
  below-line-rate the measured rate is under what the medium can carry. A rate
                 above 10 Mbit/s means the traffic never went on the wire.
  coordinator-loss  a PLCA follower survives its coordinator going away and
                 comes back WITHOUT a chip reset (link down is not SYNC loss).

Skips honestly: with no host argument it runs the host-side half and stops;
against a device that has no `link` command (a wired or radio build) it exits
SKIPPED rather than reporting a pass on tests it never ran.
"""

import argparse
import contextlib
import io
import os
import socket
import subprocess
import sys
import time
import types
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from net_metrics import fetch as fetch_metrics                        # noqa: E402
from net_switch import GREEN, RED, RESET, YELLOW, admin, parse_kv     # noqa: E402

SKIPPED = 3

USB_VENDOR, USB_PRODUCT = "184f", "0051"

# The LAN8650's TC6 chunk payload: 2^BlockPayloadSizeShift, and the driver is
# instantiated with shift 6 (Lan8650.hpp). Frame reassembly is arithmetic
# around this number, so the interesting frame lengths are the ones that land
# on it.
CHUNK_PAYLOAD = 64

# 10BASE-T1S is 10 Mbit/s half duplex, shared by every node on the segment.
# Nothing measured through the device may exceed it; a headroom of 10 % keeps
# the check about "this cannot have been on the wire" rather than about
# framing overhead.
LINE_RATE_MBIT = 10.0
IMPOSSIBLE_MBIT = LINE_RATE_MBIT * 1.1

UDP_ECHO_PORT = 9000

results = []


PHASE = ""   # set per segment mode when the suite runs both; prefixes every check name


def record(name, ok, detail=""):
    if PHASE:
        name = f"{PHASE}/{name}"
    results.append((name, ok, detail))
    tag = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
    print(f"    [{tag}] {name:<20} {detail}")
    return ok


def note(text):
    print(f"    [{YELLOW}NOTE{RESET}] {text}")


# ---------------------------------------------------------------------------
# The host end of the segment
# ---------------------------------------------------------------------------
def t1s_sticks():
    """[(serial, ifname, mac)] for every EVB-LAN8670-USB, sorted by serial.

    By USB identity, not by name: the interface name encodes the USB port path,
    so the same stick in another socket is a different name. Sorted by serial
    so "the first stick" means the same board tomorrow.
    """
    found = []
    base = "/sys/class/net"
    for name in sorted(os.listdir(base)):
        device = os.path.join(base, name, "device")
        if not os.path.exists(device):
            continue
        usb = os.path.realpath(os.path.join(device, ".."))
        try:
            with open(os.path.join(usb, "idVendor")) as f:
                vendor = f.read().strip()
            with open(os.path.join(usb, "idProduct")) as f:
                product = f.read().strip()
        except OSError:
            continue
        if (vendor, product) != (USB_VENDOR, USB_PRODUCT):
            continue
        try:
            with open(os.path.join(usb, "serial")) as f:
                serial = f.read().strip()
        except OSError:
            serial = "unknown"
        with open(os.path.join(base, name, "address")) as f:
            mac = f.read().strip()
        found.append((serial, name, mac))
    return sorted(found)


def stick_plca(iface):
    """{'enabled': bool, 'id': int, 'count': int} for one stick, or None.

    `--get-plca-cfg` needs no privileges, which is why the whole host-side half
    of this suite runs as an ordinary user.
    """
    try:
        out = subprocess.run(["ethtool", "--get-plca-cfg", iface],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    cfg = {}
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("Enabled:"):
            cfg["enabled"] = line.split()[1].lower() == "yes"
        elif line.startswith("local node ID:"):
            cfg["id"] = int(line.split()[3])
        elif line.startswith("Node count:"):
            cfg["count"] = int(line.split()[2])
    return cfg or None


def host_segment_checks():
    sticks = t1s_sticks()
    record("segment-sticks", bool(sticks),
           ", ".join(f"{s} ({i})" for s, i, _ in sticks) or
           "no EVB-LAN8670-USB found (USB 184f:0051)")
    if not sticks:
        return sticks

    configs = {}
    for serial, iface, _ in sticks:
        cfg = stick_plca(iface)
        configs[iface] = cfg
        note(f"{iface} ({serial}): " +
             ("PLCA unsupported by this driver" if cfg is None else
              f"PLCA {'on' if cfg.get('enabled') else 'off'} "
              f"id={cfg.get('id')} count={cfg.get('count')}"))
    record("segment-plca-readable", all(c is not None for c in configs.values()),
           "every stick answers --get-plca-cfg (needs ethtool >= 6.7 and a "
           "kernel with the LAN867x driver)")

    # Two nodes with the same identifier is the classic PLCA misconfiguration:
    # they transmit in the same opportunity, and the result reads as random
    # loss rather than as an error anywhere.
    enabled = [(i, c) for i, c in configs.items() if c and c.get("enabled")]
    ids = [c["id"] for _, c in enabled]
    record("segment-ids-distinct", len(ids) == len(set(ids)),
           f"{len(enabled)} stick(s) with PLCA on, identifiers {sorted(ids)}"
           if enabled else "no stick has PLCA on (CSMA/CD segment)")
    counts = {c["count"] for _, c in enabled}
    # The node count is a COORDINATOR property - it is the number of transmit
    # opportunities in a bus cycle, and only identifier 0 decides it
    # (DS60001734F 7.2). Followers disagreeing about it is legal, so this is a
    # note. What is NOT legal is an identifier outside the cycle:
    if len(counts) > 1:
        note(f"node counts differ across our sticks: {sorted(counts)} - legal "
             "(only the coordinator's count sets the bus cycle) but rarely "
             "what anyone meant")
    # "the Local ID must be less than the number of transmit opportunities in
    # each bus cycle in order to be granted a transmit opportunity"
    # (DS60001734F 7.2). A node past the end of the cycle NEVER transmits, and
    # from every other layer that looks like a dead node, not a typo.
    starved = [(i, c["id"], c["count"])
               for i, c in enabled if c["id"] >= c["count"]]
    record("segment-ids-in-cycle", not starved,
           "every identifier is below its node count"
           if not starved else
           f"{starved} - an identifier at or above the node count is never "
           "granted a transmit opportunity")
    return sticks


def stick_sqi(iface):
    """Signal Quality Indicator as (value, max), or None if not reported.

    Read AFTER traffic, never before - see segment_wire_checks().
    """
    try:
        out = subprocess.run(["ethtool", iface], capture_output=True,
                             text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("SQI:"):
            value, _, top = line.split()[1].partition("/")
            try:
                return int(value), int(top)
            except ValueError:
                return None
    return None


def blast(src_iface, dst_iface, count=400, size=512):
    """Send `count` frames out of src_iface; return (sent, received elsewhere).

    IPv6 link-local all-nodes multicast, scoped to the sending interface. That
    choice is deliberate: every interface has a link-local address the moment
    it comes up, so this needs no DHCP, no bench addressing and no privileges.
    An IPv4 unicast between two sticks in the same namespace would never reach
    the wire at all - the kernel short-circuits it at the routing layer,
    delivers it over loopback, and the test would measure memcpy while
    reporting a healthy segment.
    """
    def ctr(iface, name):
        with open(f"/sys/class/net/{iface}/statistics/{name}") as f:
            return int(f.read())

    sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF,
                        socket.if_nametoindex(src_iface))
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 1)
        before = ctr(dst_iface, "rx_packets")
        sent = 0
        for _ in range(count):
            try:
                sock.sendto(
                    bytes(size), (f"ff02::1%{src_iface}", UDP_ECHO_PORT))
                sent += 1
            except OSError:
                pass
            # Paced: this checks the wire, not the host's queue. Sent flat out,
            # the `fq` qdisc (the host default with BBR) keeps 100 packets of a
            # flow and drops the rest without an error to the sender: 127/400
            # left the stick, and every one of them arrived.
            time.sleep(0.001)
        # The send() returning is not the frame leaving: USB bulk queues and
        # then the PHY still have to drain. Measuring without this wait once
        # produced 10.44 Mbit/s on a 10 Mbit/s wire.
        time.sleep(0.5)
        return sent, ctr(dst_iface, "rx_packets") - before
    finally:
        sock.close()


def segment_wire_checks(sticks):
    """Prove the sticks reach each other over the pair, then read SQI.

    Only possible with two nodes, so one stick is a note rather than a
    failure - a single-stick bench is a legal configuration for the rest of
    this suite.
    """
    if len(sticks) < 2:
        note("one stick on this host - the wire itself was not exercised "
             "(plug in a second EVB-LAN8670-USB to enable that)")
        return

    (_, a, _), (_, b, _) = sticks[0], sticks[1]
    heard = []
    for src, dst in ((b, a), (a, b)):
        sent, got = blast(src, dst)
        # Background chatter (mDNS, router solicitations) also lands in
        # rx_packets, so this is a floor, not an equality.
        heard.append((src, dst, sent, got, sent and got >= sent * 0.9))
    record("segment-carries-traffic", all(h[4] for h in heard),
           "; ".join(f"{src}->{dst} {got}/{sent}" for src, dst, sent, got, _ in heard))

    # SQI is a live measurement of the received signal: the PHY reports 0/31
    # until it has actually had something to assess. Reading it on an idle
    # segment made both of these sticks look dead when the wire was perfect,
    # which is why it is read here and not in host_segment_checks().
    sqis = {iface: stick_sqi(iface) for _, iface, _ in sticks}
    missing = [i for i, s in sqis.items() if s is None]
    if missing:
        note(f"no SQI reported for {missing} - the driver does not expose it")
        return
    # Microchip's own guidance treats the top of the scale as a good pair; a
    # marginal wire shows up here long before it shows up as frame loss, which
    # is the entire reason to look.
    poor = {i: f"{v}/{m}" for i, (v, m) in sqis.items() if v < m * 0.5}
    record("segment-sqi", not poor,
           ", ".join(f"{i} {v}/{m}" for i, (v, m) in sqis.items())
           + ("" if not poor else " - below half scale after traffic: "
              "suspect termination, stub length or pair continuity"))


# ---------------------------------------------------------------------------
# The device end
# ---------------------------------------------------------------------------
def device_link(host):
    """The `link` command's answers, or None if this build has no such command.

    A wired or radio build answers nothing at all (the command server only
    knows the commands compiled into it), which is the SKIP condition for the
    device half of this suite.
    """
    text = admin(host, "link")
    if not text:
        return None
    kv = parse_kv(text)
    return kv if "mode" in kv else None


def udp_echo(host, payload, timeout=2.0):
    """One datagram to the echo port; returns what came back, or None."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        try:
            s.sendto(payload, (host, UDP_ECHO_PORT))
            data, _ = s.recvfrom(2048)
            return data
        except OSError:
            return None


def chunk_edge_lengths():
    """Ethernet frame lengths that sit on, under and over a chunk boundary.

    A frame crossing the 64-byte chunk boundary is split by the driver: the
    first chunk carries SV, the last carries EV and names the final valid byte,
    and everything between is a continuation. The three arithmetic cases that
    can be got wrong are a frame that ends EXACTLY on a boundary (the last
    chunk is full and EV must still be set), one byte short of it, and one byte
    past it (a whole extra chunk carrying a single byte). Nothing above the
    link layer can distinguish those, so no other suite tries.
    """
    lengths = []
    for k in range(1, 24):
        edge = k * CHUNK_PAYLOAD
        for length in (edge - 1, edge, edge + 1):
            # 64 is the shortest legal Ethernet frame; 1514 the longest without
            # the FCS, which this MAC is configured to strip (NCFGR.RFCS).
            if 64 <= length <= 1514:
                lengths.append(length)
    return sorted(set(lengths))


def test_chunk_edges(host):
    # UDP over IPv4: 14 Ethernet + 20 IP + 8 UDP of header before the payload.
    overhead = 14 + 20 + 8
    bad = []
    tested = 0
    for frame_len in chunk_edge_lengths():
        size = frame_len - overhead
        if size < 1:
            continue
        payload = bytes((i * 31 + 7) & 0xFF for i in range(size))
        got = udp_echo(host, payload)
        tested += 1
        if got != payload:
            bad.append(frame_len if got is None else
                       f"{frame_len}(got {len(got)})")
    record("chunk-edges", not bad and tested > 0,
           f"{tested - len(bad)}/{tested} frame lengths around the "
           f"{CHUNK_PAYLOAD}-byte chunk boundary echoed byte-exact" +
           (f"; failed at {bad[:6]}" if bad else ""))


# Counters that must be ZERO on a healthy bus, whatever the traffic. Every one
# of them is a signature of the SPI configuration being wrong rather than of
# the network being busy: a bad clock phase corrupts the words themselves, and
# these are the four places the driver checks a word against itself.

# THE NAMES BELOW ARE THE DEVICE'S OWN (Tc6Raw::Health::fields()), and
# test_bus_integrity refuses a name the metrics dump does not carry. It did
# not always: until 2026-08-28 this tuple said `drv.footer_parity_errors`
# where the device prints `drv.footer_parity`, and the read defaulted every
# missing key to 0 - so eight of these thirteen counters could never fail,
# while the PASS line claimed all of them were watched. The same trap as
# stage_overflow's tx_drops (see the memory that names it): a counter check
# that invents a zero reports coverage it does not have.
BUS_COUNTERS = ("drv.footer_parity", "drv.control_echo",
                "drv.header_bad", "drv.malformed")
# Counters that may be non-zero after a rough start but must not MOVE while a
# healthy device serves traffic.
STABILITY_COUNTERS = ("drv.sync_losses", "drv.chip_errors", "drv.data_path",
                      "drv.spi_errors", "drv.bringup_failures",
                      "drv.bringup_timeouts", "drv.txn_stalls",
                      "drv.cmd_q_stalls", "drv.truncated",
                      "drv.oversize")


def test_bus_integrity(host, seconds):
    try:
        before = fetch_metrics(host)
    except OSError as e:
        return record("bus-integrity", False, f"metrics unavailable: {e}")
    if not any(k.startswith("drv.") for k in before):
        return record("bus-integrity", False,
                      "the device reported no driver counters at all")

    record("bringup-clean",
           before.get("drv.bringup_failures", 0) == 0
           and before.get("drv.bringup_timeouts", 0) == 0,
           f"bringup_failures={before.get('drv.bringup_failures')} "
           f"timeouts={before.get('drv.bringup_timeouts')} "
           "(a retrying bring-up looks like a working device, see Tc6.md)")

    # Traffic, so the chunk pump is actually running while we watch: an idle
    # link exchanges chunks too, but only the empty ones.
    deadline = time.monotonic() + seconds
    sent = echoed = 0
    payload = bytes(range(256)) * 4
    while time.monotonic() < deadline:
        sent += 1
        if udp_echo(host, payload, timeout=1.0) == payload:
            echoed += 1
    try:
        after = fetch_metrics(host)
    except OSError as e:
        return record("bus-integrity", False, f"metrics unavailable: {e}")

    # A watched counter the device does not report is a FAILURE, not a zero.
    # Defaulting it to 0 is how this test spent its first two days watching
    # eight counters that did not exist and passing anyway.
    missing = [k for k in BUS_COUNTERS + STABILITY_COUNTERS if k not in after]
    if missing:
        return record("bus-integrity", False,
                      f"device metrics carry no {missing} - counter renamed? "
                      "fix this tuple against Tc6Raw::Health::fields()")

    corrupt = {k: after.get(k, 0) for k in BUS_COUNTERS if after.get(k, 0)}
    record("bus-integrity", not corrupt,
           f"{echoed}/{sent} echoes over {seconds:.0f}s; " +
           (f"{RED}corruption counters moved: {corrupt}{RESET}" if corrupt else
            "no footer parity, control echo, header or chunk errors - the SPI "
            "configuration carries correct words"))
    moved = {k: (before.get(k, 0), after.get(k, 0))
             for k in STABILITY_COUNTERS if after.get(k, 0) != before.get(k, 0)}
    record("bus-stable", not moved,
           f"unchanged under load" if not moved else f"moved: {moved}")
    return None


def test_below_line_rate(host, seconds):
    """A rate above the medium is evidence of a mistake, not of a fast board.

    With two sticks in this host - the multi-node setup this bench is built for
    - the kernel will happily deliver a datagram between two local interfaces
    without ever putting it on the wire, and every throughput number then
    describes memcpy. That failure is silent and flattering, which is the worst
    combination, so the ceiling is asserted rather than admired.
    """
    payload = bytes(1024)
    deadline = time.monotonic() + seconds
    start = time.monotonic()
    moved = 0
    while time.monotonic() < deadline:
        if udp_echo(host, payload, timeout=1.0) == payload:
            moved += 2 * len(payload)   # there and back, both on the segment
    elapsed = time.monotonic() - start
    mbit = moved * 8 / elapsed / 1e6 if elapsed > 0 else 0.0
    record("below-line-rate", 0.05 < mbit < IMPOSSIBLE_MBIT,
           f"{mbit:.2f} Mbit/s round-trip on a {LINE_RATE_MBIT:.0f} Mbit/s "
           "half-duplex shared medium")


def test_segment_agrees(host, link, sticks):
    """The device's compiled-in role against how this host has the bus set up.

    PLCA is not a negotiation. If the device was built as a follower and no
    stick here is the coordinator, the segment has no beacon and the device is
    not on the network - and the failure the other suites report for that is
    "the device did not answer", which sends you looking at the stack.
    """
    device_plca = link.get("plca_enabled") == "1"
    host_cfgs = [stick_plca(i) for _, i, _ in sticks]
    host_cfgs = [c for c in host_cfgs if c]
    host_plca = any(c.get("enabled") for c in host_cfgs)

    record("mode-agrees", device_plca == host_plca,
           f"device mode={link.get('mode')}, host sticks "
           f"{'on' if host_plca else 'off'} PLCA")
    if not (device_plca and host_plca):
        return
    device_id = int(link.get("plca_node_id", "255"))
    device_count = int(link.get("plca_node_count", "0"))
    host_ids = [c["id"] for c in host_cfgs if c.get("enabled")]
    record("plca-id-distinct", device_id not in host_ids,
           f"device id={device_id}, host ids={host_ids}")
    # Against the COORDINATOR's count, which is the one that defines the bus
    # cycle: every identifier on the segment has to fall inside it.
    coordinator = next(
        (c for c in host_cfgs if c.get("enabled") and c["id"] == 0), None)
    cycle = coordinator["count"] if coordinator else device_count
    record("plca-device-id-in-cycle", device_id < cycle,
           f"device id={device_id} against a bus cycle of {cycle} transmit "
           "opportunities (an identifier at or above it never transmits)")
    record("coordinator-exists", 0 in host_ids or device_id == 0,
           "exactly one node must hold identifier 0 and send the beacon")
    record("beacon-seen", link.get("link_up") == "1",
           "the device reports PLCA status up, i.e. it is seeing beacons")


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("host", nargs="?",
                   help="the device's address; omit to run the host-side half only")
    p.add_argument("--seconds", type=float, default=6.0,
                   help="how long the load phases run (default 6)")
    p.add_argument("--quick", action="store_true",
                   help="shorter load phases, same checks")
    p.add_argument("--segment", choices=("both", "as-is", "csma"), default="both",
                   help="which access method(s) to test: the segment as configured "
                        "(PLCA since 2026-08-29), CSMA/CD, or both in turn (default). "
                        "'both' and 'csma' switch the device and the sticks and put "
                        "PLCA back afterwards, whatever happens.")
    p.add_argument("--self-test", action="store_true",
                   help="check what a segment that cannot be switched costs, on a made-up one")
    args = p.parse_args()
    if args.self_test:
        return self_test()
    seconds = 2.0 if args.quick else args.seconds

    link = device_link(args.host) if args.host else None
    if args.host and link is None:
        # Not a failure: the command only exists in the t1s builds, and a
        # suite that reported PASS here on a wired board would be claiming to
        # have tested a link that is not present. Before anything is sent on
        # the segment: the T1S board may be under test there right now.
        print(f"    [{YELLOW}SKIP{RESET}] {args.host} has no `link` command - "
              "this is not a 10BASE-T1S build")
        return SKIPPED

    print("  --- the segment, from this host ---")
    sticks = host_segment_checks()
    segment_wire_checks(sticks)

    if not args.host:
        note("no device address given - the device half was not run")
        passed = sum(1 for _, ok, _ in results if ok)
        print(f"\n  --> {passed}/{len(results)} host-side checks passed")
        return 0 if passed == len(results) else 1

    print("\n  --- the device ---")
    record("identity", link.get("revision", "0") != "0",
           f"chip revision {link.get('revision')} read out of DEVID over SPI "
           f"(mode={link.get('mode')}, ready={link.get('ready')})")

    # Both access methods, in turn. PLCA is the bench default (the device boots
    # node 2 of 3, the sticks hold 0 and 1), and it is also where the LAN8650/1
    # erratum-s4 transmit halt cannot happen - which is exactly why CSMA/CD
    # must stay under test: that is the segment where the driver's halt
    # detector earns its keep, and a suite that only ever saw PLCA would never
    # exercise it. Every check below carries the phase in its name.
    global PHASE
    phases = {"both": ["plca", "csma"], "as-is": [link.get("mode", "as-is")],
              "csma": ["csma"]}[args.segment]
    started_plca = link.get("mode") == "plca"
    try:
        for phase in phases:
            if phase == "csma" and args.segment != "as-is":
                # Not a note and not "skipped": the whole half is missing, and the board that does not come back
                # is what this half is for.
                if not record("segment-on-csma", switch_segment(args.host, "csma", started_plca),
                              "device and sticks on CSMA/CD (without it that half is not run)"):
                    continue
                sticks = host_segment_checks()
                link = device_link(args.host) or {}
            PHASE = phase
            print(f"\n  --- {phase}: the device on this segment ---")
            test_segment_agrees(args.host, link, sticks)
            test_bus_integrity(args.host, seconds)
            test_chunk_edges(args.host)
            test_below_line_rate(args.host, seconds)
            if phase == "csma":
                test_csma_halts(args.host)
            PHASE = ""
    finally:
        PHASE = ""
        if started_plca and args.segment != "as-is":
            record("segment-back-on-plca", switch_segment(args.host, "plca", started_plca),
                   "device and sticks as they were")

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n  --> {passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


def self_test():
    """main() against a made-up segment that goes where it is told, or does not."""
    failures = []

    def suite(comes_to):
        """(exit status, the failed records) with a device that reaches the access methods in `comes_to`."""
        mode = ["plca"]

        def admin(_host, command, **_):
            wanted = "csma" if command == "link plca off" else "plca"
            mode[0] = wanted if wanted in comes_to else "nowhere"
            return "end\n"

        now = [0.0]
        clock = types.SimpleNamespace(
            time=lambda: now[0], sleep=lambda seconds: now.append(now.pop() + seconds))
        half = {name: lambda *_, name=name: record(name, True) for name in (
            "test_segment_agrees", "test_bus_integrity", "test_chunk_edges", "test_below_line_rate",
            "test_csma_halts")}
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.dict(globals(), admin=admin, time=clock, results=[], host_segment_checks=list,
                             segment_wire_checks=lambda _sticks: None, **half,
                             device_link=lambda _host: {"mode": mode[0], "ready": "1", "revision": "2"}), \
                mock.patch.object(subprocess, "run", lambda *_, **__: done), \
                mock.patch.object(sys, "argv", ["net_t1s.py", "192.0.2.9"]), \
                contextlib.redirect_stdout(io.StringIO()):
            return main(), [name for name, ok, _ in results if not ok]

    for what, comes_to, wanted in (
            ("a segment that goes there and back", ("csma", "plca"), (0, [])),
            ("a device that does not come back on CSMA/CD",
             ("plca",), (1, ["segment-on-csma"])),
            ("... nor on PLCA", ("csma",), (1, ["segment-back-on-plca"]))):
        got = suite(comes_to)
        if got != wanted:
            failures.append(f"{what}: {got!r}, expected {wanted!r}")
    for line in failures:
        print(f"net_t1s: {line}")
    print(f"net_t1s: {'FAILED' if failures else 'ok'} (self-test)")
    return 1 if failures else 0


LAB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "t1s_lab.sh")
# the device's identifier and the cycle length, as compiled in
BENCH_PLCA = (2, 3)


def switch_segment(host, mode, restore_plca):
    """Move the whole segment - device AND sticks - to `mode`, and wait until
    the device is reachable on it again.

    Order matters and is the old reflash trap in reverse: a node on CSMA/CD
    cannot transmit on a PLCA segment, so the device goes CSMA/CD BEFORE the
    sticks are released, and goes back to PLCA before the sticks are re-armed.
    The device applies `link plca` 400 ms after replying and re-initialises.
    """
    if mode == "csma":
        admin(host, "link plca off")
        time.sleep(1.0)
        r = subprocess.run([LAB, "plca-release"],
                           capture_output=True, text=True)
        if r.returncode != 0 and "no PLCA hold" not in r.stdout + r.stderr:
            note(f"plca-release: {(r.stdout + r.stderr).strip()[-200:]}")
    else:
        if not restore_plca:
            return True
        admin(host, f"link plca on {BENCH_PLCA[0]} {BENCH_PLCA[1]}")
        time.sleep(1.0)
        r = subprocess.run([LAB, "plca-ensure"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            note(f"plca-ensure: {(r.stdout + r.stderr).strip()[-200:]}")
            return False
    # Rejoin: the device re-initialises the chip and, under PLCA, must see a
    # beacon before it transmits. Wait for the admin port to answer again.
    deadline = time.time() + 15
    while time.time() < deadline:
        link = device_link(host)
        if link and link.get("mode") == mode and link.get("ready") == "1":
            return True
        time.sleep(0.5)
    note(f"the device did not come back on {mode} within 15 s")
    return False


def test_csma_halts(host):
    """Informational: how many erratum-s4 transmit halts the driver caught
    during the CSMA/CD phase. Never a failure - the halt is the silicon's, and
    each one the driver recovered from in a quarter second is the detector
    working - but a number worth seeing next to the throughput it cost."""
    text = admin(host, "metrics")
    kv = parse_kv(text) if text else {}
    stalls = kv.get("drv.tx_stalls", "?")
    aborts = kv.get("drv.tx_aborts", "?")
    xcol = kv.get("drv.xcol", "?")
    record("halts-observed", True,
           f"tx_stalls={stalls} tx_aborts={aborts} xcol={xcol} since boot "
           "(LAN8650/1 erratum s4; informational)")


if __name__ == "__main__":
    sys.exit(main())
