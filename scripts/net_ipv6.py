#!/usr/bin/env python3
"""IPv6 test suite: the paths net_test.py only exercises over IPv4.

The stack is dual-stack throughout (one TCP engine, one UDP layer, L3
dispatch by address family), but until 2026-08-04 nothing TESTED the v6 side
of the transports - and the first probe session promptly produced two false
alarms (a "refused" TCP port that was simply not a service port, and a
"missing" ICMPv6 port-unreachable that Linux only delivers on a connect()ed
socket). This suite encodes what was actually verified, correctly.

The device is reached by its LINK-LOCAL address, derived EUI-64-style from
the MAC (no router advertisements on the bench LAN, so there is no global
address). The interface is taken from the route to the v4 address.

    ./scripts/net_ipv6.py 192.168.1.237
    ./scripts/net_ipv6.py 192.168.1.237 --mac de:ad:be:ef:00:01 -m tcp-echo
"""

import argparse
import random
import socket
import subprocess
import sys
import time
import checked_stream

TCP_ECHO = 8080
TCP_SINK = 8081
UDP_ECHO = 9000
CLOSED_TCP = 9    # nothing listens here
CLOSED_UDP = 9


def iface_for(v4host):
    out = subprocess.run(["ip", "route", "get", v4host],
                         capture_output=True, text=True).stdout
    for tok_prev, tok in zip(out.split(), out.split()[1:]):
        if tok_prev == "dev":
            return tok
    raise SystemExit(f"cannot determine interface for {v4host}")


def link_local(mac):
    b = [int(x, 16) for x in mac.split(":")]
    b[0] ^= 0x02   # universal/local bit flip, EUI-64
    groups = (b[0] << 8 | b[1], b[2] << 8 | 0xFF,
              0xFE << 8 | b[3], b[4] << 8 | b[5])
    return "fe80::" + ":".join(f"{g:x}" for g in groups)


def sockaddr(addr, port, iface):
    return (addr, port, 0, socket.if_nametoindex(iface))


# Set in main() from the device's own build string; a probe failure leaves it
# False, which is the STRICTER wired tier. Same convention as net_test.py.
LINK_WIFI = [False]


def t_ping(addr, iface, size):
    # Ten samples judged by a loss ceiling, not three judged by perfection.
    # The wire never loses, so its ceiling stays zero; the radio drops large
    # frames as ordinary weather (net_test.py's tiers say the same), and one
    # lost frame of three failed a whole otherwise-green run.
    count = 10
    r = subprocess.run(["ping", "-6", "-c", str(count), "-i", "0.2", "-W", "2",
                        "-s", str(size), f"{addr}%{iface}"],
                       capture_output=True, text=True)
    loss_line = next((ln for ln in r.stdout.splitlines()
                     if "packet loss" in ln), "")
    try:
        loss = float(loss_line.split("%")[0].split()[-1])
    except (ValueError, IndexError):
        loss = 100.0
    ceiling = 10.0 if LINK_WIFI[0] else 0.0
    return loss <= ceiling, f"{size}B: {loss:.0f}% loss of {count} (ceiling {ceiling:.0f}%)"


def t_tcp_echo(addr, iface, nbytes=65536):
    payload = random.randbytes(nbytes)
    s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    s.settimeout(8)
    s.connect(sockaddr(addr, TCP_ECHO, iface))
    got = bytearray()
    view = memoryview(payload)
    sent = 0
    while len(got) < nbytes:
        if sent < nbytes:
            n = s.send(view[sent:sent + 4096])
            sent += n
        got += s.recv(65536)
    s.close()
    ok = bytes(got) == payload
    return ok, f"{nbytes} B byte-exact" if ok else "payload mismatch"


def t_tcp_bulk(addr, iface, nbytes=1 << 20):
    s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    s.settimeout(10)
    s.connect(sockaddr(addr, TCP_SINK, iface))
    t0 = time.monotonic()
    chunk = bytes(8192)
    sent = 0
    while sent < nbytes:
        sent += s.send(chunk)
    s.close()
    dt = time.monotonic() - t0
    mbit = sent * 8 / dt / 1e6
    return mbit > 1.0, f"{sent} B in {dt:.2f}s ({mbit:.1f} Mbit/s)"


def t_tcp_refused(addr, iface):
    s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    s.settimeout(4)
    try:
        s.connect(sockaddr(addr, CLOSED_TCP, iface))
        return False, "connect unexpectedly succeeded"
    except ConnectionRefusedError:
        return True, "RST (refused)"
    except OSError as e:
        return False, f"wrong error: {e}"
    finally:
        s.close()


def echoed(u, msg, patience=2.0):
    """Whether `msg` comes back within `patience` seconds. A reply that is not it - a copy of an earlier one, which a
    wire that doubles frames delivers - is passed over, not taken for this datagram's answer: taken, every later
    datagram met the copy before its own echo and failed (14/20 across a wire doubling 5 %)."""
    deadline = time.monotonic() + patience
    while (left := deadline - time.monotonic()) > 0:
        u.settimeout(left)
        try:
            if u.recv(2048) == msg:
                return True
        except socket.timeout:
            return False
    return False


def t_udp_echo(addr, iface, count=20, size=512):
    # One retry per datagram: UDP may drop the odd packet (soak cycles run
    # this right after pool-drain floods), and echo is idempotent - a retry
    # still catches systematic loss without flaking on a single drop.
    # Observed: 19/20 in soak cycle 2 with everything else green.
    u = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    u.settimeout(2)
    ok = 0
    retried = 0
    slab = checked_stream.slab(size)
    for i in range(count):
        # Its number, then a cut of the checked stream that starts elsewhere for every datagram: one octet
        # repeated `size` times came back "equal" with its octets in any order.
        msg = bytes([i & 0xFF]) + checked_stream.cut(slab, i * 131, size - 1)
        for attempt in range(2):
            u.sendto(msg, sockaddr(addr, UDP_ECHO, iface))
            if echoed(u, msg):
                ok += 1
                break
            retried += attempt == 0
    u.close()
    note = f" ({retried} retried)" if retried else ""
    return ok == count, f"{ok}/{count} datagrams echoed{note}"


def t_udp_frag(addr, iface, size=1800, tries=5):
    # Larger than the MTU both ways: exercises RX reassembly (Ipv6.hpp
    # Fragment header path) AND TX fragmentation of the echo. Same one-retry
    # policy as t_udp_echo - losing ONE fragment loses the datagram, so this
    # is even more exposed to ambient UDP loss.
    u = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    u.settimeout(2)
    ok = 0
    for i in range(tries):
        msg = random.randbytes(size)
        for _attempt in range(2):
            u.sendto(msg, sockaddr(addr, UDP_ECHO, iface))
            try:
                if u.recv(4096) == msg:
                    ok += 1
                    break
            except socket.timeout:
                pass
    u.close()
    return ok == tries, f"{ok}/{tries} fragmented ({size} B) datagrams echoed"


def t_udp_refused(addr, iface):
    # The ICMPv6 Port Unreachable only reaches the application on a
    # CONNECTED socket - an unconnected sendto/recv pair times out instead
    # and looks like a missing feature (it is not; measured 2026-08-04, the
    # error arrives with a valid checksum).
    u = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
    u.settimeout(3)
    u.connect(sockaddr(addr, CLOSED_UDP, iface))
    u.send(b"anyone-there")
    try:
        u.recv(64)
        return False, "unexpected reply"
    except ConnectionRefusedError:
        return True, "ICMPv6 port-unreachable"
    except socket.timeout:
        return False, "no ICMPv6 error arrived"
    finally:
        u.close()


HOST_V4 = [None]   # the device's IPv4 address, filled in by main()


def t_mdns(hostname, host):
    """Ask on the link the DEVICE is on, not on whatever the default route is.

    mdns_query picks its interface from the route to the multicast group, which
    is the main LAN even when the device is on a test network - and a query sent
    out of the wrong interface looks exactly like a dead responder.
    """
    sys.path.insert(0, __file__.rsplit("/", 1)[0])
    import mdns_query
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect((host, 9))
        iface_ip = probe.getsockname()[0]
    finally:
        probe.close()
    name = hostname if hostname.endswith(".local") else hostname + ".local"
    res = mdns_query.query(name, unicast=True, iface_ip=iface_ip)
    if res:
        return True, f"A {res.get('addr')} (ttl {res.get('ttl')})"
    return False, "no answer"


TESTS = {
    "ping-small": lambda a, i, _h: t_ping(a, i, 56),
    "ping-large": lambda a, i, _h: t_ping(a, i, 1400),
    "tcp-echo": lambda a, i, _h: t_tcp_echo(a, i),
    "tcp-bulk": lambda a, i, _h: t_tcp_bulk(a, i),
    "tcp-refused": lambda a, i, _h: t_tcp_refused(a, i),
    "udp-echo": lambda a, i, _h: t_udp_echo(a, i),
    "udp-frag": lambda a, i, _h: t_udp_frag(a, i),
    "udp-refused": lambda a, i, _h: t_udp_refused(a, i),
    "mdns": lambda _a, _i, h: t_mdns(h, HOST_V4[0]),
}


def device_identity(host, timeout=5.0):
    """Ask the device who it is, over the admin port.

    The MAC and hostname differ per board and the radio's MAC comes from the
    chip's OTP, so it is not a constant the host could know. Guessing them was
    worth two false FAILs: an EUI-64 link-local derived from the wired board's
    MAC probes a device that is not there, and an mDNS query for the wrong
    name looks exactly like a dead responder. Falls back to the flag defaults
    when the admin port cannot be reached, so an offline device still reports
    the real failure rather than this one.
    """
    out = {}
    try:
        with socket.create_connection((host, 8083), timeout=timeout) as s:
            s.sendall(b"status\n")
            buf = b""
            while b"end\n" not in buf and len(buf) < 4096:
                chunk = s.recv(512)
                if not chunk:
                    break
                buf += chunk
        for line in buf.decode(errors="replace").splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2:
                out[parts[0]] = parts[1].strip()
    except OSError:
        pass
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", nargs="?", default="192.168.1.237",
                    help="device IPv4 address (route/interface discovery)")
    ap.add_argument("--mac", default=None,
                    help="device MAC, for the EUI-64 link-local "
                         "(default: read from the device's admin port)")
    ap.add_argument("--ll", default=None,
                    help="override the link-local address")
    ap.add_argument("--hostname", default=None,
                    help="mDNS hostname (default: read from the device's admin port)")
    ap.add_argument("-m", "--mode", default="all",
                    choices=["all", *TESTS.keys()])
    args = ap.parse_args()

    HOST_V4[0] = args.host
    iface = iface_for(args.host)
    ident = device_identity(args.host) if (
        args.mac is None or args.hostname is None) else {}

    def pick(flag, key, fallback):
        if flag is not None:
            return flag, "flag"
        if ident.get(key):
            return ident[key], "device"
        return fallback, "DEFAULT - may be the wrong board"

    mac, mac_src = pick(args.mac, "mac", "de:ad:be:ef:00:01")
    hostname, host_src = pick(args.hostname, "hostname", "rp2350-wiznet")
    LINK_WIFI[0] = "wifi_" in ident.get("build", "")
    addr = args.ll or link_local(mac)
    print(f"IPv6 suite against {addr}%{iface} ({args.host})")
    print(f"  mac {mac} ({mac_src}), hostname {hostname} ({host_src})\n")

    names = list(TESTS) if args.mode == "all" else [args.mode]
    results = []
    for name in names:
        try:
            ok, detail = TESTS[name](addr, iface, hostname)
        except Exception as e:  # noqa: BLE001 - a failing test must not stop the suite
            ok, detail = False, f"exception: {e}"
        results.append((name, ok, detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name:<14} {detail}")

    good = sum(1 for _n, ok, _d in results if ok)
    print(f"\n  --> {good}/{len(results)} passed")
    return 0 if good == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
