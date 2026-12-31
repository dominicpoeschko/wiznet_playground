"""The device's admin port and portal HTTP, in one place.

WHY THIS EXISTS

`def admin(...)` was written EIGHT times in this directory, and the copies had
drifted into four genuinely different functions:

  * `net_mode_cycle` did a single `recv(256)` and never looked for the `end`
    sentinel at all - fine for the one-line replies it happens to send, and
    silently truncating for anything longer.
  * THREE error contracts, not two, and the third was easy to miss - it cost a
    wrong first attempt at this module. Five suites returned None on any
    OSError. `net_faults` let everything out. `net_dhcp_server` looks like
    net_faults until you notice the `except OSError: pass` INSIDE its read
    loop: a connect failure raises there, but a read timeout returns whatever
    arrived. Collapsing that third case into "raises" turned a partial reply
    into a TimeoutError and broke a suite that had never run before.
  * Three different termination tests: `endswith(b"end")` after an rstrip,
    `b"end\\n" in buf`, and `b"\\nend\\n" in buf or endswith(b"end\\n")`.
  * Timeouts of 6, 8 and 15 seconds.

None of that was deliberate, and the differences are the kind that produce a
suite which hangs, or truncates a reply, on a device that is merely slow.

WHAT IS CANONICAL HERE

Read until the sentinel, and accept every spelling of it the old copies did -
the union, so no caller loses a reply it used to get. The sentinel matters: the
device streams its answer across several service passes, so a short read is not
a short reply, it is an early read. That is why `recv(256)` was wrong even
though it worked.

Both error styles stay available, because both have a legitimate caller: a
suite whose whole job is to notice silence wants None, and one that treats
silence as a bug in the harness wants the exception.
"""

import os
import re
import socket
import subprocess
import sys
import tempfile
import time

ADMIN_PORT = 8083
HTTP_PORT = 80

# The build tree the image under test came from. Its CMakeCache.txt holds the -D settings that never enter the source
# (the admin token); devcheck.sh passes its own tree as $WIZNET_BUILD_DIR, a hand run reads <repo>/build. The radio's
# networks are no build setting: they are stored on the board (scripts/wifi_settings.py, --wifi-credentials).
BUILD_DIR = os.environ.get("WIZNET_BUILD_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "build")


def build_setting(name):
    """$name when it is set (empty included), else -D<name> from BUILD_DIR's CMakeCache.txt, else "".

    Without the cache fallback a suite started by devcheck had no AP passphrase at all (2026-11-24: the credentials
    left the scripts for the cache, nothing passed them on, and net_ap.py switched the radio onto an access point
    this host could not join - every later suite found no device)."""
    value = os.environ.get(name)
    if value is not None:
        return value
    try:
        with open(os.path.join(BUILD_DIR, "CMakeCache.txt"), encoding="utf-8", errors="replace") as cache:
            for line in cache:
                key, sep, rest = line.partition("=")
                if sep and key.split(":", 1)[0] == name:
                    return rest.rstrip("\n")
    except OSError:
        pass
    return ""


# The admin port's token: the firmware's -DWIZNET_ADMIN_TOKEN ($WIZNET_ADMIN_TOKEN or the build tree's). Sent as the
# first line of every session when set; a session without it is reset by a device that has one (admin_token_failures).
ADMIN_TOKEN = build_setting("WIZNET_ADMIN_TOKEN")


def admin_request(command):
    """The bytes of one admin session: the token line when one is set, then the command."""
    head = ADMIN_TOKEN + "\n" if ADMIN_TOKEN else ""
    return (head + command + "\n").encode()


def _http_once(host, method, path, body, timeout, port):
    payload = (body or "").encode()
    head = f"{method} {path} HTTP/1.1\r\nHost: {host}\r\n"
    if body is not None:
        head += ("Content-Type: application/x-www-form-urlencoded\r\n"
                 f"Content-Length: {len(payload)}\r\n")
    head += "Connection: close\r\n\r\n"
    try:
        with socket.create_connection((host, port), timeout) as s:
            s.sendall(head.encode() + payload)
            s.settimeout(timeout)
            chunks = []
            while True:
                data = s.recv(4096)
                if not data:
                    break
                chunks.append(data)
    except OSError as e:
        print(f"      ({e})")
        return None
    raw = b"".join(chunks)
    if b"\r\n\r\n" not in raw:
        return None
    head_bytes, _, body_bytes = raw.partition(b"\r\n\r\n")
    lines = head_bytes.decode(errors="replace").split("\r\n")
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return lines[0], headers, body_bytes.decode(errors="replace")


def http_request(host, method, path, body=None, timeout=8, attempts=2, port=HTTP_PORT):
    """One HTTP request on a fresh connection. Returns (status, headers, body) or None.

    Deliberately hand-rolled rather than urllib: the point is to see exactly
    what the device puts on the wire, including the status line of a redirect
    that urllib would follow and the CRLFs it would normalise away.

    Retried once, and the reason is worth stating so nobody removes it as
    superstition. The device has sixteen TCP connection slots shared by every
    service, a closed connection holds its slot until it has finished closing,
    and an arriving request that finds none is refused - correctly. That is a
    real condition, not a portal fault, so one retry distinguishes "the pool
    was momentarily full" from "the HTTP server is broken", and a retry that
    is needed is REPORTED rather than hidden.

    This used to live only in net_portal.py. net_ap.py's one-shot copy is how
    a full sanitize-image run stranded the board in AP mode on 2026-08-31: the
    POST that switches the device back to its own network found the pool busy,
    was never retried, and every suite after it timed out against an address
    the device no longer had. The switch-back POST is a teardown as well as a
    test, which makes an unretried refusal expensive out of all proportion.
    """
    for attempt in range(attempts):
        got = _http_once(host, method, path, body, timeout, port)
        if got is not None:
            if attempt:
                print("      (retried after no response: pool was busy)")
            return got
        time.sleep(1.5)
    return None


class ReplyCut(OSError):
    """The device's reply did not fit its reply buffer: it ends in `truncated`, and what was cut is not there."""


def reply_complete(buf):
    """Whether `buf` is a whole reply: its last LINE is the server's `end`.

    Not "it ends in the letters end". A reply arrives in segments, and a segment stops wherever it stops - after
    `net.udp_send` of `net.udp_send_refused`, on the day the counter table had grown enough to put that name on a
    segment boundary. The test here used to be the union of what eight copies did, `endswith(b"end")` after a
    strip among them: the reader took those three letters for the sentinel and handed back 105 of 157 counters,
    once in sixteen runs.
    """
    return buf == b"end\n" or buf.endswith(b"\nend\n")


def _read_reply(sock, timeout, partial_on_timeout):
    sock.settimeout(timeout)
    buf = b""
    try:
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
            if reply_complete(buf):
                break
    except OSError:
        # A read that timed out with bytes already in hand is a judgement call,
        # and the two callers that raise made it differently. Neither is wrong:
        # a suite reading a counter wants the partial line it got, and one
        # arming a fault wants to know the device stopped talking.
        if not partial_on_timeout:
            raise
    text = buf.decode(errors="replace")
    # A reply the server could not hold ends in "truncated\nend\n" (LineCommandServer): every line behind the cut
    # is missing, and a suite that looks a counter up in it reads "not there" as zero. Never a result - the
    # counter table did outgrow the buffer once, and nothing here said so.
    if text.endswith("truncated\nend\n"):
        raise ReplyCut(
            f"the device cut its reply after {len(text)} bytes: its reply buffer is too small for it")
    return text


def admin_strict(host, command, timeout=8.0, port=ADMIN_PORT, partial_on_timeout=False):
    """One admin command, the whole reply. Raises OSError if the device is silent.

    For callers that treat an unreachable device as a harness failure rather
    than as a result to report.

    `partial_on_timeout` keeps a connect failure fatal while letting a read
    that ran out of time return what it already had - the contract
    `net_dhcp_server` has always had.
    """
    with socket.create_connection((host, port), timeout) as sock:
        sock.sendall(admin_request(command))
        return _read_reply(sock, timeout, partial_on_timeout)


def admin(host, command, timeout=8.0, port=ADMIN_PORT):
    """One admin command, the whole reply, or None if the device did not answer.

    The default, because most suites here check for None and report the silence
    as the finding it usually is.
    """
    try:
        return admin_strict(host, command, timeout, port)
    except ReplyCut as error:
        print(f"admin {command!r}: {error}", flush=True)
        return None
    except OSError:
        return None


def parse(text):
    """`<name> <value>` per line into a dict; `end` and blanks ignored.

    Also duplicated across the suites, and for the same reason.
    """
    out = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line == "end":
            continue
        parts = line.split(None, 1)
        out[parts[0]] = parts[1] if len(parts) > 1 else ""
    return out


# ---- What left the host --------------------------------------------------------------------------------------------
# A datagram send() accepted has not left the host yet: the interface's queueing discipline can still drop it, and UDP
# does not say so. The fq qdisc (the host's default with BBR) keeps at most flow_limit packets (100) of one flow and
# drops the rest (Linux v6.12 net/sched/sch_fq.c fq_enqueue: `f->qlen >= q->flow_plimit` -> qdisc_drop); ip_send_skb
# turns that into -ENOBUFS (net/ipv4/ip_output.c, net_xmit_errno) and udp_send_skb returns 0 for it unless the socket
# set IP_RECVERR (net/ipv4/udp.c). An unpaced blast "sent" counted from send() blamed those drops on the device.
# The interface's tx_packets counts what the driver took (after the qdisc), so the offered load is the smaller of
# what was sent and that counter's delta; other traffic on the interface during the window makes it an upper bound.

# The reader's network namespace, unlike /sys/class/net (that of the mount).
PROC_NET_DEV = "/proc/net/dev"


def route_device(host, route_output=None):
    """The interface `ip route get <host>` names, or None. A %zone (fe80::1%eth0) is the interface itself."""
    if "%" in host:
        return host.split("%", 1)[1] or None
    if route_output is None:
        try:
            route_output = subprocess.run(["ip", "-6" if ":" in host else "-4", "route", "get", host],
                                          capture_output=True, text=True, timeout=5.0, check=False).stdout
        except (OSError, subprocess.SubprocessError):
            return None
    words = route_output.split()
    return words[words.index("dev") + 1] if "dev" in words[:-1] else None


def tx_packets(device, proc_net_dev=PROC_NET_DEV):
    """The device's tx_packets from /proc/net/dev (its tenth number), or None."""
    try:
        with open(proc_net_dev, encoding="ascii") as f:
            for line in f:
                name, sep, numbers = line.partition(":")
                if sep and name.strip() == device:
                    fields = numbers.split()
                    return int(fields[9]) if len(fields) > 9 else None
    except (OSError, ValueError):
        return None
    return None


class HostTx:
    """The interface toward `host`, read before a send loop; `offered(sent)` after it.

    offered(sent) is (offered, held): offered = min(sent, tx_packets delta), held = sent - offered, the datagrams that
    never left the host. Without a readable counter (no route, no such interface) it is (sent, None). Only for
    one-frame datagrams. A datagram still queued (in the qdisc, in the driver's ring: tx_packets counts it when the
    driver is done with it) has not left yet but will, so offered() first waits until the counter has stood still for
    `quiet` seconds (at most `longest`): read at once after an unpaced blast, the queue's frames counted as held."""

    def __init__(self, host, proc_net_dev=PROC_NET_DEV, device=None, quiet=0.2, longest=3.0):
        self.proc_net_dev = proc_net_dev
        self.device = device or route_device(host)
        self.quiet, self.longest = quiet, longest
        self.start = None
        if self.device:
            self.start = tx_packets(self.device, proc_net_dev)

    def settled(self):
        """tx_packets once it stopped rising (the queue drained), or None."""
        now = tx_packets(self.device, self.proc_net_dev)
        give_up = time.monotonic() + self.longest
        while now is not None and time.monotonic() < give_up:
            time.sleep(self.quiet)
            later = tx_packets(self.device, self.proc_net_dev)
            if later == now:
                break
            now = later
        return now

    def offered(self, sent):
        if self.start is None:
            return sent, None
        now = self.settled()
        if now is None:
            return sent, None
        left = min(sent, max(0, now - self.start))
        return left, sent - left

    def held_note(self, held):
        """The line a run prints when the host dropped datagrams itself, or "" when it did not."""
        if not held:
            return ""
        return (f"{held} datagram(s) never left the host ({self.device}'s tx_packets): its qdisc dropped them "
                f"(`tc -s qdisc show dev {self.device}`), not the device - pace with --rate")


def _fq_netns_check():
    """Run inside `unshare -rn`: a dummy interface under fq with flow_limit 10 and a 100 kbit/s ceiling, 500 datagrams
    sent unpaced. fq drops most of them silently; HostTx has to count those as held, not offered. 0 = as expected."""
    commands = [["ip", "link", "add", "d0", "type", "dummy"], ["ip", "link", "set", "d0", "up"],
                ["ip", "addr", "add", "192.0.2.1/24", "dev", "d0"],
                ["tc", "qdisc", "replace", "dev", "d0", "root", "fq", "maxrate", "100kbit", "flow_limit", "10"]]
    for command in commands:
        if subprocess.run(command, capture_output=True, check=False).returncode != 0:
            print(f"devlib: netns setup failed at {' '.join(command)}")
            return 2
    window = HostTx("192.0.2.9")
    sent = 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for _ in range(500):
            s.sendto(bytes(1000), ("192.0.2.9", 9))
            sent += 1
    offered, held = window.offered(sent)
    # The qdisc's own count of what it dropped: held has to be exactly that. fq still holds flow_limit (10) frames
    # when the loop ends and lets one out every 80 ms (100 kbit/s); those left, they were not held.
    stats = subprocess.run(["tc", "-s", "qdisc", "show", "dev", "d0"], capture_output=True, text=True,
                           check=False).stdout
    # "Sent 11000 bytes 11 pkt (dropped 489, overlimits 0 ..."
    found = re.search(r"\(dropped (\d+),", stats)
    dropped = int(found.group(1)) if found else None
    print(f"devlib: fq netns: device {window.device}, sent {sent}, offered {offered}, held {held}, "
          f"fq dropped {dropped}")
    return 0 if window.device == "d0" and held is not None and held == dropped and offered + held == sent else 1


def _host_tx_self_test(expect):
    """HostTx against made-up counters, the routing table's words, loopback and (where a user namespace may be made)
    a real fq drop."""
    handle, proc_path = tempfile.mkstemp(suffix=".dev")
    os.close(handle)

    def counters(tx):
        with open(proc_path, "w", encoding="ascii") as f:
            f.write("Inter-|   Receive                            |  Transmit\n"
                    " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop\n"
                    "    lo:  100  2    0    0    0     0          0         0      100   2    0    0    0     0\n"
                    f"  eth9: 5000 40    0    0    0     0          0         0  9000000 {tx}    0    0    0     0\n")

    try:
        counters(1000)
        window = HostTx("192.0.2.5", proc_net_dev=proc_path,
                        device="eth9", quiet=0.01)
        expect("tx_packets is the tenth number", window.start, 1000)
        counters(1100)
        offered = window.offered
        expect("all of a 100-datagram burst left", offered(100), (100, 0))
        expect("other frames on the interface do not make more offered "
               "than sent", offered(90), (90, 0))
        expect("a qdisc that dropped 400 of 500: 100 offered, 400 held",
               offered(500), (100, 400))
        expect("the note names the qdisc",
               "tc -s qdisc show dev eth9" in window.held_note(400), True)
        expect("no note when nothing was held", window.held_note(0), "")
        expect("an interface the counters lack: sent", HostTx("192.0.2.5", proc_path, "eth7", 0.01).offered(50),
               (50, None))
        counters(900)
        expect("a counter that went back (interface re-created) offers "
               "nothing", window.offered(10), (0, 10))
    finally:
        os.unlink(proc_path)
    expect("ip route get, IPv4", route_device("192.0.2.5", "192.0.2.5 dev eth3 src 192.0.2.1 uid 1000 \n"
                                              "    cache \n"), "eth3")
    expect("ip route get, IPv6 via a router",
           route_device("2001:db8::5", "2001:db8::5 from :: via fe80::1 dev eth4 proto ra src 2001:db8::2 "
                                       "metric 600 pref medium\n"), "eth4")
    expect("a link-local address's zone", route_device("fe80::5%usb1"), "usb1")
    unreachable = "RTNETLINK answers: Network is unreachable\n"
    expect("no route", route_device("192.0.2.5", unreachable), None)
    expect("`dev` as the last word", route_device("192.0.2.5", "dev"), None)
    # Loopback (noqueue): every datagram leaves.
    window = HostTx("127.0.0.1")
    if window.device is None:
        print("devlib: no `ip` here - the loopback and fq checks are left out")
        return
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sink, \
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        sink.bind(("127.0.0.1", 0))
        for _ in range(300):
            s.sendto(b"x", sink.getsockname())
    expect("loopback: the route's interface", window.device, "lo")
    expect("loopback: 300 sent, 300 offered", window.offered(300), (300, 0))
    try:
        child = subprocess.run(["unshare", "-rn", sys.executable, "-B", os.path.abspath(__file__), "--fq-netns-check"],
                               capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"devlib: no user namespace ({error}) - "
              "the fq drop check is left out")
        return
    if "netns setup failed" in child.stdout or (child.returncode != 0 and not child.stdout):
        print(f"devlib: no user network namespace with fq here - the fq drop check is left out "
              f"({(child.stdout + child.stderr).strip()[:120]})")
        return
    print(child.stdout.strip())
    expect("fq dropping silently: held, not offered", child.returncode, 0)


def self_test():
    """The reply reader against replies cut into segments at awkward places."""
    failures = []

    class Segments:
        """A socket that hands out the given segments and then is silent."""

        def __init__(self, segments):
            self.segments = list(segments)

        def settimeout(self, _):
            pass

        def recv(self, _):
            if not self.segments:
                raise socket.timeout("silent")
            return self.segments.pop(0)

    def read(segments, partial=False):
        try:
            return _read_reply(Segments(segments), 1.0, partial)
        except ReplyCut:
            return "ReplyCut"
        except OSError:
            return "OSError"

    def expect(what, got, wanted):
        if got != wanted:
            failures.append(f"{what}: {got!r}, expected {wanted!r}")

    whole = "net.a 1\nnet.udp_send_refused 2\nnet.b 3\nend\n"
    expect("one segment", read([whole.encode()]), whole)
    expect("a segment that stops after `send` inside a name",
           read([b"net.a 1\nnet.udp_send", b"_refused 2\nnet.b 3\nend\n"]), whole)
    expect("a segment that stops after a line ending in `end`",
           read([b"state pend\n", b"more 1\nend\n"]), "state pend\nmore 1\nend\n")
    expect("a segment that stops after a line ending in ` end`",
           read([b"at the end\n", b"more 1\nend\n"]), "at the end\nmore 1\nend\n")
    expect("the sentinel alone", read([b"end\n"]), "end\n")
    expect("the sentinel in a segment of its own",
           read([b"a 1\n", b"end\n"]), "a 1\nend\n")
    expect("a reply the server cut", read(
        [b"a 1\ntruncated\nend\n"]), "ReplyCut")
    expect("silence after half a reply raises", read([b"a 1\n"]), "OSError")
    expect("... or returns what came, for the caller that asks for that",
           read([b"a 1\n"], partial=True), "a 1\n")
    _host_tx_self_test(expect)
    for line in failures:
        print(f"devlib: {line}")
    print(f"devlib: {'FAILED' if failures else 'ok'} (self-test)")
    return 1 if failures else 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--fq-netns-check"]:
        sys.exit(_fq_netns_check())
    sys.exit(self_test())
