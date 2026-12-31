#!/usr/bin/env python3
"""Scenario tests: the situations a deployed device actually meets.

The other suites answer "does it work" (net_test), "does it survive abuse"
(net_robustness) and "does it survive packets the kernel would not build"
(net_rawtest). This one covers the shapes of real traffic that none of those
produce: connections that sit idle for minutes, peers that read slowly, a
device opening a connection of its own, every slot busy at once, and a link
that loses and reorders packets.

Several of these exist specifically to exercise code that unit tests cover but
hardware never had: keepalive, congestion control, and out-of-order receive.

    ./scripts/net_scenarios.py 192.168.1.186
    ./scripts/net_scenarios.py 192.168.1.186 -t idle-resume -t full-duplex
    ./scripts/net_scenarios.py --list
    ./scripts/net_scenarios.py --self-test     # no device: the checks against a wrong echo, a sink that stops
"""

import argparse
import os
import pathlib
import select
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

import checked_stream
import devlib

ECHO_PORT = 8080

# Installed once by `sudo ./scripts/enable_netem_tests.sh`. Holds CAP_NET_ADMIN
# so this script never needs it; see tools/netem_helper.c for the lease-shaped
# lifetime that guarantees the qdisc is removed, and for what keeps it to the
# device's address.
NETEM_HELPER = "/usr/local/libexec/kvasir-netem"
SINK_PORT = 8081
SOURCE_PORT = 8082
ADMIN_PORT = 8083
CONTROL_PORT = 9003

GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
RESET = "\033[0m"


def is_v6(host):
    return ":" in host


def tcp_socket(host):
    """A TCP socket of the right family for `host`.

    The scenarios are written once and run over both families: the stack is
    dual-stack, and bugs love to hide in the family that nobody exercises.
    """
    return socket.socket(socket.AF_INET6 if is_v6(host) else socket.AF_INET,
                         socket.SOCK_STREAM)


def udp_socket(host):
    return socket.socket(socket.AF_INET6 if is_v6(host) else socket.AF_INET,
                         socket.SOCK_DGRAM)


def log(msg):
    print(msg, flush=True)


def green(s):
    return f"{GREEN}{s}{RESET}"


def red(s):
    return f"{RED}{s}{RESET}"


def yellow(s):
    return f"{YELLOW}{s}{RESET}"


def echo_roundtrip(host, payload=b"scenario-probe", timeout=6.0):
    """One ordinary echo exchange - the recovery check after every scenario."""
    s = tcp_socket(host)
    s.settimeout(timeout)
    try:
        s.connect((host, ECHO_PORT))
        s.sendall(payload)
        got = b""
        while len(got) < len(payload):
            chunk = s.recv(len(payload) - len(got))
            if not chunk:
                return False
            got += chunk
        return got == payload
    except OSError:
        return False
    finally:
        s.close()


def first_difference(got, sent):
    """The offset of the first byte in which `got` is not `sent` (the shorter one's length when it is the start of
    the other)."""
    for index, (one, other) in enumerate(zip(got, sent)):
        if one != other:
            return index
    return min(len(got), len(sent))


class StreamCheck:
    """What comes back of the checked stream (checked_stream.py), judged by its position in the stream.

    The echo scenarios send the stream cut where the last write ended and hand every read to `take`. A payload of
    one block sent over and over - 4096, 8192 or 65536 random bytes, what these scenarios sent before - reads the
    same after a run of that length, or any multiple of it, came back from the wrong place; a 16-bit offset is
    65536, a multiple of all three. The checked stream repeats every 2039 bytes, a prime no block, queue or
    segment is a multiple of.
    """

    def __init__(self):
        self.received = 0
        self.wrong_at = None   # the stream offset of the first wrong byte

    def take(self, data):
        """One read of the echo; False once a byte was wrong. What comes after it is counted, not checked."""
        if self.wrong_at is None:
            wrong = checked_stream.first_wrong(data, self.received)
            if wrong >= 0:
                self.wrong_at = self.received + wrong
        self.received += len(data)
        return self.wrong_at is None


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------
def test_idle_resume(host, args):
    """A connection that sits idle far longer than the keepalive idle time.

    This is the shape of almost every real device protocol - MQTT, Modbus over
    TCP, a control channel - and it is the one the keepalive work could most
    easily have broken. A live-but-quiet peer must NOT be reaped; the probes
    exist to detect peers that vanished, not peers with nothing to say.
    """
    idle = args.idle_seconds
    s = tcp_socket(host)
    s.settimeout(10.0)
    try:
        s.connect((host, ECHO_PORT))
        s.sendall(b"before-idle")
        if s.recv(64) != b"before-idle":
            return False, "the connection did not echo before going idle"

        log(
            f"    holding the connection idle for {idle}s (keepalive idle time is 30s)")
        time.sleep(idle)

        s.sendall(b"after-idle")
        got = s.recv(64)
        if got != b"after-idle":
            return False, f"the connection stopped working after {idle}s idle (got {got!r})"
        return True, f"a connection idle for {idle}s still works"
    except OSError as e:
        return False, f"idle connection broke: {type(e).__name__}"
    finally:
        s.close()


def test_full_duplex(host, args):
    """Send and receive at full rate on one connection at the same time.

    Half-duplex testing hides a whole class of bug: a stack that stalls when
    its send and receive paths compete, or that lets a full receive ring block
    transmission. The echo service makes this self-checking - everything sent
    must come back, byte for byte, each byte where it was in the stream (the
    checked stream, see StreamCheck).
    """
    total = args.duplex_bytes
    chunk = 4096
    slab = checked_stream.slab(chunk)

    s = tcp_socket(host)
    s.settimeout(20.0)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    try:
        s.connect((host, ECHO_PORT))
    except OSError as e:
        return False, f"connect failed: {type(e).__name__}"

    sent = [0]
    check = StreamCheck()
    stop = threading.Event()

    def sender():
        try:
            while sent[0] < total and not stop.is_set():
                n = min(chunk, total - sent[0])
                s.sendall(checked_stream.cut(slab, sent[0], n))
                sent[0] += n
        except OSError:
            stop.set()

    def receiver():
        try:
            while check.received < total and not stop.is_set():
                data = s.recv(65536)
                if not data:
                    break
                if not check.take(data):
                    stop.set()
                    return
        except OSError:
            stop.set()

    t_send = threading.Thread(target=sender, daemon=True)
    t_recv = threading.Thread(target=receiver, daemon=True)
    start = time.monotonic()
    t_send.start()
    t_recv.start()
    t_send.join(timeout=60)
    t_recv.join(timeout=60)
    elapsed = time.monotonic() - start
    s.close()

    if check.wrong_at is not None:
        return False, f"the echo is not the stream that was sent from stream offset {check.wrong_at} on"
    if check.received < total:
        return False, f"only {check.received}/{total} bytes came back"
    rate = (total * 2 * 8) / elapsed / 1e6
    return True, f"{total} B each way, byte-exact, {rate:.1f} Mbit/s aggregate"


# How long a client of a full device waits for its answer. A client that found no slot tries again after 1, 3 and 7 s.
ANSWER_SECONDS = 5.0
# How long one that has its slot waits for its echo.
ECHO_SECONDS = 15.0


class AdminSilent(Exception):
    """The admin port gave a new client no answer in ANSWER_SECONDS."""


def admin_answers(host):
    """Seconds until the admin port answered a new client. Its own socket and the first packet, as in
    test_arena_starvation: is it reachable, not how fast is the whole reply."""
    begin = time.monotonic()
    s = tcp_socket(host)
    s.settimeout(ANSWER_SECONDS)
    try:
        s.connect((host, ADMIN_PORT))
        s.sendall(devlib.admin_request("status"))
        if b"ipv4" not in s.recv(4096):
            raise AdminSilent("no status in its answer")
    except OSError as e:
        raise AdminSilent(type(e).__name__) from e
    finally:
        s.close()
    return time.monotonic() - begin


def test_pool_saturation(host, args):
    """Every connection slot busy at once, all carrying traffic - and the admin port answers beside them.

    Not just opened - opened *and used*, continuously. This is where a stack
    that shares buffers badly, or services connections unfairly, shows it: one
    starved connection is enough to fail.

    One more client than ordinary connections have room for knocks before the
    first round and stays. The last slot is a service port's all the same, so
    the admin port is asked three times, each time by a new client: before the
    rounds, half way - the former client's connection lingers there - and
    behind them.
    """
    count = args.connections
    rounds = 20
    socks = []
    knocker = tcp_socket(host)
    knocker.settimeout(ANSWER_SECONDS)
    # a reset at its end: a FIN would be repeated into the scenarios behind this one
    knocker.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                       struct.pack("ii", 1, 0))
    try:
        for _ in range(count):
            s = tcp_socket(host)
            s.settimeout(ECHO_SECONDS)
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            s.connect((host, ECHO_PORT))
            socks.append(s)
    except OSError as e:
        for s in (*socks, knocker):
            s.close()
        return False, f"could only open {len(socks)}/{count} connections: {type(e).__name__}"

    per_conn = [0] * len(socks)
    longest = 0.0
    try:
        try:
            knocker.connect((host, ECHO_PORT))
        except OSError:
            pass   # refused at once is an answer too
        for r in range(rounds):
            if r in (0, rounds // 2):
                longest = max(longest, admin_answers(host))
            for i, s in enumerate(socks):
                s.sendall(f"conn{i:02d}-round{r:02d}".encode())
            for i, s in enumerate(socks):
                want = f"conn{i:02d}-round{r:02d}".encode()
                got = b""
                while len(got) < len(want):
                    chunk = s.recv(len(want) - len(got))
                    if not chunk:
                        return False, f"connection {i} closed early"
                    got += chunk
                if got != want:
                    return False, f"connection {i} echoed the wrong bytes"
                per_conn[i] += 1
        longest = max(longest, admin_answers(host))
    except AdminSilent as e:
        return False, f"the admin port did not answer beside {len(socks)} busy connections: {e}"
    except OSError as e:
        return False, f"traffic on {len(socks)} connections failed: {type(e).__name__}"
    finally:
        for s in (*socks, knocker):
            s.close()

    starved = [i for i, n in enumerate(per_conn) if n < rounds]
    if starved:
        return False, f"connections {starved} were starved"
    return True, (f"{len(socks)} connections x {rounds} round trips, none starved; the admin port answered three times "
                  f"beside them, within {longest:.2f} s")


def test_slow_reader(host, args):
    """A peer that accepts data far more slowly than the device sends it.

    The device's send buffer fills, our receive window shuts, and the transfer
    has to survive on zero-window probes until we drain. A stack that mishandles
    this deadlocks - and the failure only appears with a reader this slow.
    """
    duration = args.slow_seconds
    s = tcp_socket(host)
    s.settimeout(30.0)
    try:
        s.connect((host, SOURCE_PORT))
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    except OSError as e:
        return False, f"connect failed: {type(e).__name__}"

    total = 0
    deadline = time.monotonic() + duration
    try:
        while time.monotonic() < deadline:
            # Read a little, then stall on purpose.
            data = s.recv(512)
            if not data:
                break
            total += len(data)
            time.sleep(0.25)
    except socket.timeout:
        return False, f"the device stopped sending entirely after {total} B (zero-window stall)"
    except OSError as e:
        return False, f"transfer broke: {type(e).__name__}"
    finally:
        s.close()

    if total == 0:
        return False, "the device sent nothing at all"
    return True, f"{total} B trickled out over {duration}s without stalling"


def test_transfer_integrity(host, args):
    """A large transfer, verified byte for byte.

    Throughput tests measure speed and quietly tolerate corruption. This one
    only asks one question: is every byte that arrived the byte that was sent,
    in order. Retransmission, out-of-order delivery and reassembly all have to
    be right for this to pass.

    What is sent is the checked stream, judged by stream position. The 64 KiB
    block this sent over and over until 2026-12-03 read the same after a block
    came back from 65536 bytes too early: a 16-bit offset, the very bug a
    transfer this long is there to find.
    """
    size = args.integrity_bytes
    block = 65536
    slab = checked_stream.slab(block)
    check = StreamCheck()

    s = tcp_socket(host)
    s.settimeout(60.0)
    try:
        s.connect((host, ECHO_PORT))
    except OSError as e:
        return False, f"connect failed: {type(e).__name__}"

    stop = threading.Event()

    def receiver():
        try:
            while check.received < size and not stop.is_set():
                data = s.recv(65536)
                if not data:
                    break
                check.take(data)
        except OSError:
            stop.set()

    t = threading.Thread(target=receiver, daemon=True)
    t.start()
    try:
        sent = 0
        while sent < size:
            n = min(block, size - sent)
            s.sendall(checked_stream.cut(slab, sent, n))
            sent += n
    except OSError as e:
        stop.set()
        s.close()
        return False, f"send failed after {sent} B: {type(e).__name__}"

    t.join(timeout=90)
    s.close()

    if check.wrong_at is not None:
        return False, f"the echo is not the stream that was sent from stream offset {check.wrong_at} on"
    if check.received != size:
        return False, f"only {check.received}/{size} bytes returned"
    return True, f"{size} B echoed, every byte where it was in the stream"


def test_active_connect(host, _args):
    """The device opens a connection to *us*.

    Everything else in every suite is the device accepting. The active-open
    path - our SYN, SynSent, the sequence number chosen for an outbound
    connection - is a completely separate branch of the state machine, and
    until this test nothing on hardware had ever executed it.
    """
    listener = tcp_socket(host)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("", 0))
    listener.listen(1)
    listener.settimeout(15.0)
    port = listener.getsockname()[1]

    ctrl = udp_socket(host)
    ctrl.settimeout(2.0)
    try:
        ctrl.sendto(f"connect {port}".encode(), (host, CONTROL_PORT))
        conn, addr = listener.accept()
        conn.settimeout(10.0)
        greeting = conn.recv(64)
        if b"hello-from-device" not in greeting:
            return False, f"connected but greeted with {greeting!r}"
        conn.sendall(b"reply-from-host")
        echoed = conn.recv(64)
        conn.close()
        if echoed != b"reply-from-host":
            return False, f"the device did not echo on its own connection (got {echoed!r})"
        return True, f"the device connected out from {addr[0]}, greeted and echoed"
    except socket.timeout:
        return False, "the device never connected back"
    except OSError as e:
        return False, f"active connect failed: {type(e).__name__}"
    finally:
        ctrl.close()
        listener.close()


def test_rapid_open_close(host, args):
    """Connections opened and closed as fast as the host can manage.

    Exercises the TIME_WAIT path and slot recycling under pressure. A stack
    that leaks a slot per cycle fails within a few hundred iterations; one that
    reuses a slot too eagerly corrupts the next connection.
    """
    cycles = args.churn_cycles
    ok = 0
    for i in range(cycles):
        s = tcp_socket(host)
        s.settimeout(6.0)
        try:
            s.connect((host, ECHO_PORT))
            probe = f"churn{i:04d}".encode()
            s.sendall(probe)
            if s.recv(32) == probe:
                ok += 1
        except OSError:
            pass
        finally:
            s.close()
    if ok < cycles:
        return False, f"only {ok}/{cycles} rapid cycles completed"
    return True, f"{cycles}/{cycles} open/echo/close cycles"


def test_lossy_link(host, args):
    """The device on a link that loses and reorders packets.

    This is the scenario congestion control, fast retransmit and out-of-order
    receive exist for, and until now they had only ever been exercised by unit
    tests. `tc netem` on the host's egress makes a real link behave badly on
    purpose: one direction of it, what the host sends to the device's IPv4
    address. What the device sends is never lost, delayed or reordered (its own
    recovery sees lost acknowledgements only), and neither is anything the host
    sends to others over the same interface.

    Needs CAP_NET_ADMIN to install the qdisc; skipped cleanly without it.
    """
    iface = args.iface
    if not iface:
        return True, "skipped: no interface given (--iface)"
    try:
        address = socket.gethostbyname(host)
    except OSError:
        return True, f"skipped: the netem helper impairs one IPv4 address, and {host} is none"

    # Installing a qdisc needs CAP_NET_ADMIN, which this process does not have
    # and should not get. The helper installed by enable_netem_tests.sh holds it
    # instead: it takes an interface, a loss percentage and the device's address,
    # builds the tc command lines itself, and - the part that matters - REMOVES the
    # qdisc when the pipe below closes.
    #
    # That is why the impairment is scoped to a `with` block rather than added
    # here and deleted in a finally. A finally does not run when the interpreter
    # is killed, and a netem qdisc left on the interface is invisible: it just
    # quietly adds 20 ms and 5 % loss to every measurement afterwards, on a board
    # whose numbers already move between runs.
    if not os.access(NETEM_HELPER, os.X_OK):
        return True, ("skipped: installing netem needs CAP_NET_ADMIN - run "
                      "'sudo ./scripts/enable_netem_tests.sh' once, or rerun as "
                      f"'sudo ./scripts/net_scenarios.py {args.host} -t lossy-link "
                      f"--iface {iface}'")

    try:
        holder = subprocess.Popen([NETEM_HELPER, iface, str(args.loss), address],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
    except OSError as e:
        return True, f"skipped: could not start {NETEM_HELPER}: {e}"

    # Wait for the qdisc to actually exist. Without this the transfer starts on
    # a clean link and the test measures nothing in particular.
    if (holder.stdout.readline().strip() != "ready"):
        holder.kill()
        detail = holder.stderr.read().strip() or "no reason given"
        if detail.startswith("usage:"):
            # It knows no address and would impair everything the interface sends.
            return True, (f"skipped: {NETEM_HELPER} is an old one, for the whole interface instead of the device - "
                          "run 'sudo ./scripts/enable_netem_tests.sh' again")
        return False, f"netem helper did not come up: {detail}"

    try:
        ok, detail = over_the_lossy_link(address, args)
    finally:
        # Closing the pipe is what removes the qdisc. Waiting is not optional:
        # the next test starts immediately, and it should not begin while the
        # link still has 20 ms of delay on it.
        holder.stdin.close()
        try:
            holder.wait(timeout=15)
        except subprocess.TimeoutExpired:
            holder.kill()
            holder.wait(timeout=5)
    # The lease did not last, or its qdisc is still there: either way somebody has to hear of it.
    if holder.returncode != 0:
        said = holder.stderr.read().strip(
        ) or f"exit status {holder.returncode}"
        return False, f"{detail}; the netem helper: {said}"
    return ok, detail


def over_the_lossy_link(address, args):
    """test_lossy_link's transfer, once the link is one."""
    try:
        size = args.integrity_bytes // 4
        block = 8192
        # The checked stream by position, as `integrity` sends it: one 8 KiB block over and over read the same
        # after a block came back from 8192 bytes (or any multiple) too early - what a repair after a loss gets
        # wrong.
        slab = checked_stream.slab(block)
        s = tcp_socket(address)
        s.settimeout(60.0)
        s.connect((address, ECHO_PORT))
        check = StreamCheck()
        stop = threading.Event()

        def receiver():
            try:
                while check.received < size and not stop.is_set():
                    data = s.recv(65536)
                    if not data:
                        break
                    check.take(data)
            except OSError:
                stop.set()

        t = threading.Thread(target=receiver, daemon=True)
        t.start()
        start = time.monotonic()
        sent = 0   # bound before the loop so the failure path can report it
        while sent < size:
            n = min(block, size - sent)
            s.sendall(checked_stream.cut(slab, sent, n))
            sent += n
        t.join(timeout=120)
        elapsed = time.monotonic() - start
        s.close()

        if check.wrong_at is not None:
            return False, (f"data corrupted over a lossy link: the echo is not the stream that was sent from "
                           f"stream offset {check.wrong_at} on")
        if check.received != size:
            return False, f"only {check.received}/{size} B survived a {args.loss}% loss link"
        rate = (size * 2 * 8) / elapsed / 1e6
        return True, (f"{size} B echoed byte-exact over a {args.loss}% loss, "
                      f"reordering link ({rate:.2f} Mbit/s)")
    except OSError as e:
        return False, f"transfer over lossy link failed: {type(e).__name__}"


def test_half_close(host, _args):
    """We stop sending but keep reading; the device must finish its side.

    A half-closed connection is ordinary (it is how HTTP/1.0 and many
    request/response protocols end), and a stack that treats our FIN as "tear
    everything down" loses the tail of its own reply.
    """
    s = tcp_socket(host)
    s.settimeout(10.0)
    try:
        s.connect((host, ECHO_PORT))
        s.sendall(b"last-request")
        s.shutdown(socket.SHUT_WR)          # our FIN; theirs should still come
        got = b""
        deadline = time.monotonic() + 8
        while len(got) < len(b"last-request") and time.monotonic() < deadline:
            chunk = s.recv(64)
            if not chunk:
                break
            got += chunk
        if got != b"last-request":
            return False, f"the reply was lost after our half-close (got {got!r})"
        return True, "the device completed its reply after our half-close"
    except OSError as e:
        return False, f"half-close failed: {type(e).__name__}"
    finally:
        s.close()


def test_tiny_writes(host, args):
    """Hundreds of one-byte writes.

    This is what an interactive protocol looks like - a keypress, a sensor
    reading, a status byte - and it is the worst case for a stack that
    allocates or acknowledges per segment. Nagle should coalesce them; what
    must not happen is loss, reordering, or a per-byte round trip that takes
    so long the test times out.

    The bytes are the checked stream's first 300, no run of which comes again
    within them: `i % 251`, what this sent until 2026-12-03, read the same after
    251 of them came back twice.
    """
    count = 300
    s = tcp_socket(host)
    s.settimeout(20.0)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    try:
        s.connect((host, ECHO_PORT))
        expected = checked_stream.cut(checked_stream.slab(count), 0, count)
        received = bytearray()

        def receiver():
            try:
                while len(received) < count:
                    chunk = s.recv(count - len(received))
                    if not chunk:
                        return
                    received.extend(chunk)
            except OSError:
                pass

        t = threading.Thread(target=receiver, daemon=True)
        t.start()
        for b in expected:
            s.sendall(bytes([b]))
        t.join(timeout=20)

        if len(received) != count:
            return False, f"only {len(received)}/{count} single bytes came back"
        if bytes(received) != expected:
            return False, ("the one-byte writes came back reordered or corrupted from byte "
                           f"{first_difference(received, expected)} on")
        return True, f"{count} one-byte writes echoed in order"
    except OSError as e:
        return False, f"tiny writes failed: {type(e).__name__}"
    finally:
        s.close()


def test_abrupt_reset(host, args):
    """A client that dies mid-transfer without closing.

    SO_LINGER 0 makes the kernel send a RST instead of a FIN, which is what a
    crashed process or a yanked cable looks like. The device must free the
    connection and keep serving - a stack that leaves the slot occupied runs
    out after a handful of crashes.
    """
    cycles = 12
    for i in range(cycles):
        s = tcp_socket(host)
        s.settimeout(8.0)
        try:
            s.connect((host, SINK_PORT))
            s.sendall(b"x" * 8192)          # mid-transfer
            s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                         struct.pack("ii", 1, 0))   # RST on close
        except OSError as e:
            return False, f"cycle {i} failed before the reset: {type(e).__name__}"
        finally:
            s.close()

    # If the slots leaked, this cannot open. One immediate probe races the
    # board's SPI-wedge recovery, though: a wedge in the RST burst can eat a
    # frame and stall the very next connect (seen 2026-08-17, recovered by
    # itself). Three probes over ~6 s tolerate that window while still
    # failing a real leak - leaked slots stay occupied until the 30 s
    # keepalive, far beyond these retries.
    for attempt in range(3):
        if echo_roundtrip(host):
            note = "" if attempt == 0 else f" (echo probe needed {attempt + 1} tries)"
            return True, f"{cycles} connections reset mid-transfer, slots reclaimed{note}"
        time.sleep(3.0)
    return False, f"the device stopped serving after {cycles} abrupt resets"


def test_mtu_boundaries(host, args):
    """Payloads at exactly the sizes that break naive segmentation.

    One byte either side of the segment size, the segment size itself, and
    sizes that straddle it. Off-by-one errors in segmentation and reassembly
    live exactly here and nowhere else.

    Each payload is a cut of the checked stream, from where the one before it
    ended: `i % 253`, what this sent until 2026-12-03, read the same after a
    multiple of 253 bytes came back from the wrong place.
    """
    mss = 1460
    sizes = [1, 2, mss - 1, mss, mss + 1, 2 *
             mss - 1, 2 * mss, 2 * mss + 1, 4000, 8000]
    slab = checked_stream.slab(max(sizes))
    offset = 0
    for size in sizes:
        payload = checked_stream.cut(slab, offset, size)
        offset += size
        s = tcp_socket(host)
        s.settimeout(15.0)
        try:
            s.connect((host, ECHO_PORT))
            s.sendall(payload)
            got = b""
            while len(got) < size:
                chunk = s.recv(size - len(got))
                if not chunk:
                    return False, f"connection closed at {len(got)}/{size} bytes"
                got += chunk
            if got != payload:
                return False, f"a {size}-byte payload came back altered from byte {first_difference(got, payload)} on"
        except OSError as e:
            return False, f"a {size}-byte payload failed: {type(e).__name__}"
        finally:
            s.close()
    return True, f"{len(sizes)} payload sizes around the segment boundary, all byte-exact"


def test_mixed_load(host, args):
    """Every service at once: TCP echo, TCP sink, TCP source and UDP echo.

    Real devices do not do one thing at a time. This is where buffer sharing,
    socket pool sizing and service fairness are decided, and none of the
    single-purpose tests would notice a problem here.
    """
    duration = args.mixed_seconds
    stop = threading.Event()
    errors = []
    counts = {"echo": 0, "sink": 0, "source": 0, "udp": 0}

    # Each TCP worker may replace its connection a bounded number of times.
    # The assertion of this scenario is CONTINUITY - every service keeps
    # doing work for the whole window - not that one TCP connection survives
    # 15 s of every-service-at-once. Under this deliberate overload the pool
    # can momentarily refuse a connect, WHICH IS THE BOUNDED POOL WORKING
    # (the device logs "connection pool full, refusing" as designed), and on
    # the radio a loss burst can outlive a timeout. Three connections per
    # worker is far below the reclaim machinery (keepalive is 30 s away); a
    # service that is genuinely wedged exhausts them and still fails. Data
    # CORRUPTION fails immediately - that is never weather.
    def bounded_reconnects(label, run_one):
        failures = 0
        while not stop.is_set():
            try:
                run_one()
                return
            except OSError as e:
                failures += 1
                if failures >= 3:
                    errors.append(
                        f"{label}: {type(e).__name__} (3 connections)")
                    return
                time.sleep(1.0)

    def tcp_echo_worker():
        def one_connection():
            s = tcp_socket(host)
            s.settimeout(15.0)
            s.connect((host, ECHO_PORT))
            probe = b"mixed-echo"
            while not stop.is_set():
                s.sendall(probe)
                got = b""
                while len(got) < len(probe):
                    chunk = s.recv(len(probe) - len(got))
                    if not chunk:
                        raise OSError("closed")
                    got += chunk
                if got != probe:
                    errors.append("echo mismatch")
                    return
                counts["echo"] += 1
            s.close()
        bounded_reconnects("echo", one_connection)

    def tcp_sink_worker():
        def one_connection():
            s = tcp_socket(host)
            s.settimeout(15.0)
            s.connect((host, SINK_PORT))
            block = b"s" * 4096
            while not stop.is_set():
                s.sendall(block)
                counts["sink"] += 1
            s.close()
        bounded_reconnects("sink", one_connection)

    def tcp_source_worker():
        def one_connection():
            s = tcp_socket(host)
            s.settimeout(15.0)
            s.connect((host, SOURCE_PORT))
            while not stop.is_set():
                data = s.recv(65536)
                if not data:
                    break
                counts["source"] += len(data)
            s.close()
        bounded_reconnects("source", one_connection)

    def udp_worker():
        try:
            u = udp_socket(host)
            u.settimeout(3.0)
            while not stop.is_set():
                u.sendto(b"mixed-udp", (host, 9000))
                try:
                    u.recv(64)
                    counts["udp"] += 1
                except socket.timeout:
                    pass
                time.sleep(0.02)
            u.close()
        except OSError as e:
            errors.append(f"udp: {type(e).__name__}")

    workers = [threading.Thread(target=f, daemon=True)
               for f in (tcp_echo_worker, tcp_sink_worker, tcp_source_worker, udp_worker)]
    for w in workers:
        w.start()
    time.sleep(duration)
    stop.set()
    for w in workers:
        w.join(timeout=20)

    if errors:
        return False, f"services failed: {'; '.join(sorted(set(errors)))}"
    idle = [k for k, v in counts.items() if v == 0]
    if idle:
        return False, f"these services did nothing at all: {idle}"
    return True, (f"echo {counts['echo']} round trips, sink {counts['sink']} blocks, "
                  f"source {counts['source'] // 1024} KiB, udp {counts['udp']} - all concurrent")


# ---------------------------------------------------------------------------
# The device as a CLIENT.
#
# Everything above - and every other suite - has the device accepting. The
# active open is a different branch of the state machine (our SYN, SynSent, the
# sequence number for an outbound connection, and the teardown when the peer
# rather than the application closes first), and `connect <port>` on the UDP
# control port is the only way to drive it. One scenario used to cover it, with
# fifteen bytes and one connection; these cover the paths that a device dialling
# out actually meets - a server that is not there, one that hangs up, one that
# resets, and doing it again afterwards.
# ---------------------------------------------------------------------------
def host_listener(host, backlog=1, timeout=15.0):
    """A listening socket on an ephemeral port, for the device to connect INTO."""
    listener = tcp_socket(host)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("", 0))
    listener.listen(backlog)
    listener.settimeout(timeout)
    return listener, listener.getsockname()[1]


def invite(host, port):
    """Ask the device to open a TCP connection back to us on `port`."""
    ctrl = udp_socket(host)
    ctrl.settimeout(2.0)
    try:
        ctrl.sendto(f"connect {port}".encode(), (host, CONTROL_PORT))
    finally:
        ctrl.close()


def await_device(host, listener, greet_timeout=10.0, retry=2.0):
    """Invite the device in and take its greeting. Returns (conn, error).

    The invitation is a single UDP datagram and is repeated until the listener
    accepts or its timeout runs out. Sending it once made these scenarios
    flaky for the least interesting possible reason - one lost datagram reads
    exactly like a device that refuses to dial - and re-inviting is free: the
    control service ignores the verb while it already has a connection.
    """
    port = listener.getsockname()[1]
    deadline = time.monotonic() + listener.gettimeout()
    listener.settimeout(retry)
    conn = None
    while conn is None:
        invite(host, port)
        try:
            conn, _addr = listener.accept()
        except socket.timeout:
            if time.monotonic() >= deadline:
                return None, "the device never connected back"
    conn.settimeout(greet_timeout)
    try:
        greeting = conn.recv(64)
    except socket.timeout:
        conn.close()
        return None, "the device connected but never greeted"
    if b"hello-from-device" not in greeting:
        conn.close()
        return None, f"connected but greeted with {greeting!r}"
    return conn, None


def test_client_bulk(host, args):
    """The device's own connection carries real traffic, not one small message.

    The existing active-connect scenario proves the handshake. This proves the
    connection: data in both directions, byte for byte, on a socket the DEVICE
    opened - which is the one that gets a send ring, a receive window and a
    congestion window like any other and had never been asked to use them.

    The rounds are the checked stream, one cut of it after the other:
    `(i * 31 + j) & 0xFF`, what this sent until 2026-12-03, came round again
    after 256 rounds, and an echo from that many rounds before read as right.
    """
    rounds = args.client_rounds
    chunk = 200                      # the device echoes through a 256-byte buffer
    slab = checked_stream.slab(chunk)
    listener, _port = host_listener(host)
    conn = None
    try:
        conn, err = await_device(host, listener)
        if err:
            return False, err
        conn.settimeout(10.0)
        sent = 0
        for i in range(rounds):
            payload = checked_stream.cut(slab, sent, chunk)
            conn.sendall(payload)
            got = b""
            while len(got) < chunk:
                part = conn.recv(chunk - len(got))
                if not part:
                    return False, f"the device closed after {sent} B"
                got += part
            if got != payload:
                return False, (f"round {i}: the device echoed different bytes from stream offset "
                               f"{sent + first_difference(got, payload)} on")
            sent += chunk
        return True, f"{sent} B echoed byte-for-byte on the device's own connection"
    except OSError as e:
        return False, f"the device's connection failed: {type(e).__name__}: {e}"
    finally:
        if conn:
            conn.close()
        listener.close()


def test_client_refused(host, _args):
    """The device dials a port nobody is listening on.

    The answer is a RST, and what matters is what the device does with it: the
    connection must go away and the slot must come back. If it does not, the
    ONE outbound slot is held and the device can never dial again - which looks
    exactly like the device ignoring the command.
    """
    listener, port = host_listener(host)
    listener.close()                 # nothing is listening there now
    invite(host, port)
    time.sleep(2.0)

    # The proof is not the refusal, it is that the next one still works.
    listener2, _port2 = host_listener(host, timeout=8.0)
    conn = None
    try:
        conn, err = await_device(host, listener2)
        if err:
            return False, f"after a refused connect, {err}"
        return True, "the refusal freed the slot and the next connect worked"
    finally:
        if conn:
            conn.close()
        listener2.close()


def test_client_peer_closes(host, _args):
    """The server hangs up first, and the device must notice.

    A peer's FIN puts the connection in CLOSE_WAIT, which is neither
    established nor closed. Nothing in the control service used to look at that
    state, so the connection - a pool slot and its arena blocks - was held until
    the twenty-second lifetime ran out, and a second `connect` in that window
    was silently ignored. The device is given eight seconds here on purpose:
    the old behaviour cannot pass, and a correct one needs a service pass.
    """
    listener, _port = host_listener(host)
    conn, err = await_device(host, listener)
    listener.close()
    if err:
        return False, err
    conn.close()                     # FIN from us, immediately after the greeting

    started = time.monotonic()
    listener2, _port2 = host_listener(host, timeout=8.0)
    conn2 = None
    try:
        conn2, err = await_device(host, listener2)
        if err:
            return False, f"after the peer closed, {err} (waited {time.monotonic()-started:.1f}s)"
        return True, (f"the device released its half-closed connection and dialled again "
                      f"{time.monotonic()-started:.1f}s later")
    finally:
        if conn2:
            conn2.close()
        listener2.close()


def test_client_abrupt_reset(host, _args):
    """The server resets the device's own connection.

    Same question as the half-close above, with the answer TCP gives when
    something dies rather than hangs up. A stack that only frees the slot on an
    orderly close leaks it here.
    """
    listener, _port = host_listener(host)
    conn, err = await_device(host, listener)
    listener.close()
    if err:
        return False, err
    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                    struct.pack("ii", 1, 0))
    conn.close()                     # RST, not FIN

    listener2, _port2 = host_listener(host, timeout=8.0)
    conn2 = None
    try:
        conn2, err = await_device(host, listener2)
        if err:
            return False, f"after a reset, {err}"
        return True, "the reset freed the device's outbound slot"
    finally:
        if conn2:
            conn2.close()
        listener2.close()


def test_client_repeat(host, args):
    """The device dials out again and again.

    One outbound connection proves the path exists; a leak of one slot, one
    connection struct or one arena block per dial only shows up on the Nth. The
    device has exactly ONE outbound slot, so the Nth connect is also the proof
    that every previous one was fully released.
    """
    cycles = args.client_cycles
    started = time.monotonic()
    for i in range(cycles):
        listener, _port = host_listener(host, timeout=10.0)
        conn = None
        try:
            conn, err = await_device(host, listener)
            if err:
                return False, f"dial {i + 1}/{cycles}: {err}"
            conn.sendall(b"ping")
            if conn.recv(16) != b"ping":
                return False, f"dial {i + 1}/{cycles}: the device stopped echoing"
        finally:
            if conn:
                conn.close()
            listener.close()
    elapsed = time.monotonic() - started
    return True, f"{cycles} outbound connections, all greeted and echoed, in {elapsed:.1f}s"


def test_client_while_busy(host, _args):
    """The device dials out while it is saturating the link.

    The outbound path competes for the same staging ring, packet pool and arena
    as the bulk transfer. A SYN that cannot be staged, or a connection that
    cannot get a buffer, fails here and nowhere else.
    """
    stop = threading.Event()
    pulled = [0]

    def download():
        s = tcp_socket(host)
        s.settimeout(10.0)
        try:
            s.connect((host, SOURCE_PORT))
            while not stop.is_set():
                data = s.recv(65536)
                if not data:
                    break
                pulled[0] += len(data)
        except OSError:
            pass
        finally:
            s.close()

    worker = threading.Thread(target=download, daemon=True)
    worker.start()
    time.sleep(1.0)                  # let it reach full rate
    listener, _port = host_listener(host, timeout=10.0)
    conn = None
    try:
        conn, err = await_device(host, listener)
        if err:
            return False, f"while sourcing {pulled[0] // 1024} KiB, {err}"
        conn.sendall(b"busy-probe")
        if conn.recv(32) != b"busy-probe":
            return False, "the device connected out but stopped echoing under load"
        return True, (f"dialled out and echoed while sourcing "
                      f"{pulled[0] // 1024} KiB")
    finally:
        stop.set()
        if conn:
            conn.close()
        listener.close()
        worker.join(timeout=15)


def test_arena_starvation(host, args):
    """One peer that stops reading must not stop every other connection.

    The regression test for docs/TODO.md 00000a. The ring arena is shared, and
    it used to be first-come: connections whose peer stops reading grow their
    rings until every block is spoken for, and the NEXT connection to establish
    gets nothing at all - it is accepted, it answers pings, and it can never
    queue a byte, because the free space of a queue holding no block is exactly
    what the arena has spare. On hardware that was a download the device
    accepted and never sourced, and an admin port that stopped answering, both
    in the same soak cycle.

    So: fill the arena with connections nobody reads, then ask for a download
    and for the admin port. Both must still work - slowly is fine, silence is
    not.
    """
    holders = args.starve_connections
    stuffers = []
    try:
        for _ in range(holders):
            s = tcp_socket(host)
            s.settimeout(5.0)
            s.connect((host, ECHO_PORT))
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            s.setblocking(False)
            stuffers.append(s)

        # Write and never read: the echo service's send ring fills first, then
        # its receive ring behind it, and both come out of the arena.
        payload = bytes(1400)
        pushed = 0
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline:
            for s in stuffers:
                try:
                    pushed += s.send(payload)
                except (BlockingIOError, OSError):
                    pass
            time.sleep(0.005)

        got, first = 0, None
        started = time.monotonic()
        d = tcp_socket(host)
        d.settimeout(3.0)
        try:
            d.connect((host, SOURCE_PORT))
            while time.monotonic() - started < 3.0:
                try:
                    chunk = d.recv(65536)
                except socket.timeout:
                    break
                if not chunk:
                    break
                if first is None:
                    first = time.monotonic() - started
                got += len(chunk)
        finally:
            d.close()

        # DELIBERATELY not devlib.admin(). This is not asking the device a
        # question, it is checking that the admin port can still ANSWER while
        # the arena is full - so it wants its own socket, a short timeout, and
        # the first packet, not a complete reply read to the sentinel. Using
        # the shared helper here would wait for the whole answer and turn a
        # liveness check into a throughput one.
        admin_ok = False
        a = tcp_socket(host)
        a.settimeout(5.0)
        try:
            a.connect((host, ADMIN_PORT))
            a.sendall(b"status\n")
            admin_ok = b"ipv4" in a.recv(4096)
        except OSError:
            admin_ok = False
        finally:
            a.close()

        if got < args.starve_floor:
            return False, (f"with {holders} unread connections holding the arena "
                           f"({pushed // 1024} KiB pushed), a download got {got} B "
                           f"in 3 s - the device sourced nothing")
        if not admin_ok:
            return False, (f"the download survived ({got // 1024} KiB) but the admin port "
                           f"did not answer while the arena was full")
        return True, (f"{holders} unread connections holding the arena: download still "
                      f"delivered {got // 1024} KiB (first byte after {first:.2f}s) and "
                      f"the admin port still answered")
    finally:
        for s in stuffers:
            s.close()
        # let the blocks come back before the next scenario
        time.sleep(2.0)


def acknowledged(s):
    """(octets the peer has acknowledged, segment size, window it offers) of `s`, from struct tcp_info (linux/tcp.h):
    tcpi_bytes_acked, tcpi_snd_mss, tcpi_snd_wnd."""
    info = s.getsockopt(socket.IPPROTO_TCP, socket.TCP_INFO, 232)
    (acked,), (segment,), (window,) = (struct.unpack_from(kind, info, offset)
                                       for kind, offset in (("Q", 120), ("I", 16), ("I", 228)))
    return acked, segment, window


def frames_of(window, segment, most):
    """How many frames of this connection's size a receive ring holds, from what the only connection is offered: the
    whole ring, in whole segments of its own size (8 of 1448 octets with timestamps, 7 of 1460 without on the same
    ring). At least one, at most `most`."""
    return min(max(round(window / segment), 1), most)


# The octets a device counts as a frame of its ring: a full segment with timestamps.
RING_FRAME = 1448
# Seconds without traffic before a connection is taken for the only one that receives: one has a part of the ring for a
# quarter of a second after its last octet (tcpReceivingFor).
RING_QUIET = 1.0


def segments_with_data(host):
    """The TCP segments with data the device has counted, this question's own among them; None: it did not say."""
    count = devlib.parse(devlib.admin(host, "metrics", port=ADMIN_PORT)).get(
        "net.tcp_segments_received", "")
    return int(count) if count.isdigit() else None


def first_on_the_ring(host, most):
    """(a connection to the sink, frames the ring has, '' or why that number may be too small). The first connection
    of an idle device is offered the whole ring, one beside another that receives a part of it - right after the
    suite's own echo exchange it was half, half as many uploads came and none of them stood still. So: asked twice,
    each time after a quiet second, and a third time when the two differ; the largest counts. The last one asked stays
    open."""
    before, offers, connection = segments_with_data(host), [], None
    while len(offers) < 2 or (len(offers) == 2 and offers[0] != offers[1]):
        if connection:
            connection.close()
        time.sleep(RING_QUIET)
        connection = tcp_socket(host)
        connection.settimeout(5.0)
        connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        connection.connect((host, SINK_PORT))
        _, segment, window = acknowledged(connection)
        offers.append(frames_of(window, segment, most))
    after = segments_with_data(host)
    doubt = ""
    if segment > RING_FRAME:
        doubt = f"its offer is whole segments of {segment} octets, and what is left over may be a frame"
    elif len(set(offers)) > 1:
        doubt = f"it was offered {', '.join(map(str, offers))} frames, one after the other"
    elif before is None or after is None:
        doubt = "the device does not say whether another connection received"
    elif after - before != 1:   # the second question's own
        doubt = f"others sent the device {after - before - 1} segments meanwhile"
    return connection, max(offers), doubt


def test_talker_starvation(host, args):
    """A small talker that came first must not stop every upload after it.

    The first connection of an idle device is offered the whole receive ring, and one that sends 20 octets now and then
    uses that offer up in half a minute. With one upload fewer than the ring has frames nobody notices; with as many,
    the connections have to take turns, and the turn did not come before the talker's offer was used up: every upload
    was accepted, was given its first two segments and then a window of 0.

    The number of uploads is what matters, and it is read off the talker's own offer (first_on_the_ring). When that
    number may be too small, uploads that all moved prove nothing: skipped, not passed. They open 20 ms apart: many
    openings in one instant are another matter. Judged is each upload's longest time without a new octet acknowledged,
    from its opening on: more than 2 s. One SYN-ACK the device could not send costs a second by itself, and the
    standstills of this fault were 3.08 s and longer.

    A device whose link has no such ring (the radio) shares its receive memory instead and offers more than it takes
    connections: there as many uploads come as it takes.
    """
    every, limit, data = 0.05, 2.0, bytes(16384)
    uploads, held, since, last, least, window = [], [], [], [], [], []
    talker, frames, doubt = first_on_the_ring(
        host, args.connections - 1)   # one of them is the talker
    try:
        talker.setblocking(False)
        begin = speak = time.monotonic()
        while (now := time.monotonic()) - begin < args.talker_seconds:
            if now >= speak:
                talker.send(data[:20])
                speak = now + every
            if len(uploads) < frames and now - begin >= 0.5 + 0.02 * len(uploads):
                s = tcp_socket(host)
                uploads.append(s)
                s.setblocking(False)
                s.connect_ex((host, SINK_PORT))
                for of_each, first in ((held, 0.0), (since, now), (last, 0), (least, 0), (window, "")):
                    of_each.append(first)
            for i, s in enumerate(uploads):
                try:
                    s.send(data)
                except BlockingIOError:
                    pass
                acked, _, offer = acknowledged(s)
                if acked != last[i]:
                    last[i], since[i], least[i] = acked, now, offer
                    continue
                # the smallest: a standstill ends with a window that opened, some ms before the next octet's ACK
                least[i] = min(least[i], offer)
                if now - since[i] > held[i]:
                    # the SYN's own number is acknowledged as an octet: none at all, and it is not accepted yet
                    held[i], window[i] = now - \
                        since[i], f"window then {least[i]}" if acked else "not accepted then"
            time.sleep(0.002)
        spoken = acknowledged(talker)[0]
    finally:
        for s in (*uploads, talker):
            # a reset: what is still queued here must not run on into the next scenario
            s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                         struct.pack("ii", 1, 0))
            s.close()

    longest = max(range(len(uploads)), key=held.__getitem__)
    ring = f"a ring of {frames} frames" if frames < args.connections - \
        1 else "all the connections it takes"
    detail = (f"a talker, then {len(uploads)} uploads for {ring}: {sum(last) // 1024} KiB in "
              f"{args.talker_seconds:g} s, longest standstill {held[longest]:.2f} s ({window[longest]})")
    if held[longest] > limit:
        still = sum(h > limit for h in held)
        return False, f"{still} of {len(uploads)} uploads stood still for more than {limit:g} s - {detail}"
    if spoken < 0.5 * 20 * args.talker_seconds / every:
        return False, f"the talker itself was stopped: {spoken} octets acknowledged - {detail}"
    if doubt:
        return True, f"skipped: not judged, the ring may have more frames than {frames}: {doubt} - {detail}"
    return True, detail


# ---------------------------------------------------------------------------
# The self-test: the echo scenarios against an echo that gets it wrong
# ---------------------------------------------------------------------------
class FakeEcho(threading.Thread):
    """An echo service on this machine's loopback, right - or wrong on purpose.

    With `stale`, the `count` bytes from stream offset `at` on are echoed from `stale` bytes earlier in what this
    connection received: a block taken from one lap of a ring too early, what an offset that wraps does - 65536
    for a 16-bit one. With `crossed`, they are the bytes the connection before this one sent there. The length of
    what comes back stays right; only where its bytes are from is wrong.
    """

    def __init__(self, stale=0, at=0, count=0, crossed=False):
        super().__init__(daemon=True)
        self.stale, self.at, self.count, self.crossed = stale, at, count, crossed
        self.last = bytearray()
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.port = self.listener.getsockname()[1]

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.listener.close()

    def run(self):
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            # what this connection sends, and what the one before it sent (complete: it was echoed and read)
            got = bytearray()
            before, self.last = self.last, got
            threading.Thread(target=echo_back, args=(connection, self.stale, self.at, self.count, got,
                                                     before if self.crossed else None), daemon=True).start()


class FakePool:
    """A device with `slots` connections on this machine's loopback, an echo and an admin port. A client without a slot
    is connected and gets no answer, like one in a listen backlog. `kept`: the last slot is the admin port's;
    `lingers`: a slot the admin port used does not come back. `answer`: what the admin port says."""

    def __init__(self, slots, kept=True, lingers=False, answer=b"ipv4 192.0.2.1\nend\n"):
        self.free, self.kept, self.lingers, self.answer, self.asked = slots, kept, lingers, answer, 0
        self.lock, self.waiting, self.listeners = threading.Lock(), [], []
        for _ in range(2):
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.bind(("127.0.0.1", 0))
            listener.listen(32)
            listener.setblocking(False)
            self.listeners.append(listener)
        self.echo_port, self.admin_port = (
            one.getsockname()[1] for one in self.listeners)

    def __enter__(self):
        threading.Thread(target=self.accept, daemon=True).start()
        return self

    def __exit__(self, *_):
        for one in (*self.listeners, *self.waiting):
            one.close()

    def accept(self):
        while True:
            try:
                select.select(self.listeners, [], [])
                # the echo's first, all of them: who connected before an admin client has its slot before it
                for listener, serve, least in zip(self.listeners, (self.echo, self.admin),
                                                  (2 if self.kept else 1, 1)):
                    self.let_in(listener, serve, least)
            except (OSError, ValueError):   # closed
                return

    def let_in(self, listener, serve, least):
        while True:
            try:
                connection, _ = listener.accept()
            except BlockingIOError:
                return
            connection.setblocking(True)
            with self.lock:
                room = self.free >= least
                self.free -= room
            if room:
                threading.Thread(target=serve, args=(
                    connection,), daemon=True).start()
            else:
                self.waiting.append(connection)

    def echo(self, connection):
        with connection:
            try:
                while data := connection.recv(4096):
                    connection.sendall(data)
            except OSError:
                pass
        with self.lock:
            self.free += 1

    def admin(self, connection):
        with self.lock:   # before the answer: the next client comes right behind it
            self.free += not self.lingers
            self.asked += 1
        with connection:
            try:
                connection.recv(256)
                connection.sendall(self.answer)
            except OSError:
                pass


def pool_self_test(module):
    """pool-saturation against FakePool: 15 connections and the admin port have room in 16 slots of which the last is
    kept. A slot fewer starves a connection; a last slot anyone may take goes to the client too many, and one the
    admin port gets once only is gone at its second client. Short is only the wait that has to run out, so a busy
    machine changes no verdict. A line a failure."""
    failures = []
    kept = module.ECHO_PORT, module.ADMIN_PORT, module.ANSWER_SECONDS, module.ECHO_SECONDS
    args = argparse.Namespace(connections=15)
    starved, silent = "traffic on 15 connections failed", "the admin port did not answer beside 15 busy connections"
    for name, wanted, fake in (
            ("the last slot kept", "15 connections x 20 round trips, none starved; the admin port answered",
             {"slots": 16}),
            ("more slots than clients", "15 connections x 20 round trips, none starved", {
             "slots": 20, "kept": False}),
            ("a slot too few", starved, {"slots": 15}),
            ("the last slot for anyone", silent, {"slots": 16, "kept": False}),
            ("a slot that lingers", silent, {"slots": 16, "lingers": True}),
            ("an answer that is no status", silent, {"slots": 16, "answer": b"busy\nend\n"})):
        with FakePool(**fake) as device:
            module.ECHO_PORT, module.ADMIN_PORT = device.echo_port, device.admin_port
            module.ANSWER_SECONDS = 0.5 if wanted is silent else 60.0
            module.ECHO_SECONDS = 0.5 if wanted is starved else 60.0
            try:
                ok, detail = module.test_pool_saturation("127.0.0.1", args)
            finally:
                module.ECHO_PORT, module.ADMIN_PORT, module.ANSWER_SECONDS, module.ECHO_SECONDS = kept
        if ok != ("none starved" in wanted) or not detail.startswith(wanted):
            failures.append(
                f"pool-saturation, {name}: wanted {wanted!r}: {ok}, {detail}")
        if ok and device.asked != 3:
            failures.append(
                f"pool-saturation, {name}: the admin port was asked {device.asked} times, not 3")
    return failures


def echo_back(connection, stale, at, count, got=None, before=None):
    """Echo what `connection` sends until it closes, the `count` bytes from offset `at` on from `stale` earlier - or,
    with `before` (what the connection before this one sent), from there at the same offsets: a buffer that kept the
    last connection's bytes."""
    got = bytearray() if got is None else got
    with connection:
        try:
            while data := connection.recv(65536):
                start = len(got)
                got += data
                out = bytearray(data)
                if before is not None:
                    for position in range(max(start, at), min(len(got), at + count, len(before))):
                        out[position - start] = before[position]
                elif stale:
                    for position in range(max(start, at), min(len(got), at + count)):
                        out[position - start] = got[position - stale]
                connection.sendall(out)
        except OSError:
            pass


class FakeDevice(threading.Thread):
    """The device's control service and its own connection, on this machine's loopback: invited by `connect
    <port>`, it dials that port, greets, and echoes the connection as FakeEcho does - right, or `stale`."""

    def __init__(self, stale=0, at=0, count=0):
        super().__init__(daemon=True)
        self.stale, self.at, self.count = stale, at, count
        self.control = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.control.bind(("127.0.0.1", 0))
        self.port = self.control.getsockname()[1]

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.control.close()

    def run(self):
        try:
            invitation, _ = self.control.recvfrom(64)
        except OSError:
            return
        verb, _, port = invitation.decode(errors="replace").partition(" ")
        if verb != "connect" or not port.isdigit():
            return
        try:
            connection = socket.create_connection(
                ("127.0.0.1", int(port)), timeout=10)
            connection.sendall(b"hello-from-device")
        except OSError:
            return
        echo_back(connection, self.stale, self.at, self.count)


class FakeRing:
    """A device with a receive ring of 8 frames, its sink and its counters, on a clock of its own: `time`, `devlib` and
    `tcp_socket` for the talker case's self-test. No socket is opened and nobody waits.

    The suite's own echo exchange ended at time 0; who opens within a quarter of a second of another's last octet is
    offered half the ring. `asked`: the connections before the first upload, the last of them the talker. An upload is
    accepted `late` seconds after its SYN; the last `stuck` of the `uploads` expected are given no window after their
    first two segments, and from `opens` seconds after its SYN on one shows, but no more octet is acknowledged.
    `foreign`: another connection sends 20 segments a second all the time. `parts`: what the n-th connection is offered
    instead, 1 the whole ring, 2 half of it; always whole segments of `segment` octets.
    `counter`: the device counts segments."""

    def __init__(self, uploads=8, asked=2, stuck=0, late=0.0, foreign=False, parts=(), counter=True, ring=8 * 1448,
                 segment=1448, opens=99.0):
        self.uploads, self.asked, self.stuck, self.late = uploads, asked, stuck, late
        self.foreign, self.parts, self.counter, self.ring = foreign, parts, counter, ring
        self.segment, self.opens = segment, opens
        self.now, self.heard, self.questions, self.opened = 0.0, 0.0, 0, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def admin(self, _host, _command, port):
        assert port == ADMIN_PORT
        self.heard, self.questions = self.now, self.questions + 1
        count = self.questions + (int(20 * self.now) if self.foreign else 0)
        return f"net.{'tcp_segments_received' if self.counter else 'other'} {count}\nend\n"

    parse = staticmethod(devlib.parse)

    def tcp_socket(self, _host):
        return FakeRingConnection(self)


class FakeRingConnection:
    """What the talker case uses of a socket, answered by a FakeRing."""

    def __init__(self, device):
        self.device, self.acked, self.sent, self.closed = device, 0, [], False

    def connect(self, address):
        device = self.device
        assert address[1] == SINK_PORT
        device.opened.append(self)
        number, self.at = len(device.opened), device.now
        self.upload = number > device.asked
        self.stuck = number - device.asked > device.uploads - device.stuck
        self.accepted = self.at + (device.late if self.upload else 0.0)
        busy = device.foreign or device.now - device.heard < 0.25
        part = device.parts[number -
                            1] if number <= len(device.parts) else 2 if busy else 1
        self.window = 2 * device.segment if self.upload else device.ring // part // device.segment * device.segment

    connect_ex = connect

    def settimeout(self, _seconds):
        pass

    setblocking = settimeout

    def setsockopt(self, *_option):
        pass

    def getsockopt(self, _level, _option, size):
        there = self.device.now >= self.accepted
        info = bytearray(size)
        struct.pack_into("I", info, 16, self.device.segment)
        # the SYN's own number counts as one
        struct.pack_into("Q", info, 120, self.acked + 1 if there else 0)
        opened = there and self.stuck and self.device.now - self.at >= self.device.opens
        struct.pack_into(
            "I", info, 228, self.device.segment if opened else self.window if there else 0)
        return bytes(info)

    def send(self, data):
        if self.device.now < self.accepted or self.window == 0:
            raise BlockingIOError
        if self.upload:
            data = data[:self.window]
            self.window = 0 if self.stuck else self.device.segment
        self.sent.append(len(data))
        self.acked += len(data)
        return len(data)

    def close(self):
        self.closed = True


def talker_self_test(module):
    """talker-starvation against FakeRings: uploads that all move pass, also when each is accepted 1.9 s late; one that
    stands still longer fails, not accepted or without a window. A ring that offered less at one question, that another
    connection used, whose device does not count or whose offer may hide a frame passes nothing, but a standstill fails
    there too. The uploads come after the talker and are as many as the largest offer has frames. A line a failure."""
    failures = []
    for window, segment, frames in ((11584, 1448, 8), (10220, 1460, 7), (11424, 1428, 8), (14480, 1448, 10),
                                    (2896, 1448, 2), (2800, 1448, 2), (1000, 1448, 1), (65535, 1448, 15)):
        if (got := module.frames_of(window, segment, 15)) != frames:
            failures.append(f"talker-starvation: {window} octets in segments of {segment} are {got} frames, "
                            f"not {frames}")
    kept = module.time, module.devlib, module.tcp_socket
    args = argparse.Namespace(talker_seconds=6.0, connections=15)
    moved = "a talker, then 8 uploads for a ring of 8 frames: "
    for name, wanted, ending, fake in (
            ("all move", moved, "", {}),
            ("each accepted after 1.9 s", moved,
             "(not accepted then)", {"late": 1.9}),
            ("each accepted after 2.1 s", "8 of 8 uploads stood still",
             "(not accepted then)", {"late": 2.1}),
            ("no window for any", "8 of 8 uploads stood still",
             "(window then 0)", {"stuck": 8}),
            ("no window for the last", "1 of 8 uploads stood still",
             "(window then 0)", {"stuck": 1}),
            ("a window at the standstill's end", "8 of 8 uploads stood still", "(window then 0)",
             {"stuck": 8, "opens": 5.4}),
            ("a window all the time", "8 of 8 uploads stood still", "(window then 1448)",
             {"stuck": 8, "opens": 0.0, "late": 0.1}),
            ("half the ring at the second and third question", "8 of 8 uploads stood still", "(window then 0)",
             {"stuck": 8, "asked": 3, "parts": (1, 2, 2)}),
            ("half the ring at the first question",
             "skipped: not judged", "", {"asked": 3, "parts": (2, 1, 1)}),
            ("another connection that sends", "skipped: not judged",
             "", {"foreign": True, "uploads": 4}),
            ("a device without the counter",
             "skipped: not judged", "", {"counter": False}),
            ("no timestamps", "skipped: not judged",
             "", {"segment": 1460, "uploads": 7}),
            ("no timestamps and no window", "7 of 7 uploads stood still", "(window then 0)",
             {"segment": 1460, "uploads": 7, "stuck": 7}),
            ("more room than connections", "a talker, then 14 uploads for all the connections it takes: ", "",
             {"ring": 65535, "uploads": 14})):
        device = FakeRing(**fake)
        module.time, module.devlib, module.tcp_socket = device, device, device.tcp_socket
        try:
            ok, detail = module.test_talker_starvation("192.0.2.1", args)
        finally:
            module.time, module.devlib, module.tcp_socket = kept
        *asked, talker = device.opened[:device.asked]
        uploads = device.opened[device.asked:]
        kib = sum(c.acked for c in uploads) // 1024
        wrong = [what for right, what in (
            (ok == ("stood still" not in wanted) and detail.startswith(wanted) and detail.endswith(ending),
             f"wanted {wanted!r}"),
            (len(uploads) == device.uploads, f"{len(uploads)} uploads came"),
            (f"{kib} KiB in 6 s" in detail, f"{kib} KiB came"),
            (set(talker.sent) == {20} and 100 <= len(talker.sent) <= 121,
             f"no small talker: {sum(talker.sent)} octets"),
            (uploads and uploads[0].at - talker.at >=
             0.5, "the talker did not come first"),
            (not any(c.sent for c in asked) and all(
                c.closed for c in device.opened), "a connection left over"),
        ) if not right]
        if wrong:
            failures.append(
                f"talker-starvation, {name}: {'; '.join(wrong)}: {detail}")
    return failures


def self_test(module=None):
    """The echo scenarios against FakeEcho (client-bulk against FakeDevice): a right echo passes each, and a block
    echoed from one old period too early - 4096 (full-duplex), 8192 (lossy-link), 65536 (integrity, and a 16-bit
    offset in every one), and in the short ones the period of what they sent before, 251 bytes (tiny-writes), 4 x
    253 (mtu-boundaries), 256 rounds of 200 (client-bulk) - fails each, found where it is. `module`: the scenarios to
    test (default: these). Exit status 0, or 1 with a line a failure."""
    module = module or sys.modules[__name__]
    failures = []
    at, count = 70000, 1460          # a segment's worth, well past the first 64 KiB
    args = argparse.Namespace(host="127.0.0.1", duplex_bytes=160 * 1024, integrity_bytes=4 * 160 * 1024,
                              iface="lo", loss=0.0, client_rounds=300)
    kept = module.ECHO_PORT, module.NETEM_HELPER, module.CONTROL_PORT
    with tempfile.TemporaryDirectory(prefix="net_scenarios_") as directory:
        # lossy-link's helper, without the qdisc: "ready", then the impairment lasts until the pipe closes. The old one
        # took two arguments, and refuses three.
        helper, old_helper = pathlib.Path(
            directory) / "netem", pathlib.Path(directory) / "netem_old"
        for path, wanted in (helper, '"$*" = "lo 0.0 127.0.0.1"'), (old_helper, "$# = 2"):
            path.write_text(f"#!/bin/sh\n[ {wanted} ] || {{ echo \"usage: $0\" >&2; exit 2; }}\n"
                            "echo ready\ncat > /dev/null\n")
            path.chmod(0o755)
        module.NETEM_HELPER = str(helper)
        try:
            for name, scenario in (("full-duplex", module.test_full_duplex),
                                   ("integrity", module.test_transfer_integrity),
                                   ("lossy-link", module.test_lossy_link)):
                for stale in (0, 4096, 8192, 65536):
                    with FakeEcho(stale, at, count) as echo:
                        module.ECHO_PORT = echo.port
                        ok, detail = scenario("127.0.0.1", args)
                    if stale == 0 and not ok:
                        failures.append(
                            f"{name} against a right echo: {detail}")
                    elif stale and ok:
                        failures.append(f"{name} took a block echoed from {stale} bytes too early for right: "
                                        f"{detail}")
                    elif stale and str(at) not in detail:
                        failures.append(
                            f"{name}, a block from {stale} bytes too early at offset {at}: {detail}")
            # an impairment that did not last, or that is still there: the helper says so, and is heard
            helper.write_text(
                "#!/bin/sh\necho ready\ncat > /dev/null\necho FAILED to remove >&2\nexit 1\n")
            with FakeEcho(0, at, count) as echo:
                module.ECHO_PORT = echo.port
                ok, detail = module.test_lossy_link("127.0.0.1", args)
            if ok or "FAILED to remove" not in detail:
                failures.append(
                    f"lossy-link whose helper could not take the qdisc away: {ok}, {detail}")
            # not a run on the whole interface, and none that impairs nothing: one line instead
            module.NETEM_HELPER = str(old_helper)
            for what, host, wanted in (("an old helper", "127.0.0.1", "enable_netem_tests.sh' again"),
                                       ("an IPv6 device", "::1", "IPv4")):
                ok, detail = module.test_lossy_link(host, args)
                if not (ok and detail.startswith("skipped:") and wanted in detail and "\n" not in detail):
                    failures.append(
                        f"lossy-link with {what} is no skip that says why: {detail}")
            # the short echoes, against a block from the period of the payload each sent before (client-bulk's in
            # round 271: the first byte of round 270 is, by chance, also the one 51200 bytes before it)
            for name, scenario, stale, short_at, short_count in (
                    ("tiny-writes", module.test_tiny_writes, 251, 260, 40),
                    ("mtu-boundaries", module.test_mtu_boundaries, 4 * 253, 3000, 1000),
                    ("client-bulk", module.test_client_bulk, 256 * 200, 271 * 200, 200)):
                for wrong in (0, stale):
                    serving = FakeDevice if scenario is module.test_client_bulk else FakeEcho
                    with serving(wrong, short_at, short_count) as fake:
                        if serving is FakeDevice:
                            module.CONTROL_PORT = fake.port
                        else:
                            module.ECHO_PORT = fake.port
                        ok, detail = scenario("127.0.0.1", args)
                    if not wrong and not ok:
                        failures.append(
                            f"{name} against a right echo: {detail}")
                    elif wrong and ok:
                        failures.append(f"{name} took a block echoed from {wrong} bytes too early for right: "
                                        f"{detail}")
                    elif wrong and str(short_at) not in detail:
                        failures.append(f"{name}, a block from {wrong} bytes too early at offset {short_at}: "
                                        f"{detail}")
            # ...and mtu-boundaries, one connection after another, against an echo that hands each the bytes the one
            # before it sent: a buffer not cleared between two connections
            with FakeEcho(0, 1000, 200, crossed=True) as fake:
                module.ECHO_PORT = fake.port
                ok, detail = module.test_mtu_boundaries("127.0.0.1", args)
            if ok or "1000" not in detail:
                failures.append(
                    f"mtu-boundaries, the bytes of the connection before at offset 1000: {detail}")
        finally:
            module.ECHO_PORT, module.NETEM_HELPER, module.CONTROL_PORT = kept
    failures += talker_self_test(module)
    failures += pool_self_test(module)
    for line in failures:
        print(f"net_scenarios: {line}")
    print(f"net_scenarios: {'FAILED' if failures else 'ok'} (6 echo scenarios x a right echo and the stale blocks "
          "they could miss, talker-starvation x 14 rings, pool-saturation x 6 pools)")
    return 1 if failures else 0


SCENARIOS = [
    ("active-connect", test_active_connect, "the device opens a connection to us"),
    ("client-bulk", test_client_bulk, "traffic on the device's own connection"),
    ("client-refused", test_client_refused,
     "the device dials a port nobody serves"),
    ("client-peer-closes", test_client_peer_closes, "the server hangs up first"),
    ("client-abrupt-reset", test_client_abrupt_reset, "the server resets the device"),
    ("client-repeat", test_client_repeat, "the device dials out again and again"),
    ("client-while-busy", test_client_while_busy, "dialling out under full load"),
    ("arena-starvation", test_arena_starvation,
     "one peer that stops reading must not stall the rest"),
    ("talker-starvation", test_talker_starvation,
     "a small talker that came first must not stop the uploads"),
    ("idle-resume", test_idle_resume, "a long-idle connection still works"),
    ("full-duplex", test_full_duplex, "simultaneous send and receive"),
    ("pool-saturation", test_pool_saturation,
     "every slot busy, the admin port answers beside them"),
    ("slow-reader", test_slow_reader, "a peer that reads far too slowly"),
    ("integrity", test_transfer_integrity, "a large transfer, byte for byte"),
    ("half-close", test_half_close, "we stop sending, they keep replying"),
    ("rapid-open-close", test_rapid_open_close, "connection churn"),
    ("tiny-writes", test_tiny_writes, "hundreds of one-byte writes"),
    ("abrupt-reset", test_abrupt_reset, "clients that die mid-transfer"),
    ("mtu-boundaries", test_mtu_boundaries,
     "payloads either side of the segment size"),
    ("mixed-load", test_mixed_load, "every service at once"),
    ("lossy-link", test_lossy_link, "loss and reordering (needs tc)"),
]


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", nargs="?", default="192.168.1.186")
    ap.add_argument("-t", "--test", action="append", metavar="NAME",
                    help="run only the named scenario (repeatable)")
    ap.add_argument("--list", action="store_true",
                    help="list scenario names, then exit")
    ap.add_argument("--iface", default=None,
                    help="interface for the lossy-link scenario")
    ap.add_argument("--loss", type=float, default=5.0,
                    help="loss percentage for lossy-link (the helper takes 20 at most)")
    ap.add_argument("--idle-seconds", type=int, default=75,
                    help="how long idle-resume waits (keepalive idle time is 30s)")
    ap.add_argument("--duplex-bytes", type=int, default=512 * 1024)
    ap.add_argument("--integrity-bytes", type=int, default=4 * 1024 * 1024)
    ap.add_argument("--connections", type=int, default=15,
                    help="ordinary connections pool-saturation and talker-starvation fill the device with: one fewer "
                         "than the smallest pool here (16) has slots, the last is for a service port")
    ap.add_argument("--slow-seconds", type=int, default=20)
    ap.add_argument("--churn-cycles", type=int, default=100)
    ap.add_argument("--mixed-seconds", type=int, default=15)
    ap.add_argument("--client-rounds", type=int, default=40,
                    help="lockstep echo rounds on the device's own connection")
    ap.add_argument("--client-cycles", type=int, default=8,
                    help="how many times client-repeat dials out")
    ap.add_argument("--starve-connections", type=int, default=4,
                    help="unread connections used to hold the arena")
    ap.add_argument("--starve-floor", type=int, default=64 * 1024,
                    help="bytes a download must still deliver while the arena is held")
    ap.add_argument("--talker-seconds", type=float, default=6.0,
                    help="how long talker-starvation runs")
    ap.add_argument("--self-test", action="store_true",
                    help="no device: the echo scenarios against an echo on this machine that is right, and one that "
                         "echoes a block from an old period too early")
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    if args.list:
        for name, _fn, desc in SCENARIOS:
            log(f"  {name:<18} {desc}")
        return 0

    selected = SCENARIOS
    if args.test:
        known = {n for n, _f, _d in SCENARIOS}
        unknown = [t for t in args.test if t not in known]
        if unknown:
            log(red(
                f"unknown scenario(s): {', '.join(unknown)}  (see --list)"))
            return 2
        selected = [s for s in SCENARIOS if s[0] in set(args.test)]

    log(f"scenario suite against {args.host}")
    if not echo_roundtrip(args.host):
        log(red("device not answering before the suite started - aborting"))
        return 1

    results = []
    for name, fn, desc in selected:
        log(f"\n--- {name}: {desc}")
        try:
            ok, detail = fn(args.host, args)
        except Exception as e:                      # noqa: BLE001 - report, don't crash the run
            ok, detail = False, f"raised {type(e).__name__}: {e}"
        log(f"    {detail}")
        # Every scenario is followed by an ordinary exchange: surviving the
        # scenario is not the same as still working afterwards.
        healthy = echo_roundtrip(args.host)
        log(green("    still serving") if healthy else red(
            "    NOT SERVING AFTERWARDS"))
        results.append((name, ok and healthy, detail))

    log("\n=== SUMMARY")
    # Skipped != passed. `lossy-link` returns "skipped: ..." in three places
    # and --iface defaults to None, so on every default invocation the ONLY
    # test of congestion control, fast retransmit and reordering reported PASS
    # without running.
    failed = 0
    skipped = 0
    for name, ok, detail in results:
        is_skip = ok and detail.lstrip().lower().startswith("skipped")
        if is_skip:
            skipped += 1
            log(f"  [{yellow('SKIP')}] {name:<18} {detail}")
        elif ok:
            log(f"  [{green('PASS')}] {name:<18} {detail}")
        else:
            failed += 1
            log(f"  [{red('FAIL')}] {name:<18} {detail}")
    passed = len(results) - failed - skipped
    log(f"  --> {passed}/{len(results)} passed"
        + (yellow(f", {skipped} SKIPPED (coverage lost)") if skipped else "")
        + (red(f", {failed} failed") if failed else ""))
    return 1 if (failed or skipped) else 0


if __name__ == "__main__":
    sys.exit(main())
