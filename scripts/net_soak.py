#!/usr/bin/env python3
"""Sustained mixed-load soak test with latency percentiles.

The other suites answer "does it work" and "does it survive abuse". This one
answers the questions that only show up over time and under simultaneous
load:

  * Does throughput hold steady, or decay as buffers leak?
  * What does the latency tail look like when TCP, UDP and ICMP compete?
    A mean is useless here - a stack that stalls on every lost segment has a
    fine mean and a terrible p99.
  * Does the device still behave after minutes of concurrent traffic?
  * Did each of the streams get through all the time? A sum and a median hide
    an upload that stood for ten seconds, and what UDP lost.

Degradation is measured by comparing the first third of the run against the
last third, so a slow leak shows up as a trend rather than a single bad
sample.

Usage:
    ./net_soak.py 192.168.1.186 --seconds 120
    ./net_soak.py 192.168.1.186 --seconds 600 --streams 4
    ./net_soak.py --self-test               # net_soak_self_test.py: a made-up board on a made-up clock
"""
import argparse
import fcntl
import os
import socket
import statistics
import struct
import sys
import termios
import threading
import time

import devlib
import weather

ECHO_PORT = 8080
SINK_PORT = 8081
UDP_SINK_PORT = 9001
# What the bulk streams must carry together: a third of the slowest healthy link (T1S, 3 Mbit/s and more in 113 runs).
# Two uploads whose window stayed closed carried 0.03, from the first second on: no collapse, and nothing else says it.
MIN_BULK_MBIT = 1.0
# An upload may stand (no octet of it newly acknowledged) for so long. What stands is one segment that is lost again
# and again: its timer runs 0.2 s and doubles, so 0.6 s are two losses in a row, 1.4 three, 3.0 four, 6.2 five.
# Recorded in this load of a T1S whose ring of two frames ran over: 1.24, 1.49, 1.70, 3.35, 6.44 to 6.70 s; of healthy
# boards (2026-12-23) T1S 0.22, W5500 0.25, CH390 0.36, radio 0.39.
STANDSTILL_SECONDS = 1.0
# ... but one that began with the load: a lost SYN's timer is 1 s (RFC 6298 2.1). T1S 1.26 s, W5500 1.64 (five uploads).
OPENING_SECONDS = 2.0
OPENING_STANDSTILL_SECONDS = 2.0
# What UDP may lose, in per cent, by link. The worst healthy run of the images that share the ring (tcp.linkRxBytes,
# 2026-12-15), of so many, and the best of a board whose receive ring ran over:
#   W5500  0     of 4 | 0.95      T1S    0.06 of 17 (its ring of two frames cured: 0.10 and 0.19 before) | 1.11
#   CH390  0.003 of 4 | 2.16      radio  0 of 2; no such ring, and the counts before 2026-12-23 could hide 0.37
# A soak has 25 runs and each has to pass. Where next to nothing was lost 0.1, 29 datagrams; the T1S keeps five times
# its worst, for a sanitize image lost 0, 6 and 17 datagrams in three runs; the radio what its old counts could hide.
UDP_LOST_PERCENT = {"wired": 0.1, "dual": 0.1,
                    "t1s": 0.3, "ch390": 0.1, "wifi": 0.5}

_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(code, s):
    return f"\033[{code}m{s}\033[0m" if _COLOR else s


def green(s):
    return _c("32", s)


def red(s):
    return _c("31", s)


def log(msg):
    print(msg, flush=True)


def family_of(host):
    return socket.AF_INET6 if ":" in host else socket.AF_INET


class Stop:
    """Cooperative stop flag shared by the load threads."""

    def __init__(self):
        self.flag = threading.Event()

    def set(self):
        self.flag.set()

    def running(self):
        return not self.flag.is_set()


def starved(octets, seconds):
    """What the bulk streams' traffic says against the board, as failures."""
    carried = octets * 8 / 1e6 / seconds
    return [f"the bulk TCP streams carried {carried:.2f} Mbit/s, less than {MIN_BULK_MBIT}"] \
        if carried < MIN_BULK_MBIT else []


# The next three: (name, passed, what was counted and its bound), a line of the output each (soak.py reads it).

def standstill(uploads):
    """The one that is worst against its bound: since the opening, or in it."""
    _, seconds, since, number = max((stood[0] / stand_bound(stood[1]), *stood, i)
                                    for i, upload in enumerate(uploads, 1) for stood in upload.longest.values())
    return ("standstill", seconds <= stand_bound(since),
            f"an upload stood for {seconds:.2f} s at most (upload {number} from t={since:.0f}s on), bound "
            f"{stand_bound(since):g} s")


def stand_bound(since):
    return OPENING_STANDSTILL_SECONDS if since < OPENING_SECONDS else STANDSTILL_SECONDS


def reconnects(broken):
    """`broken`: (when, which connection, why) of each that ended before it was asked to."""
    return ("reconnects", not broken, f"{len(broken)} connection(s) broke, bound 0"
            + "".join(f"; t={when:.0f}s {which}: {why}" for when, which, why in broken[:3]))


def udp_loss(link, sent, arrived):
    """`link`: weather.backend_of the board; None (it did not say) is held to the strictest. `arrived`: None when the
    sink did not say."""
    bound = UDP_LOST_PERCENT.get(link, min(UDP_LOST_PERCENT.values()))
    if arrived is None or not sent:
        return "udp-loss", False, f"{sent} datagrams sent, and the sink did not say how many arrived"
    lost = 100.0 * (sent - arrived) / sent
    return ("udp-loss", lost <= bound, f"loss {max(lost, 0.0):.2f} % ({sent - arrived} of {sent}), bound {bound:g} % "
            f"on {link or 'an unknown link'}")


def line(verdict):
    name, passed, detail = verdict
    return f"  [{'PASS' if passed else 'FAIL'}] {name}  {detail}"


class Upload:
    """One bulk stream, over all its connections: how long it stood at most, and from when on."""

    def __init__(self):
        self.connection = None
        # By its bound: (seconds, since when).
        self.longest = {OPENING_STANDSTILL_SECONDS: (
            0.0, 0.0), STANDSTILL_SECONDS: (0.0, OPENING_SECONDS)}
        self._acked = None
        self._since = 0.0

    def look(self, now):
        """Often, while the load runs; `now`: seconds since its start."""
        acked, queued = progress(self.connection)
        # Nothing queued: the PC has nothing on the way, whatever kept it.
        if queued == 0 or (acked is not None and acked != self._acked):
            self._acked, self._since = acked, now
        else:
            bound = stand_bound(self._since)
            self.longest[bound] = max(
                self.longest[bound], (now - self._since, self._since))


def progress(connection):
    """(octets the board has acknowledged, octets sent and not acknowledged) of a connection, from struct tcp_info's
    tcpi_bytes_acked (linux/tcp.h) and SIOCOUTQ; (None, None) without one."""
    try:
        (acked,) = struct.unpack_from(
            "Q", connection.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 232), 120)
        (queued,) = struct.unpack("i", fcntl.ioctl(
            connection, termios.TIOCOUTQ, bytes(4)))
        return acked, queued
    except (AttributeError, OSError, ValueError):       # none yet, or closed meanwhile
        return None, None


def watch(stop, uploads, began):
    while stop.running():
        for upload in uploads:
            upload.look(time.monotonic() - began)
        time.sleep(0.02)


def udp_sink_count(host, tries=10, timeout=1.0):
    """The datagrams the board's sink has counted so far (UdpSinkService.hpp: STAT); None: no answer."""
    with socket.socket(family_of(host), socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        for _ in range(tries):
            try:
                s.connect((host, UDP_SINK_PORT))
                s.send(b"STAT")
                _, datagrams = struct.unpack(">II", s.recv(64)[:8])
                return datagrams
            except (OSError, struct.error):
                continue
    return None


def arrived_since(host, before, pause=0.2):
    """What the sink counted since `before`, as soon as two answers agree; None: it does not say. After a restart it
    counts from zero, and what came before that is lost."""
    last, now = None, udp_sink_count(host)
    while None not in (before, now) and now != last:
        time.sleep(pause)
        last, now = now, udp_sink_count(host)
    if None in (before, now):
        return None
    return now - before if now >= before else now


def tcp_latency_probe(host, stop, samples, errors):
    """Round-trip a small message repeatedly, recording each latency."""
    while stop.running():
        try:
            s = socket.socket(family_of(host), socket.SOCK_STREAM)
            s.settimeout(5.0)
            s.connect((host, ECHO_PORT))
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            payload = b"latency-probe\n"
            while stop.running():
                start = time.perf_counter()
                s.sendall(payload)
                got = b""
                while len(got) < len(payload):
                    chunk = s.recv(len(payload) - len(got))
                    if not chunk:
                        raise ConnectionError("closed")
                    got += chunk
                samples.append(
                    (time.time(), (time.perf_counter() - start) * 1000.0))
                time.sleep(0.01)
            s.close()
        except OSError as e:
            errors.append((time.monotonic(), f"{type(e).__name__}: {e}"))
            time.sleep(0.5)


def tcp_bulk_load(host, stop, counters, faults, upload):
    """Push bulk data into the sink port, recording bytes over time.

    Failures are counted rather than swallowed: a bulk thread that cannot
    connect produces no traffic, and a soak test that silently applies no load
    is worse than no test at all.
    """
    block = b"S" * 4096
    while stop.running():
        try:
            s = socket.socket(family_of(host), socket.SOCK_STREAM)
            s.settimeout(10.0)
            s.connect((host, SINK_PORT))
            upload.connection = s
            with s:
                while stop.running():
                    # short writes are fine, count what went
                    sent = s.send(block)
                    counters.append((time.time(), sent))
        except OSError as e:
            faults.append((time.monotonic(), f"{type(e).__name__}: {e}"))
            time.sleep(0.5)


def udp_load(host, stop, counters, mbit):
    """Steady UDP into the sink port alongside the TCP traffic.

    Paced, not a flood. An unpaced blast saturates the radio link and starves
    TCP completely - which says nothing about mixed-traffic behaviour and is
    already covered by net_robustness.py's pool-drain test. The point here is
    for UDP and TCP to compete realistically over a long period.
    """
    payload = b"U" * 1024
    interval = (len(payload) * 8) / (mbit * 1e6)   # seconds per datagram
    with socket.socket(family_of(host), socket.SOCK_DGRAM) as s:
        next_send = time.perf_counter()
        while stop.running():
            try:
                s.sendto(payload, (host, UDP_SINK_PORT))
                counters.append((time.time(), len(payload)))
            except OSError:
                time.sleep(0.1)
            next_send += interval
            delay = next_send - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            else:
                next_send = time.perf_counter()   # fell behind; do not spiral


def accept_probe(host, stop, results):
    """Periodically try to establish a NEW connection while load is running.

    Existing connections surviving load is one property; being able to open a
    fresh one (a management session, say) is a different and often more
    important one. Recorded as a success rate rather than a pass/fail, because
    dropping a SYN under pool pressure is legitimate backpressure - the
    question is how often.
    """
    while stop.running():
        ok = False
        try:
            s = socket.socket(family_of(host), socket.SOCK_STREAM)
            s.settimeout(4.0)
            s.connect((host, ECHO_PORT))
            s.sendall(b"accept-probe\n")
            ok = bool(s.recv(32))
            s.close()
        except OSError:
            ok = False
        results.append((time.time(), ok))
        time.sleep(2.0)


def window(samples, start, end, value_index=1):
    return [s[value_index] for s in samples if start <= s[0] < end]


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", nargs="?", default="192.168.1.186")
    ap.add_argument("--self-test", action="store_true",
                    help="what it counts and says, against made-up boards; needs no device")
    ap.add_argument("--seconds", type=int, default=120)
    ap.add_argument("--streams", type=int, default=2,
                    help="parallel bulk TCP streams")
    ap.add_argument("--udp-mbit", type=float, default=2.0, dest="udp_mbit",
                    help="paced UDP load in Mbit/s (a flood starves TCP; see net_robustness.py)")
    args = ap.parse_args()
    if args.self_test:
        import net_soak_self_test
        return net_soak_self_test.run()

    host = args.host
    link = weather.backend_of(devlib.admin(host, "status"))
    counted = udp_sink_count(host)
    log(f"soak: {host} for {args.seconds}s, {args.streams} bulk TCP stream(s) "
        f"+ {args.udp_mbit} Mbit/s UDP + latency and accept probes, link {link or 'unknown'}")

    stop = Stop()
    latencies, errors, tcp_bytes, udp_bytes, bulk_faults, accepts = [], [], [], [], [], []

    udp_thread = threading.Thread(target=udp_load,
                                  args=(host, stop, udp_bytes, args.udp_mbit), daemon=True)
    threads = [threading.Thread(target=tcp_latency_probe,
                                args=(host, stop, latencies, errors), daemon=True),
               threading.Thread(target=accept_probe,
                                args=(host, stop, accepts), daemon=True),
               udp_thread]
    began_steady = time.monotonic()
    uploads = [Upload() for _ in range(args.streams)]
    for upload in uploads:
        threads.append(threading.Thread(target=tcp_bulk_load,
                                        args=(host, stop, tcp_bytes,
                                              bulk_faults, upload),
                                        daemon=True))
    threads.append(threading.Thread(target=watch, args=(
        stop, uploads, began_steady), daemon=True))

    # Establish the TCP legs BEFORE the UDP flood starts. Under a sustained
    # flood the device drops the SYNs it has no pool packet to answer, so a
    # bulk thread started at the same time never gets a connection and the run
    # silently measures nothing. Connection establishment under load is worth
    # measuring - but as its own metric (see accept_probe), not as a
    # precondition for applying load.
    began = time.time()
    for t in threads:
        if t is not udp_thread:
            t.start()
    time.sleep(2.0)
    udp_thread.start()
    # the whole load, from here to `ended`: what the thirds are taken of
    mixed = time.time()

    try:
        while time.time() - began < args.seconds:
            time.sleep(5)
            elapsed = time.time() - began
            recent = [v for ts, v in latencies if ts > time.time() - 5]
            if recent:
                log(f"  t={elapsed:5.0f}s  probes={len(latencies):6d}  "
                    f"p50={statistics.median(recent):6.1f}ms  "
                    f"max={max(recent):7.1f}ms  errors={len(errors)}")
    finally:
        ended = time.time()
        stop.set()
        time.sleep(1.0)

    arrived = arrived_since(host, counted)
    if not latencies:
        log(red("no latency samples collected - device unreachable?"))
        return 1

    values = [v for _, v in latencies]
    values.sort()

    def pct(p):
        return values[min(len(values) - 1, int(len(values) * p / 100))]

    third = (ended - mixed) / 3
    early = window(latencies, mixed, mixed + third)
    late = window(latencies, ended - third, ended)
    early_tcp = sum(window(tcp_bytes, mixed, mixed + third))
    late_tcp = sum(window(tcp_bytes, ended - third, ended))

    log("")
    log("=" * 64)
    log(f"  duration            {ended - began:.0f}s")
    log(f"  latency probes      {len(values)}")
    log(f"  latency p50/p95/p99 {pct(50):.1f} / {pct(95):.1f} / {pct(99):.1f} ms")
    log(f"  latency max         {values[-1]:.1f} ms")
    log(f"  connection errors   {len(errors)}")
    log(f"  TCP bulk            {sum(v for _, v in tcp_bytes) / 1e6:.1f} MB")
    log(f"  UDP offered         {sum(v for _, v in udp_bytes) / 1e6:.1f} MB")
    log(f"  bulk stream faults  {len(bulk_faults)}")
    if accepts:
        good = sum(1 for _, ok in accepts if ok)
        log(f"  new connections     {good}/{len(accepts)} established while under load")
    if bulk_faults:
        log(f"    last: {bulk_faults[-1][1]}")

    failures = []

    # The bulk legs must actually have loaded the device, or the whole run
    # only measured an idle stack.
    failures += starved(sum(v for _, v in tcp_bytes), ended - began)

    # Still alive at the end - the most basic requirement.
    if not late:
        failures.append(
            "no latency samples in the final third (device stopped responding)")

    # Latency must not trend upward: a growing tail is what a leaking pool or
    # a stuck retransmission looks like from outside.
    if early and late:
        early_p50, late_p50 = statistics.median(early), statistics.median(late)
        log(f"  latency p50 drift   {early_p50:.1f} -> {late_p50:.1f} ms")
        if late_p50 > max(early_p50 * 3, early_p50 + 50):
            failures.append(
                f"latency degraded over the run ({early_p50:.1f} -> {late_p50:.1f} ms)")

    # Throughput must not collapse.
    if early_tcp and late_tcp:
        log(f"  TCP throughput drift {early_tcp / 1e6:.1f} -> {late_tcp / 1e6:.1f} MB per third")
        if late_tcp < early_tcp * 0.4:
            failures.append("TCP throughput collapsed over the run")

    # Recorded: none in any run, the radio's among them, but where an upload stood until this client gave up or the
    # board was reset.
    broken = sorted((when - began_steady, which, why) for which, those in (
        ("an upload", bulk_faults), ("the latency probe", errors)) for when, why in those)
    verdicts = [standstill(uploads), reconnects(
        broken), udp_loss(link, len(udp_bytes), arrived)]
    for verdict in verdicts:
        log((green if verdict[1] else red)(line(verdict)))
    failures += [f"{name}: {detail}" for name,
                 passed, detail in verdicts if not passed]

    log("=" * 64)
    for f in failures:
        log(red(f"  FAIL: {f}"))
    if not failures:
        log(green("  PASS: stable throughput and latency, device healthy throughout"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
