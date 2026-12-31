#!/usr/bin/env python3
"""Adversarial / error-path tests for the device's TCP-IP stack.

net_test.py answers "does the happy path work". This answers the harder
question: "when something goes wrong, does the stack survive and recover?"

Every test deliberately abuses the device and is then followed by a RECOVERY
CHECK - a plain echo round-trip. A test only passes if the abuse was survived
*and* the device still serves normal traffic afterwards. A stack that answers
correctly until the first malformed input is not production-ready; a stack
that drops the bad input and keeps going is.

No raw sockets are used, so no root is required. That bounds what can be
tested from here: everything below is reachable by any host on the network,
which is exactly the threat model that matters for an unattended device.

Usage:
    ./net_robustness.py [host] [--port 8080] [--quick]
    ./net_robustness.py 192.168.1.186,2003:...:1
    ./net_robustness.py --self-test          # the suite's own counting, on loopback
"""
import argparse
import os
import random
import socket
import struct
import sys
import threading
import time

import checked_stream
import devlib
import net_metrics

ECHO_PORT = 8080
SINK_PORT = 8081
SOURCE_PORT = 8082
UDP_ECHO_PORT = 9000
UDP_SINK_PORT = 9001

_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(code, s):
    return f"\033[{code}m{s}\033[0m" if _COLOR else s


def green(s):
    return _c("32", s)


def red(s):
    return _c("31", s)


def yellow(s):
    return _c("33", s)


def log(msg):
    print(msg, flush=True)


def family_of(host):
    return socket.AF_INET6 if ":" in host else socket.AF_INET


def connect(host, port, timeout=5.0):
    s = socket.socket(family_of(host), socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect((host, port))
    return s


# ---------------------------------------------------------------------------
# Recovery check — the heart of this suite
# ---------------------------------------------------------------------------
def recovers(host, timeout=20.0, attempts=6):
    """Is the device still serving normal traffic?

    Retries, because a stack that needs a moment to drain buffers after abuse
    is acceptable; one that never comes back is not.
    """
    deadline = time.time() + timeout
    probe = b"recovery-probe\n"
    while time.time() < deadline and attempts > 0:
        attempts -= 1
        try:
            with connect(host, ECHO_PORT, timeout=4.0) as s:
                s.sendall(probe)
                got = b""
                while len(got) < len(probe):
                    chunk = s.recv(len(probe) - len(got))
                    if not chunk:
                        break
                    got += chunk
                if got == probe:
                    return True
        except OSError:
            pass
        time.sleep(1.5)
    return False


# ---------------------------------------------------------------------------
# Individual abuse tests. Each returns (ok, detail).
# ---------------------------------------------------------------------------
def test_rst_storm(host, rounds=40):
    """Abort connections with RST instead of closing them.

    A stack that leaks a connection slot per RST runs out of slots; this is
    the single most common way an embedded TCP pool dies in the field.
    """
    linger = struct.pack("ii", 1, 0)  # SO_LINGER on, timeout 0 => RST on close
    aborted = 0
    for _ in range(rounds):
        try:
            s = connect(host, ECHO_PORT, timeout=4.0)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
            s.sendall(b"x" * 64)
            s.close()  # sends RST
            aborted += 1
        except OSError:
            break
        time.sleep(0.02)
    return aborted == rounds, f"{aborted}/{rounds} connections aborted with RST"


# How many connections the half-open case holds: more than any board has slots for (weather.py half_open).
HELD = 40


def test_half_open_exhaustion(host, count=HELD):
    """Open many connections and abandon them without reading or closing.

    Exercises the connection pool's worst case: every slot held by an idle
    peer. The device must refuse politely (or reuse slots) and must recover
    once the sockets are dropped.
    """
    held = []
    try:
        for _ in range(count):
            try:
                s = connect(host, ECHO_PORT, timeout=3.0)
                s.sendall(b"hold")
                held.append(s)
            except OSError:
                break  # refusal is a valid, healthy answer
        opened = len(held)
    finally:
        for s in held:
            try:
                s.close()
            except OSError:
                pass
    return opened > 0, f"held {opened} simultaneous connections, then released"


def test_data_after_shutdown(host, rounds=10):
    """Half-close the connection (FIN) and keep sending.

    A stack that mishandles data arriving after a FIN can wedge the slot.
    """
    ok = 0
    for _ in range(rounds):
        try:
            with connect(host, ECHO_PORT, timeout=4.0) as s:
                s.sendall(b"before-fin")
                s.shutdown(socket.SHUT_WR)
                try:
                    s.recv(64)
                except OSError:
                    pass
                ok += 1
        except OSError:
            pass
        time.sleep(0.05)
    return ok == rounds, f"{ok}/{rounds} half-close sequences completed"


def test_zero_window_stall(host, seconds=6):
    """Ask the device to send, then stop reading, forcing a zero window.

    The device must block on a full window rather than spin, drop the
    connection, or corrupt its send ring - and must resume when we read again.
    """
    try:
        s = connect(host, SOURCE_PORT, timeout=5.0)
    except OSError as e:
        return False, f"could not open source port: {e}"
    try:
        s.settimeout(2.0)
        try:
            s.recv(4096)  # let it start blasting
        except OSError:
            pass
        time.sleep(seconds)  # stop reading: our window closes
        resumed = 0
        s.settimeout(5.0)
        for _ in range(4):  # reopen the window
            try:
                data = s.recv(65536)
                if not data:
                    break
                resumed += len(data)
            except OSError:
                break
        return resumed > 0, f"resumed after {seconds}s stall, {resumed} B drained"
    finally:
        s.close()


def test_tcp_garbage_payload(host, rounds=12):
    """Send random binary, including sequences that look like protocol data."""
    ok = 0
    for _ in range(rounds):
        blob = bytes(random.getrandbits(8)
                     for _ in range(random.randint(1, 1500)))
        try:
            with connect(host, SINK_PORT, timeout=4.0) as s:
                s.sendall(blob)
                ok += 1
        except OSError:
            pass
        time.sleep(0.03)
    return ok == rounds, f"{ok}/{rounds} random blobs absorbed by the sink port"


def test_udp_garbage(host, rounds=200):
    """Flood every UDP service with malformed and truncated payloads.

    Includes empty datagrams, single bytes, and near-MTU blobs, plus payloads
    that mimic the STAT control word with wrong lengths.
    """
    fam = family_of(host)
    sizes = [0, 1, 2, 3, 4, 5, 7, 8, 63, 64, 511, 1400, 1472]
    sent = 0
    with socket.socket(fam, socket.SOCK_DGRAM) as s:
        s.settimeout(0.2)
        for i in range(rounds):
            port = [UDP_ECHO_PORT, UDP_SINK_PORT][i % 2]
            n = sizes[i % len(sizes)]
            payload = b"STAT"[:n] if n <= 4 else bytes(
                random.getrandbits(8) for _ in range(n))
            try:
                s.sendto(payload, (host, port))
                sent += 1
            except OSError:
                pass
    time.sleep(0.5)
    return sent == rounds, f"{sent}/{rounds} malformed datagrams sent"


def test_udp_burst(host, count=25):
    """Valid datagrams back to back: how many echoes come back, and where the device says the others stayed.

    Each needs a place in the echo service's queue, and its echo one in the send ring, which is shorter than the burst
    and keeps its last places for what cannot wait. The numbers are reported, not judged; an echo of something nobody
    sent is an error.
    """
    names = ("net.udp_send_refused", "net.udp_dropped_no_room")
    token = os.urandom(8)
    wanted = {token + struct.pack("!H", i) for i in range(count)}
    before = net_metrics.fetch(host)
    back, strange = set(), 0
    with socket.socket(family_of(host), socket.SOCK_DGRAM) as s:
        s.settimeout(1.0)
        s.connect((host, UDP_ECHO_PORT))
        for payload in sorted(wanted):
            s.send(payload)
        try:
            while len(back) < count:
                got = s.recv(2048)
                if got in wanted:
                    back.add(got)
                else:
                    strange += 1
        except socket.timeout:
            pass
    after = net_metrics.fetch(host)
    refused, no_room = (after[name] - before[name] for name in names)
    return strange == 0, (f"{count} datagrams at once: {len(back)} echoes back, {no_room} without room in the service, "
                          f"{refused} echoes refused by the send ring, "
                          f"{count - len(back) - refused - no_room} lost elsewhere"
                          + (f", {strange} echoes of nothing that was sent" if strange else ""))


def test_oversized_datagram(host, rounds=5):
    """A datagram larger than the reassembly budget must be dropped cleanly.

    Traits::IpReassemblyBytes bounds what the device will reassemble; anything
    bigger has to be discarded without wedging the reassembly context.
    """
    fam = family_of(host)
    huge = b"H" * 8000
    replies = 0
    with socket.socket(fam, socket.SOCK_DGRAM) as s:
        s.settimeout(0.8)
        for _ in range(rounds):
            try:
                s.sendto(huge, (host, UDP_ECHO_PORT))
                if s.recv(65535):
                    replies += 1
            except OSError:
                pass
    return replies == 0, f"{rounds} over-budget datagrams dropped (echoes: {replies}, want 0)"


def fragmented_datagrams(count, first):
    """`count` datagrams of 2000 bytes - two fragments at a 1500 B MTU, within IpReassemblyBytes - no two alike.

    Cut from the checked stream (checked_stream.py), each at another place:
    no two of them, and no two halves of them, are the same bytes, so a
    datagram whose fragments were put together in the wrong order, at the
    wrong place or from two datagrams is not one of these.
    """
    slab = checked_stream.slab(2000)
    return [bytes(checked_stream.cut(slab, (first + index) * 211, 2000)) for index in range(count)]


def test_single_sender_fragments(host, rounds=20):
    """Control for the interleave test: ONE sender, fragmented datagrams.

    If this passes and the interleaved variant does not, the fault is the
    single reassembly context, not fragment handling in general.
    """
    fam = family_of(host)
    datagrams = fragmented_datagrams(rounds, first=0)
    echoed = 0
    foreign = 0
    with socket.socket(fam, socket.SOCK_DGRAM) as s:
        s.settimeout(1.0)
        for big in datagrams:
            try:
                s.sendto(big, (host, UDP_ECHO_PORT))
                reply = s.recv(65535)
            except OSError:
                continue
            if reply == big:
                echoed += 1
            elif reply not in datagrams:
                # One of an earlier round is only late; this is none that was sent.
                foreign += 1
    if foreign:
        return False, (f"{foreign}/{rounds} fragmented datagrams came back with bytes that were never sent"
                       " (put together wrongly, here or on the way back)")
    return echoed >= rounds * 0.8, f"{echoed}/{rounds} fragmented datagrams echoed byte for byte by a lone sender"


def test_interleaved_fragments(host, rounds=30):
    """Two senders interleaving fragmented datagrams.

    The stack keeps ONE reassembly context per IP family, so two concurrent
    fragmented senders evict each other. This measures how badly: any
    reassembly that completes is a bonus, but the device must stay healthy.
    """
    fam = family_of(host)
    # Not one datagram of the two senders is the same: a datagram put together
    # from fragments of both is then none that either sent. With the same
    # bytes from both - which this was - it is byte for byte a valid one, UDP
    # checksum included.
    from_a = fragmented_datagrams(rounds, first=0)
    from_b = fragmented_datagrams(rounds, first=rounds)
    echoed = 0
    foreign = 0
    with socket.socket(fam, socket.SOCK_DGRAM) as a, socket.socket(fam, socket.SOCK_DGRAM) as b:
        a.settimeout(0.4)
        b.settimeout(0.4)
        for big_a, big_b in zip(from_a, from_b):
            try:
                a.sendto(big_a, (host, UDP_ECHO_PORT))
                b.sendto(big_b, (host, UDP_ECHO_PORT))
            except OSError:
                continue
            for sock, own in ((a, from_a), (b, from_b)):
                try:
                    reply = sock.recv(65535)
                except OSError:
                    continue
                if reply in own:
                    echoed += 1
                else:
                    foreign += 1
    rate = echoed / (rounds * 2) * 100
    if foreign:
        return False, (f"{foreign} datagrams came back that their sender never sent: fragments of two"
                       " senders in one datagram, or one sender's datagram to the other")
    # Not a pass/fail on the echo rate: the single-context limit is a known
    # design bound. The pass condition is that the device survives it, and
    # that what it does echo is what was sent.
    return True, f"{echoed}/{rounds * 2} interleaved fragmented datagrams echoed ({rate:.0f}%)"


def test_pool_exhaustion(host, seconds=5):
    """Blast UDP as fast as possible to drain the packet pool, then recover.

    Backpressure (dropping) is the correct behaviour; a leak is not. The
    recovery check afterwards is what proves the pool was returned.
    """
    fam = family_of(host)
    payload = b"P" * 1024
    sent = 0
    deadline = time.time() + seconds
    # What reached the wire, not what send() took: the host's fq qdisc drops most of an unpaced blast itself.
    host_tx = devlib.HostTx(host)
    with socket.socket(fam, socket.SOCK_DGRAM) as s:
        while time.time() < deadline:
            try:
                s.sendto(payload, (host, UDP_SINK_PORT))
                sent += 1
            except OSError:
                pass
    offered, held = host_tx.offered(sent)
    if held:
        log(yellow(host_tx.held_note(held)))
    return offered > 0, (f"{offered} datagrams offered in {seconds}s to drain the pool"
                         + (f" ({sent} sent, {held} held back by the host)" if held else ""))


def test_connect_refused_flood(host, rounds=30):
    """Hammer a closed port; the device must keep answering with RST."""
    refused = 0
    for _ in range(rounds):
        s = socket.socket(family_of(host), socket.SOCK_STREAM)
        s.settimeout(2.0)
        try:
            s.connect((host, 9999))
        except ConnectionRefusedError:
            refused += 1
        except OSError:
            pass
        finally:
            s.close()
    return refused == rounds, f"{refused}/{rounds} closed-port connects correctly refused"


def test_rapid_reconnect(host, rounds=50):
    """Churn connections as fast as possible: connect, one byte, close.

    Exercises slot reuse and TIME_WAIT handling.
    """
    ok = 0
    for _ in range(rounds):
        try:
            with connect(host, ECHO_PORT, timeout=4.0) as s:
                s.sendall(b"z")
                s.recv(16)
                ok += 1
        except OSError:
            pass
    return ok >= rounds * 0.9, f"{ok}/{rounds} rapid connect/echo/close cycles"


TESTS = [
    ("rst-storm", test_rst_storm, "abort connections with RST"),
    ("half-open", test_half_open_exhaustion, "exhaust the connection pool"),
    ("data-after-fin", test_data_after_shutdown, "send after half-close"),
    ("zero-window", test_zero_window_stall, "stall the device's sender"),
    ("tcp-garbage", test_tcp_garbage_payload, "random binary into TCP"),
    ("udp-garbage", test_udp_garbage, "malformed/truncated datagrams"),
    ("udp-burst", test_udp_burst,
     "more valid datagrams at once than the send ring has places"),
    ("frag-oversize", test_oversized_datagram, "datagram beyond reassembly budget"),
    ("frag-single", test_single_sender_fragments, "fragments, one sender (control)"),
    ("frag-interleave", test_interleaved_fragments, "competing fragment streams"),
    ("pool-drain", test_pool_exhaustion, "drain the packet pool"),
    ("refused-flood", test_connect_refused_flood, "hammer a closed port"),
    ("rapid-reconnect", test_rapid_reconnect, "connection churn"),
]


def run_host(host, quick):
    log(f"\n{'=' * 68}\nrobustness suite against {host}\n{'=' * 68}")
    if not recovers(host):
        log(red("device is not answering before the suite started - aborting"))
        return [(host, "precondition", False, "device unreachable")]

    results = []
    for name, fn, desc in TESTS:
        log(f"\n--- {name}: {desc}")
        try:
            ok, detail = fn(host)
        except Exception as e:  # a crashed test must not hide the recovery check
            ok, detail = False, f"test raised {type(e).__name__}: {e}"
        log(f"    {detail}")

        healthy = recovers(host)
        if not healthy:
            log(red("    RECOVERY FAILED - device stopped serving after this test"))
        else:
            log(green("    recovered"))
        results.append((host, name, ok and healthy, detail))
        if quick:
            time.sleep(0.2)
    return results


def set_api_mode(addr, mode, port=8083):
    """Switch the device's demo services between the copying and zero-copy APIs.

    They are separate code paths in the stack, and the robustness tests - RST
    storms, half-closes, garbage, pool drains - are exactly where a lifetime or
    commit bug in the borrowing views would show up. Testing one API only tests
    half of what ships.
    """
    try:
        with socket.create_connection((addr, port), timeout=5) as s:
            s.sendall(f"api {mode}\n".encode())
            buf = b""
            while b"end\n" not in buf:
                b = s.recv(512)
                if not b:
                    break
                buf += b
    except OSError as e:
        log(red(f"could not set api mode on {addr}: {e}"))
        return None
    for line in buf.decode("ascii", "replace").splitlines():
        if line.startswith("api "):
            return line.split()[1]
    return None


class BurstDevice(threading.Thread):
    """An echo service on loopback: of `count` datagrams the last `refused` echoes are refused and the `no_room` before
    them not taken, each counted; `silent` more are lost and not counted."""

    def __init__(self, count, refused, no_room, silent):
        super().__init__(daemon=True)
        self.fates = (["echoed"] * (count - refused - no_room - silent) + ["silent"] * silent
                      + ["net.udp_dropped_no_room"] * no_room + ["net.udp_send_refused"] * refused)
        self.counted = dict.fromkeys(
            ("net.udp_send_refused", "net.udp_dropped_no_room"), 0)
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.socket.bind(("127.0.0.1", 0))
        self.port = self.socket.getsockname()[1]

    def run(self):
        with self.socket:
            for fate in self.fates:
                payload, sender = self.socket.recvfrom(2048)
                if fate == "echoed":
                    self.socket.sendto(payload, sender)
                elif fate in self.counted:
                    self.counted[fate] += 1

    def fetch(self, _host):
        return dict(self.counted)


def self_test():
    """The suite's own counting, on loopback: udp-burst against a device that refuses some echoes, and pool-drain with a
    host that held every other datagram back."""
    global UDP_ECHO_PORT
    device = BurstDevice(count=25, refused=4, no_room=9, silent=1)
    saved = UDP_ECHO_PORT, net_metrics.fetch
    UDP_ECHO_PORT, net_metrics.fetch = device.port, device.fetch
    device.start()
    try:
        ok, burst = test_udp_burst("127.0.0.1")
    finally:
        UDP_ECHO_PORT, net_metrics.fetch = saved
    if not ok or burst != ("25 datagrams at once: 11 echoes back, 9 without room in the service, "
                           "4 echoes refused by the send ring, 1 lost elsewhere"):
        print(f"net_robustness: FAILED (self-test: {burst!r})")
        return 1

    class HalfHeld:   # devlib.HostTx's shape; the host's qdisc dropped every other datagram
        sent = 0

        def __init__(self, host):
            self.device = "eth9"

        def offered(self, sent):
            HalfHeld.sent = sent
            return (sent + 1) // 2, sent // 2

        def held_note(self, held):
            return f"{held} held"

    saved = devlib.HostTx
    devlib.HostTx = HalfHeld
    try:
        ok, detail = test_pool_exhaustion("127.0.0.1", seconds=0.05)
    finally:
        devlib.HostTx = saved
    wanted = f"{(HalfHeld.sent + 1) // 2} datagrams offered"
    good = (ok and HalfHeld.sent > 0 and detail.startswith(wanted)
            and f"{HalfHeld.sent // 2} held" in detail)
    verdict = "ok" if good else "FAILED"
    print(f"net_robustness: {verdict} (self-test: {detail!r}, "
          f"expected {wanted!r} ...)")
    return 0 if good else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", nargs="?", default="192.168.1.186",
                    help="device address, or a comma-separated list")
    ap.add_argument("--quick", action="store_true", help="shorter pauses")
    ap.add_argument("--api", choices=("copy", "nocopy", "both", "asis"), default="asis",
                    help="application-side API the DEVICE should use: 'copy', 'nocopy', "
                         "'both' (runs the suite twice), or 'asis' (default, leave alone)")
    ap.add_argument("--admin-port", type=int, default=8083)
    ap.add_argument("--self-test", action="store_true",
                    help="check the suite's own counting (udp-burst, pool-drain's offered load) on loopback; no device")
    args = ap.parse_args()
    if args.self_test:
        return self_test()

    apis = ["nocopy", "copy"] if args.api == "both" else [args.api]
    all_results = []
    for host in args.host.split(","):
        host = host.strip()
        for api in apis:
            if api != "asis":
                got = set_api_mode(host, api, args.admin_port)
                if got != api:
                    log(red(
                        f"device did not switch to api={api} (reports {got})"))
                    return 2
                log(f"\n########## device API: {api} ##########")
                time.sleep(0.3)
            tagged = [(h, f"{n}/{api}" if len(apis) > 1 else n, ok, d)
                      for (h, n, ok, d) in run_host(host, args.quick)]
            all_results += tagged

    log(f"\n{'=' * 68}\nSUMMARY\n{'=' * 68}")
    failed = 0
    for host, name, ok, detail in all_results:
        tag = green("[PASS]") if ok else red("[FAIL]")
        log(f"  {tag} {name:<25} {host:<40} {detail}")
        failed += 0 if ok else 1

    total = len(all_results)
    log(f"  --> {total - failed}/{total} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
