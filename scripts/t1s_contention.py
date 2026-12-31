#!/usr/bin/env python3
"""What the 10BASE-T1S segment does with one talker, and with two at once.

    ./scripts/t1s_contention.py                              # whatever mode is set
    ./scripts/t1s_lab.sh with-plca ./scripts/t1s_contention.py   # the same, under PLCA

Two nodes sharing 10 Mbit/s half duplex is the one thing a point-to-point link
never has to answer for, and it is the measurement that decides whether the
firmware should default to PLCA. Run it both ways and compare: the interesting
column is loss, not rate.

THREE METHODOLOGY DECISIONS, EACH OF WHICH WAS WRONG FIRST

Traffic is IPv6 link-local multicast. Two sticks in one host are two interfaces
in one network namespace, and a datagram addressed to a local address never
reaches the wire at all - the kernel delivers it over loopback and the result
describes `memcpy`. `ff02::1` scoped to an interface is not routed, so it has to
cross the pair. It also needs no DHCP, no bench addressing and no privileges,
because every interface has a link-local address as soon as it is up.

Every window runs until the RECEIVING counters stop moving. `send()` returning
is not the frame leaving: the USB bulk queues and then the PHY still have to
drain. Timing from the sender once reported 10.44 Mbit/s on a 10 Mbit/s wire.

Rates are quoted with the 24 bytes per frame that are on the wire but not in
`rx_bytes` - preamble 7, SFD 1, FCS 4, interframe gap 12 - because the question
being asked is what fraction of the medium is in use, and without them a
saturated segment reads as 90 %.
"""
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from net_switch import GREEN, RESET, YELLOW                          # noqa: E402

PORT = 19999
PAYLOAD = 1400
WIRE_OVERHEAD = 24
LINE_RATE_MBIT = 10.0
DRAIN_QUIET = 0.5


def counter(iface, name):
    with open(f"/sys/class/net/{iface}/statistics/{name}") as f:
        return int(f.read())


def sticks():
    out = subprocess.run([os.path.join(HERE, "t1s_lab.sh"), "list"],
                         capture_output=True, text=True, check=True).stdout
    return [line.split()[1] for line in out.splitlines() if line.strip()]


def plca_mode(iface):
    out = subprocess.run(["ethtool", "--get-plca-cfg", iface],
                         capture_output=True, text=True).stdout
    for line in out.splitlines():
        if line.strip().startswith("Enabled:"):
            return "PLCA" if line.split()[1].lower() == "yes" else "CSMA/CD"
    return "unknown"


def send_for(iface, seconds):
    sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF,
                    socket.if_nametoindex(iface))
    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 1)
    buf, dst = bytes(PAYLOAD), (f"ff02::1%{iface}", PORT)
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            sock.sendto(buf, dst)
        except OSError:
            time.sleep(0.0005)


def measure(talkers, listeners, seconds):
    watched = sorted(set(talkers) | set(listeners))
    rx0 = {i: (counter(i, "rx_packets"), counter(i, "rx_bytes"))
           for i in listeners}
    tx0 = {i: counter(i, "tx_packets") for i in talkers}
    bad = ("rx_errors", "tx_errors", "rx_dropped", "tx_dropped", "collisions")
    bad0 = {i: sum(counter(i, n) for n in bad) for i in watched}

    start = time.monotonic()
    children = []
    for iface in talkers:
        pid = os.fork()
        if pid == 0:
            send_for(iface, seconds)
            os._exit(0)
        children.append(pid)
    for pid in children:
        os.waitpid(pid, 0)

    quiet_since = time.monotonic()
    seen = {i: counter(i, "rx_bytes") for i in listeners}
    while time.monotonic() - quiet_since < DRAIN_QUIET:
        time.sleep(0.02)
        for i in listeners:
            now = counter(i, "rx_bytes")
            if now != seen[i]:
                seen[i], quiet_since = now, time.monotonic()
    window = quiet_since - start

    rx_pkts = sum(counter(i, "rx_packets") - rx0[i][0] for i in listeners)
    rx_bytes = sum(counter(i, "rx_bytes") - rx0[i][1] for i in listeners)
    tx_pkts = sum(counter(i, "tx_packets") - tx0[i] for i in talkers)
    errors = sum(sum(counter(i, n) for n in bad) - bad0[i] for i in watched)

    return {
        "mbit": (rx_bytes + rx_pkts * WIRE_OVERHEAD) * 8 / window / 1e6,
        "loss": 100.0 * (1 - rx_pkts / tx_pkts) if tx_pkts else 0.0,
        "tx": tx_pkts, "rx": rx_pkts, "errors": errors, "window": window,
    }


def main():
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 5.0
    found = sticks()
    if len(found) < 2:
        print(f"    [{YELLOW}SKIP{RESET}] contention needs two EVB-LAN8670-USB sticks, "
              f"found {len(found)}")
        return 3

    a, b = found[0], found[1]
    print(f"  --- {plca_mode(a)}, {a} + {b} ---")

    for label, talkers in (("one talker ", [b]), ("two talkers", [a, b])):
        # With both talking each stick hears the other, so the delivered total
        # is the sum of both receivers; with one talking, only the silent one
        # is a receiver.
        listeners = [i for i in (a, b) if i not in talkers] or [a, b]
        r = measure(talkers, listeners, seconds)
        used = 100.0 * r["mbit"] / LINE_RATE_MBIT
        colour = GREEN if r["loss"] < 0.5 else YELLOW
        print(f"    {label}  {r['mbit']:6.2f} Mbit/s ({used:5.1f} % of line rate)  "
              f"tx {r['tx']:5d} rx {r['rx']:5d}  "
              f"loss {colour}{r['loss']:6.2f} %{RESET}  errors {r['errors']}")
        time.sleep(1.0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
