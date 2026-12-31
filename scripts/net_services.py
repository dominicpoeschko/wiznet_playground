#!/usr/bin/env python3
"""Check every service the device runs - not just the ones that answer on a socket.

This suite exists because of a failure the other suites could not see. slook
stopped starting on the wired board (its UDP socket budget was one short of what
the firmware binds) and nothing noticed: TCP, UDP, ICMP and ARP all kept working
perfectly while name resolution, time and service discovery were simply absent.
Every service in here is checked from BOTH sides where that is possible - what
the device says about itself, and what the host can observe independently.

    ./scripts/net_services.py 192.168.1.237
    ./scripts/net_services.py 192.168.1.237 --iface enp0s31f6      # for PTP
    ./scripts/net_services.py 192.168.1.237 --skip ptp

| Service | Device side (`services` / `slook` on 8083) | Host side |
|---|---|---|
| mDNS  | mdns_started, mdns_conflict         | query <hostname>.local, compare the address |
| mDNS querier | `services mdns`: mdns_query<slot>_* | a name of the link's avahi (or our own responder) looked up |
| DNS   | dns_started, dns_server, dns_resolved | the device resolved a real name off the LAN |
| SNTP  | sntp_stratum, sntp_unix_s           | compare against this host's clock |
| PTP   | ptp_started, ptp_synced, offset      | ptp_master.py provides a master with a KNOWN offset |
| slook | slook_started/announced/found        | tools/slook_query: ask it, and make it ask us |
"""

from devlib import ADMIN_PORT, admin, parse
import argparse
import contextlib
import io
import ipaddress
import json
import os
import re
import select
import socket
import struct
import subprocess
import sys
import threading
import time
import types
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import mdns_query  # noqa: E402  (same directory)
import net_metrics  # noqa: E402
from test_servers import DnsServer, SntpServer  # noqa: E402

# The admin port lives in devlib: this file used to carry its own copy of
# `admin()`, and the eight copies had drifted apart in ways that mattered.
# See devlib.py.
GREEN, RED, YELLOW, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[0m"

results = []


def skip_line(name):
    """What the suite says of a case --skip left out (hostcheck.sh's self-test reads it from here)."""
    return f"    [{YELLOW}SKIP{RESET}] {name:<22} left out (--skip)"


def record(name, ok, detail=""):
    results.append((name, ok, detail))
    tag = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
    print(f"    [{tag}] {name:<22} {detail}")
    return ok


DIAG_PORT = 8084


def http_get(host, path, timeout=8, port=DIAG_PORT):
    """One GET, one reply. Returns (status_line, headers, body) or None.

    Written on a raw socket rather than with urllib on purpose: the point of
    these checks is partly that the device speaks HTTP correctly, and a library
    that repairs a malformed reply on the way past would hide exactly the
    mistakes worth catching - a bare LF where CRLF belongs, most of all.
    """
    try:
        with socket.create_connection((host, port), timeout) as s:
            s.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\n"
                      f"Connection: close\r\n\r\n".encode())
            s.settimeout(timeout)
            chunks = []
            while True:
                data = s.recv(4096)
                if not data:
                    break
                chunks.append(data)
            raw = b"".join(chunks)
    except OSError:
        return None
    head, _, body = raw.partition(b"\r\n\r\n")
    if not _:
        return None
    lines = head.decode(errors="replace").split("\r\n")
    headers = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            headers[name.strip().lower()] = value.strip()
    return lines[0], headers, body.decode(errors="replace")


def check_diagnostics(host):
    """The page exists, and - the point of it - cannot have drifted from `metrics`.

    The last check is the one that matters. `DiagnosticsPage` serves counters by
    calling the same `NetMetrics::write` the admin command calls, so the two
    replies must be identical; if they ever are not, someone has grown a second
    counter list, which is the exact failure the header of NetMetrics.hpp exists
    to prevent.
    """
    where = parse(admin(host, "diag") or "")
    if not where:
        record("diag-command", False,
               "no `diag` on the admin port (firmware without the page?)")
        return
    port = int(where.get("port", DIAG_PORT))
    record("diag-command", True, f"page on port {port}")

    page = http_get(host, "/", port=port)
    if page is None:
        record("diag-page", False, f"no answer on {port}")
        return
    status, headers, body = page
    record("diag-page",
           "200" in status and "text/html" in headers.get("content-type", ""),
           f"{status}, {len(body)} bytes")
    # The framing, not the content: a bare LF is tolerated by curl and by every
    # browser, and is still wrong.
    record("diag-framing",
           headers.get("content-length", "") == str(len(body.encode())),
           f"content-length {headers.get('content-length')} vs {len(body.encode())} bytes")

    served = http_get(host, "/metrics", port=port)
    if served is None:
        record("diag-metrics", False, "no answer")
        return
    _, _, http_body = served
    from_admin = admin(host, "metrics") or ""
    # Counters MOVE between the two fetches - frames_received will not match, and
    # should not. Compare the shape: the same names in the same order.
    names_http = [ln.split()[0] for ln in http_body.splitlines()
                  if ln.strip() and ln.strip() != "end"]
    names_admin = [ln.split()[0] for ln in from_admin.splitlines()
                   if ln.strip() and ln.strip() != "end"]
    record("diag-metrics", bool(names_http) and names_http == names_admin,
           f"{len(names_http)} counters, identical to `metrics`"
           if names_http == names_admin
           else f"DRIFTED: http has {len(names_http)}, admin has {len(names_admin)}")
    record("diag-sentinel", http_body.rstrip().endswith("end"),
           "the reply carries its sentinel")

    faults = http_get(host, "/faults", port=port)
    if faults is None:
        record("diag-faults", False, "no answer")
    else:
        _, _, doc_body = faults
        documented = {ln.split("\t")[0]
                      for ln in doc_body.splitlines() if "\t" in ln}
        health = {n.partition(".")[2] for n in names_http if n.startswith(
            ("drv.", "board."))}
        record("diag-faults", bool(health) and health <= documented,
               f"{len(documented)} documented, covering all {len(health)} drv. and board. counters"
               if health <= documented
               else f"undocumented: {sorted(health - documented)}")

    missing = http_get(host, "/nope", port=port)
    record("diag-404", missing is not None and "404" in missing[0],
           missing[0] if missing else "no answer")


# --------------------------------------------------------------------------
# slook host speaker (tools/slook_query.cpp), built on demand.
# --------------------------------------------------------------------------

def slook_tool(quiet=False):
    binary = os.path.join(REPO, "build", "slook_query")
    source = os.path.join(REPO, "tools", "slook_query.cpp")
    deps = os.path.join(REPO, "build", "_deps")
    # Found the way CMakeLists.txt finds it: $SLOOK_ROOT, else the sibling checkout. A fixed
    # ~/repos/slook broke this check when the checkouts moved (2026-11-03).
    slook = os.environ.get("SLOOK_ROOT") or os.path.join(
        os.path.dirname(REPO), "slook")
    # aglio beside slook, else the copy the firmware's tree fetched: slook takes the project's
    aglio = os.path.join(os.path.dirname(slook), "aglio")
    if not os.path.isdir(aglio):
        aglio = os.path.join(deps, "aglio-src")
    includes = [
        os.path.join(slook, "src"),
        os.path.join(aglio, "src"),
        os.path.join(deps, "glaze-src", "include"),
        os.path.join(deps, "enchantum-src", "include"),
    ]
    # Older than any header it may include, it is built again: slook is nearly all headers, and an old tool goes on
    # with the old ones, or hides that the tool no longer compiles.
    headers = [os.path.join(place, name)
               for folder in includes for place, _, names in os.walk(folder) for name in names]
    if os.path.exists(binary) and os.path.getmtime(binary) > max(map(os.path.getmtime, [source, *headers])):
        return binary
    cmd = [os.environ.get("CXX", "clang++"), "-std=c++23", "-O1", "-o", binary, source,
           *(word for folder in includes for word in ("-I", folder)), "-lpthread"]
    if not quiet:
        print("    building tools/slook_query.cpp ...")
    done = subprocess.run(cmd, capture_output=True, text=True)
    if done.returncode != 0:
        print(done.stderr[-2000:], file=sys.stderr)
        return None
    return binary


# --------------------------------------------------------------------------
# watching the wire
#
# A device that says it resolved a name proves nothing: the report is written by
# the same firmware under test. So for every service that talks to something
# off-board, the suite captures the exchange and counts the packets. dumpcap
# needs no root here (setcap on the binary), and tshark reads back what it
# recorded.
# --------------------------------------------------------------------------

class Capture:
    """Record packets matching `filter_` while the body runs."""

    def __init__(self, iface, filter_, name):
        self.iface, self.filter, self.name = iface, filter_, name
        self.path = f"/tmp/net_services_{name}_{os.getpid()}.pcap"
        self.proc = None

    def __enter__(self):
        self.proc = subprocess.Popen(
            ["dumpcap", "-i", self.iface, "-f", self.filter, "-w", self.path, "-q"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # dumpcap needs a moment before it is actually capturing
        time.sleep(1.0)
        return self

    def __exit__(self, *exc):
        time.sleep(0.5)
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        return False

    def packets(self, display_filter=""):
        """The captured packets as tshark summary lines."""
        cmd = ["tshark", "-r", self.path, "-T",
               "fields", "-e", "ip.src", "-e", "ip.dst"]
        if display_filter:
            cmd += ["-Y", display_filter]
        done = subprocess.run(cmd, capture_output=True, text=True)
        return [l.split("\t") for l in done.stdout.splitlines() if l.strip()]

    def cleanup(self):
        try:
            os.unlink(self.path)
        except OSError:
            pass


def resolver_query(server, name, timeout=3):
    """Ask `server` for A records of `name` ourselves - the independent answer."""
    request = mdns_query.build(name, unicast=False)
    # mdns_query builds an mDNS query (id 0); a unicast resolver wants a normal
    # one, which is the same wire format with a random id and RD set.
    request = b"\x12\x34\x01\x00" + request[4:]
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(request, (server, 53))
        data, _ = s.recvfrom(2048)
    except OSError:
        return set()
    finally:
        s.close()
    answer = mdns_query.parse_a(data, name)
    return {answer["addr"]} if answer else set()


# --------------------------------------------------------------------------
# the checks
# --------------------------------------------------------------------------

def check_mdns(host, state, iface_ip):
    record("mdns/device", state.get("mdns_started") == "1",
           "responder started" if state.get("mdns_started") == "1" else "NOT started")
    record("mdns/conflict", state.get("mdns_conflict") == "0",
           "no other host claims the name")

    hostname = parse(admin(host, "status") or "").get("hostname")
    if not hostname:
        return record("mdns/host", False, "device did not report a hostname")
    # Bounded retries, same rule as the abrupt-reset echo probe and the fault
    # arming: a single immediate probe races the medium - one mDNS query is
    # ONE multicast frame each way, and on the radio one lost frame failed a
    # whole otherwise-green run. Three tries is well under anything a real
    # resolver would do (RFC 6762 queriers reissue for seconds); a responder
    # that is genuinely deaf still fails all three.
    answer = None
    for _attempt in range(3):
        answer = mdns_query.query(hostname, iface_ip=iface_ip)
        if answer:
            break
        time.sleep(1.0)
    if not answer:
        # mdns_query now refuses an answer whose transaction id does not echo
        # the query's, as every real resolver does. A responder that answers
        # with id 0 therefore shows up here as "did not answer", which is
        # what it looks like from a stock resolver too.
        return record("mdns/host", False,
                      f"{hostname}.local did not answer a legacy query (3 tries; "
                      "an id-0 / cache-flush answer is not an answer to a legacy query)")
    addr = answer.get("addr")
    record("mdns/legacy-form", answer.get("legacy_ok", False),
           f"legacy answer: ttl={answer.get('ttl')} cache_flush={answer.get('cache_flush')} "
           "(RFC 6762 section 6.7 wants ttl<=10, no cache-flush)")
    return record("mdns/host", addr == host, f"{hostname}.local -> {addr}")


def host_address_for(host):
    """The address of this machine on the link the device is on."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 9))
        return s.getsockname()[0]
    finally:
        s.close()


class PeerNames:
    """Names another host on the link holds, for the device to look up: avahi's where an avahi-daemon answers on
    this machine's system bus (`avahi-publish -a -R`, one process a name; in hostcheck.sh's namespace that is the
    namespace's own avahi, ns_avahi.sh), else a responder of this script's own (mdns_query.Responder). `kind` says
    which; `host_name` is avahi's own name (its host name, for the address of its interface), None for ours.

    `own` (--own-responder) takes ours even where avahi answers: avahi-publish is not started at all - the path a
    machine without avahi takes, tried on one that has it, and never a name published on whatever network this
    machine's own avahi serves. `responder` is the class of ours (a stand-in in the self-test)."""

    def __init__(self, names, iface_ip, own=False, responder=None):
        self.names, self.iface_ip, self.own = names, iface_ip, own
        self.responder = responder or mdns_query.Responder
        self.kind, self.host_name = None, None
        self._publishers, self._responder = [], None

    def _publish(self, name, address):
        try:
            proc = subprocess.Popen(["avahi-publish", "-a", "-R", name, address],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        except OSError:
            return False
        self._publishers.append(proc)
        # avahi probes the name first (RFC 6762 section 8.1): "Established under name" once it holds it; a
        # daemon that is not there says so at once.
        ready, _, _ = select.select([proc.stdout], [], [], 15)
        return bool(ready) and "Established" in proc.stdout.readline()

    def __enter__(self):
        if not self.own and all(self._publish(name, address) for name, address in self.names.items()):
            self.kind = "avahi"
            try:
                got = subprocess.run(["dbus-send", "--system", "--print-reply", "--reply-timeout=5000",
                                      "--dest=org.freedesktop.Avahi", "/",
                                      "org.freedesktop.Avahi.Server.GetHostNameFqdn"],
                                     capture_output=True, text=True).stdout
            except OSError:
                # no dbus-send: avahi's own name is not asked for (mdns-lookup/avahi-host)
                got = ""
            found = re.search(r'string "([^"]+)"', got)
            self.host_name = found.group(1) if found else None
            return self
        self._stop_publishers()
        self._responder = self.responder(self.names, self.iface_ip).__enter__()
        self.kind = "own responder"
        return self

    def _stop_publishers(self):
        for proc in self._publishers:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        self._publishers = []

    def __exit__(self, *exc):
        self._stop_publishers()
        if self._responder:
            self._responder.__exit__(*exc)
        return False


def first_line(reply):
    """The first line of an admin reply (the server ends each with "end")."""
    return (reply or "").strip().split("\n", 1)[0]


def mdns_slot(live, name):
    """(status, address) of the lookup of `name` in a `services` reply - each querier slot reports as
    mdns_query<slot>_name/_status/_addr - or (None, None) where no slot has it."""
    for key, value in live.items():
        slot = re.fullmatch(r"mdns_query(\d+)_name", key)
        if slot and value == name:
            return live.get(f"mdns_query{slot.group(1)}_status"), live.get(f"mdns_query{slot.group(1)}_addr")
    return None, None


def mdns_wait(host, name, seconds):
    """`services` until the lookup of `name` has ended: (status, address, the reply it ended in) - the status the
    DnsStatus number (2 resolved, 7 timed out), None while it never ended."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        time.sleep(0.3)
        live = parse(admin(host, "services") or "")
        status, address = mdns_slot(live, name)
        if status not in (None, "1"):
            return status, address, live
    return None, None, {}


def mdns_lookup(host, name, v6, seconds):
    """`services mdns NAME [6]`, then mdns_wait: (reply, status, address, the `services` reply it ended in)."""
    reply = first_line(
        admin(host, f"services mdns {name}{' 6' if v6 else ''}"))
    if reply != "resolving":
        return reply, None, None, {}
    return (reply, *mdns_wait(host, name, seconds))


def same_address(text, expected):
    try:
        return ipaddress.ip_address(text) == ipaddress.ip_address(expected)
    except ValueError:
        return False


def check_mdns_lookup(host, iface, seconds, own_responder=False):
    """The device as an mDNS querier (`services mdns`, Mdns.hpp's MdnsQuerier): a name another host on the link
    holds, A and AAAA, comes back with the address that host gave it; the question left as RFC 6762 section 5.1's
    one-shot query (to 224.0.0.251:5353, from a port other than 5353); a name nobody holds ends as timed out
    within the querier's three seconds; a name outside ".local" is refused - the caller asks the resolver; two
    lookups are out at once, each in a querier slot of its own (the boards' traits: services.mdnsQueries = 2).
    A third while both are out is refused ("no query slot"), the two left running."""
    reply = first_line(admin(host, "services mdns example.com"))
    if "not compiled in" in reply:
        return record("mdns-lookup/querier", False, f"the image has no querier: {reply}")
    record("mdns-lookup/not-local", reply.startswith("not a .local name"),
           f"example.com: {reply!r}")
    tag = os.getpid() % 100000
    # Documentation addresses (RFC 5737, RFC 3849): names that point nowhere, so that only the record can say them.
    name4, address4 = f"wz-peer-{tag}.local", "192.0.2.77"
    name6, address6 = f"wz-peer6-{tag}.local", "2001:db8::77"
    nobody = f"wz-nobody-{tag}.local"
    ours = host_address_for(host)
    left, more, third = (
        f"wz-{w}-{tag}.local" for w in ("left", "more", "third"))
    with PeerNames({name4: address4, name6: address6}, ours, own=own_responder) as peer, \
            Capture(iface, f"src host {host} and udp dst port 5353", "mdns_lookup") as cap:
        print(f"    (the names are held by {peer.kind})")
        # Two at once: a lookup of a name nobody holds, left running for its three seconds, and the next asked
        # while it still is - in the second slot. It must end on its own (timed out) after the second resolved,
        # neither cancelled for the other nor refused for want of a slot.
        left_reply = first_line(admin(host, f"services mdns {left}"))
        reply, status, address, live = mdns_lookup(host, name4, False, seconds)
        record("mdns-lookup/a", status == "2" and address == address4,
               f"{name4} -> {address} (status {status}, held as {address4}; reply {reply!r})")
        left_then, _ = mdns_slot(live, left)
        # Both slots out (the first still, and a second unanswerable one in the slot the resolved lookup gave back):
        # a third is refused for want of a slot, and neither lookup still out is cancelled for it.
        more_reply = first_line(admin(host, f"services mdns {more}"))
        third_reply = first_line(admin(host, f"services mdns {third}"))
        full = parse(admin(host, "services") or "")
        held = tuple(mdns_slot(full, n)[0] for n in (left, more, third))
        left_end, _, _ = mdns_wait(host, left, seconds)
        more_end, _, _ = mdns_wait(host, more, seconds)
        record("mdns-lookup/two-at-once",
               left_reply == "resolving" and status == "2" and left_then == "1" and left_end == "7",
               f"{left}: {left_reply!r}, still pending (1) when {name4} resolved: {left_then}, "
               f"then ended as {left_end} (7: timed out)")
        record("mdns-lookup/full",
               (more_reply, third_reply, held, more_end) == (
                   "resolving", "no query slot", ("1", "1", None), "7"),
               f"{more}: {more_reply!r}, then {third}: {third_reply!r} (want 'no query slot'); "
               f"pending {left}/{more}/{third}: {held} (want ('1', '1', None)); {more} ended as {more_end}")
        reply, status, address, _ = mdns_lookup(host, name6, True, seconds)
        record("mdns-lookup/aaaa", status == "2" and same_address(address or "", address6),
               f"{name6} -> {address} (status {status}, held as {address6}; reply {reply!r})")
        if peer.host_name:
            reply, status, address, _ = mdns_lookup(
                host, peer.host_name, False, seconds)
            record("mdns-lookup/avahi-host", status == "2" and address == ours,
                   f"{peer.host_name} (avahi's own) -> {address} (status {status}, this end: {ours})")
        started = time.time()
        reply, status, address, _ = mdns_lookup(host, nobody, False, seconds)
        took = time.time() - started
        # Mdns.hpp: mdns::oneShotTimeout, section 5.1's "two or three seconds".
        record("mdns-lookup/timeout", status == "7" and address is None and took < 5,
               f"{nobody} -> status {status} after {took:.1f} s (7: timed out), address {address}")
    asked = cap.packets(
        f'udp.srcport != 5353 && ip.dst == 224.0.0.251 && dns.qry.name == "{name4}"')
    cap.cleanup()
    return record("mdns-lookup/one-shot", len(asked) > 0,
                  f"{len(asked)} question(s) for {name4} to 224.0.0.251:5353 from a port other than 5353")


def check_dns(host, iface, state, seconds):
    record("dns/started", state.get("dns_started") == "1",
           f"resolver {state.get('dns_server', '?')}")
    original = state.get("dns_server", "0.0.0.0")
    if not record("dns/server", original not in ("", "0.0.0.0"), f"server {original}"):
        return False
    record("dns/boot-lookup", state.get("dns_resolved") == "1",
           f"{state.get('dns_name', '?')} resolved at start-up")

    # The real test: WE are the resolver, and we answer with an address we made
    # up. Nothing else proves the client parsed the answer - a device that
    # invented a plausible address, or echoed a cached one, fails here.
    answer_ip = "10.11.12.13"
    probe = "probe.test"
    ours = host_address_for(host)
    with DnsServer(("0.0.0.0", 0), answer=answer_ip) as server, \
            Capture(iface, f"host {host} and udp port {server.port}", "dns") as cap:
        admin(host, f"services dns {ours} {server.port}")
        admin(host, f"services resolve {probe}")
        deadline = time.time() + seconds
        reported = None
        while time.time() < deadline:
            time.sleep(1)
            live = parse(admin(host, "services") or "")
            if live.get("dns_query_status") not in (None, "1"):
                reported = live.get("dns_query_addr")
                break
        asked = list(server.queries)
    queries = cap.packets()
    cap.cleanup()
    # Put the real resolver back before anything else runs: the server the network names. Not
    # `services dns {original} 53` - a server named by hand is the one that stays, and the device would no
    # longer follow a new lease.
    admin(host, "services dns auto")

    record("dns/question", any(name == probe for name, _ in asked),
           f"our server was asked for {probe}" if asked else "our server was never asked")
    record("dns/on-wire", len(queries) > 0,
           f"{len(queries)} packet(s) captured on the link")
    return record("dns/answer", reported == answer_ip,
                  f"device resolved {probe} -> {reported} (we served {answer_ip})")


def check_sntp_served(host, iface, state, seconds):
    """Serve the device a time WE chose and check it reports that time.

    Against a public server the only possible check is "is this roughly now?",
    which a device that ignored the reply and reported its own clock would also
    pass. Here the served time is deliberately years away from the host clock,
    so only a client that actually parsed the reply can produce it.
    """
    original = (state.get("sntp_server", "0.0.0.0 123").split() + ["123"])[:2]
    offset_s = 400 * 24 * 3600     # ~400 days into the future: unmistakable
    ours = host_address_for(host)

    with SntpServer(("0.0.0.0", 0), offset_s=offset_s) as server, \
            Capture(iface, f"host {host} and udp port {server.port}", "sntp") as cap:
        reply = admin(host, f"services sntp {ours} {server.port}") or ""
        record("sntp/trigger", "query sent" in reply,
               reply.splitlines()[0] if reply else "no reply")
        deadline = time.time() + seconds
        reported = None
        while time.time() < deadline:
            time.sleep(1)
            live = parse(admin(host, "services") or "")
            value = int(live.get("sntp_unix_s", "0"))
            if abs(value - (time.time() + offset_s)) < 120:
                reported = value
                break
        served = server.served_unix
        requests = server.requests
    packets = cap.packets()
    cap.cleanup()
    # Put the clock back, by serving the RIGHT time from the same test server.
    #
    # This test deliberately leaves the device 400 days out. Merely pointing it
    # back at whatever it was using before is not enough: the application drives
    # SNTP from its own DNS result on its own schedule, so the wrong time sits
    # there for as long as that takes - and the next run of this suite reads it
    # and fails sntp/clock. That is the test failing to clean up after itself,
    # not the device being wrong. Serving the correct time here makes the
    # cleanup as deterministic as the test was, and needs no NTP server on the
    # host.
    restored = False
    with SntpServer(("0.0.0.0", 0), offset_s=0) as truth:
        admin(host, f"services sntp {ours} {truth.port}")
        deadline = time.time() + seconds
        while not restored and time.time() < deadline:
            time.sleep(1)
            live = parse(admin(host, "services") or "")
            restored = abs(int(live.get("sntp_unix_s", "0")) -
                           int(time.time())) < 120
    # And hand the choice of server back to the application.
    admin(host, f"services sntp {original[0]} {original[1]}")

    record("sntp/restored", restored,
           "clock back on real time" if restored else "device still holds the test time")
    record("sntp/request", requests > 0,
           f"{requests} request(s) reached our server")
    record("sntp/on-wire", len(packets) > 0,
           f"{len(packets)} packet(s) captured on the link")
    if served is None:
        return record("sntp/served-time", False, "our server never answered")
    return record("sntp/served-time", reported is not None,
                  f"device took the time we served ({time.strftime('%Y-%m-%d', time.gmtime(served))})"
                  if reported is not None else "device did not take our time")


# Mirrors Traits::SntpTimeout / Traits::SntpRetry in NetTraits.hpp.
SNTP_TIMEOUT_S = 5
SNTP_RETRY_S = 15


def check_sntp(host, state, tolerance_s, seconds):
    """The device's own clock, once it has actually fetched a time.

    The wait is the point. The state snapshot this suite opens with is taken
    seconds after boot, and the device's first SNTP exchange has usually not
    happened yet - so asserting on the snapshot made this check fail on the
    first run after every flash and pass on every run after that, which reads
    as flakiness and is really the test asking before the answer exists.
    """
    # The boot-time query goes to whatever pool.ntp.org resolved to, and a
    # public pool server dropping one request is ordinary. The device is
    # allowed exactly that: it retries SntpTimeout + SntpRetry (5 s + 15 s,
    # RFC 4330's floor) after a miss, so this waits for the retry as well,
    # not just for the first answer. With the shorter wait this check failed
    # on one lost reply while the triggered exchange right after it passed -
    # the device was fine, the harness was asking too early (2026-08-21).
    wait = max(seconds, SNTP_TIMEOUT_S + SNTP_RETRY_S + 5)
    samples = int(state.get("sntp_samples", "0"))
    deadline = time.time() + wait
    while samples < 1 and time.time() < deadline:
        time.sleep(1)
        state = parse(admin(host, "services") or "")
        samples = int(state.get("sntp_samples", "0"))
    if samples < 1:
        return record("sntp/sample", False,
                      f"no time sample after {wait}s (allows one lost reply + retry)")
    stratum = int(state.get("sntp_stratum", "0"))
    record("sntp/stratum", 1 <= stratum <= 15, f"stratum {stratum}")
    # The cross-check: the device's idea of the time against ours. A device that
    # parsed the NTP timestamp wrongly reports a plausible-looking number that is
    # decades out - which is exactly what an eyeballed log line misses.
    device_s = int(state.get("sntp_unix_s", "0"))
    delta = abs(device_s - int(time.time()))
    record("sntp/clock", delta <= tolerance_s,
           f"unix {device_s}, {delta}s from this host")
    # The offset is the component's documented primary output and nothing on
    # the device reads it; `sntp_unix_s` above is copied off the wire and was
    # right while the offset was wrong by ~1e11 ms (audit 2026-08-21, H9).
    # RFC 4330: server time == local clock + offset, within the round trip.
    if "sntp_offset_s" not in state:
        return record("sntp/offset", False, "firmware does not report sntp_offset_s")
    offset_s = int(state.get("sntp_offset_s", "0"))
    local_s = int(state.get("sntp_local_s", "0"))
    # local + offset is the server's clock in NTP terms (seconds since 1900).
    ntp_to_unix = 2_208_988_800
    mismatch = abs((local_s + offset_s - ntp_to_unix) - device_s)
    return record("sntp/offset", mismatch <= 2,
                  f"local {local_s}s + offset {offset_s}s vs server {device_s}s "
                  f"(off by {mismatch}s)")


def ptp_phase(host, iface, offset_ms, seconds, before_seq=None):
    """Run a master shifted by `offset_ms` and return what the device measures.

    `before_seq` defaults to whatever the device is holding right now, so a
    measurement left over from an earlier master cannot be mistaken for this
    one's. Without that the phase can return before this master has answered a
    single Delay_Req - which is precisely the bug that made the Delay_Req count
    read zero while everything else passed.
    """
    if before_seq is None:
        before_seq = int(parse(admin(host, "services")
                         or "").get("ptp_seq", "-1"))
    master = os.path.join(HERE, "ptp_master.py")
    # A PIPE, drained by a thread. Two traps here, both found the hard way:
    #
    #   * The master gets its AF_PACKET socket as an INHERITED file descriptor
    #     - number 4, see net_rawtest.INHERITED_PACKET_FD. Anything that
    #     changes which descriptors the child ends up with can take that
    #     number: a log FILE as stdout does it, and so does stderr=DEVNULL. It
    #     then finds a regular file where its socket should be, reports as
    #     much on stderr, and exits - so BOTH streams are piped and drained,
    #     and the stderr is shown when a phase produces nothing.
    #   * An unread pipe fills after a few hundred lines and the master blocks
    #     mid-print, so it stops sending Sync and the device stops measuring.
    #
    # PYTHONUNBUFFERED rather than -u: the master re-execs itself through the
    # capability helper (net_rawtest: /usr/local/libexec/kvasir-rawsock), which
    # keeps the environment but not the command-line flag. Buffered output plus
    # the SIGTERM at the end of the phase means everything it printed dies with
    # it - which is what made the Delay_Req count read zero while the offset
    # measurement, which needs those very exchanges, passed.
    proc = subprocess.Popen(
        [sys.executable, master, iface, "--offset-ms", str(offset_ms),
         "--seconds", str(seconds + 5),
         # A 100 ms residence time in correctionField. A slave that ignores
         # the field (as this one did until the 2026-08-21 audit, M17) reads
         # 50 ms high - ten times the 5 ms tolerance - so the offset check
         # below now also proves the field is applied.
         "--correction-ns", str(100_000_000)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=dict(os.environ, PYTHONUNBUFFERED="1"))
    lines, errors = [], []
    reader = threading.Thread(
        target=lambda: lines.extend(proc.stdout), daemon=True)
    errreader = threading.Thread(
        target=lambda: errors.extend(proc.stderr), daemon=True)
    reader.start()
    errreader.start()
    try:
        deadline = time.time() + seconds
        state, last, last_seq = {}, None, before_seq
        while time.time() < deadline:
            time.sleep(2)
            state = parse(admin(host, "services") or "")
            if state.get("ptp_samples") != "1" or state.get("ptp_synced") != "1":
                continue
            seq = int(state.get("ptp_seq", "-1"))
            # Only a sample from an exchange with THIS master counts: `last()`
            # keeps the previous measurement, so a stale reading would look
            # like "the device ignored the shift".
            if seq == last_seq:
                continue
            value = int(state.get("ptp_offset_us", "0"))
            if last is not None and abs(value - last) < 5000:
                return state, value
            last, last_seq = value, seq
        return state, last
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        reader.join(timeout=3)
        errreader.join(timeout=3)
        out = "".join(lines)
        ptp_phase.stderr = "".join(errors).strip()
        # What the MASTER saw. A slave that only listens still reports an
        # offset, so this is the half that proves the device is talking back:
        # every Delay_Req here was sent by the device and answered by us.
        ptp_phase.delay_reqs = len(re.findall(r"Delay_Req seq \d+", out or ""))


def check_ptp(host, iface, offset_ms, seconds, wifi=False):
    """PTP needs a master on the link, so we are one - with a KNOWN shift.

    The absolute offset is not the thing to assert on: the master times from the
    host's monotonic clock and the device from its own uptime, so
    offsetFromMaster is dominated by the difference between two arbitrary
    epochs. What IS meaningful, and what this checks, is that moving the master
    by a known amount moves the device's measurement by exactly that much -
    which exercises the whole computation (t1..t4, path delay, the sign
    convention) and cannot be passed by a stopped clock.

    The SIGN is part of the test, and it is inverted on purpose. IEEE 1588's
    offsetFromMaster is slave minus master: positive means the device is FAST.
    So a master shifted 250 ms forward leaves the device 250 ms behind, and the
    device must report -250. (SNTP's offset_ms is the other way round - see
    kvasir_devices/docs/Net/TimeSync.md. Getting these backwards steers a clock to
    twice the error instead of to zero, which is why this is asserted rather
    than eyeballed.)
    """
    base_state, base = ptp_phase(host, iface, 0, seconds)
    base_seq = int(base_state.get("ptp_seq", "-1"))
    record("ptp/started", base_state.get("ptp_started")
           == "1", "ports 319/320 open")
    reqs = getattr(ptp_phase, "delay_reqs", 0)
    record("ptp/delay-req", reqs > 0,
           f"master answered {reqs} Delay_Req from the device" if reqs
           else f"the master saw none ({getattr(ptp_phase, 'stderr', '') or 'no error reported'})")
    if not record("ptp/synced", base_state.get("ptp_synced") == "1",
                  "following the master" if base_state.get("ptp_synced") == "1"
                  else "no master lock"):
        return False
    if base is None:
        return record("ptp/offset", False, "no stable measurement")

    shifted_state, shifted = ptp_phase(
        host, iface, offset_ms, seconds, before_seq=base_seq)
    if shifted is None:
        return record("ptp/offset", False, "no stable measurement after the shift")

    moved_ms = (shifted - base) / 1000.0
    want_ms = -offset_ms   # slave minus master: the master moving forward makes this negative
    # Software timestamping at both ends, and a device that services PTP from
    # its poll loop: tens of milliseconds is the honest bound on the wire. On
    # the radio the Sync is MULTICAST, and an access point queues all
    # multicast for the next DTIM beacon whenever any associated station
    # sleeps - a delay of beacon-interval multiples (~100 ms) on the one
    # direction, which is exactly the asymmetry the offset arithmetic cannot
    # remove (measured 2026-08-18: 54 ms phantom path delay, 42 ms offset
    # error, on a link that is otherwise healthy). The radio bounds still
    # catch a sign inversion or a stopped clock, which is what this test is
    # actually for; sub-DTIM accuracy over WiFi multicast is not achievable
    # and is not claimed.
    offset_bound_ms = 150 if wifi else 30
    delay_bound_us = 250000 if wifi else 50000
    ok = abs(moved_ms - want_ms) < offset_bound_ms
    record("ptp/path_delay",
           int(shifted_state.get("ptp_path_delay_us", "0")) < delay_bound_us,
           f"path delay {int(shifted_state.get('ptp_path_delay_us', '0'))/1000:.2f} ms")
    return record("ptp/offset", ok,
                  f"master moved +{offset_ms} ms, device reported {moved_ms:+.1f} ms "
                  f"(want {want_ms:+d})")


def check_mdns_conflict(host, iface_ip, counters=None):
    """Another host answering for our name must be NOTICED.

    mDNS conflict detection is implemented and reported as `mdns_conflict`, and
    until now the only thing any test did with it was assert it was zero - which
    a responder that never looks would also pass. The trigger in the real world
    is two of these boards on one LAN, which is the normal case here because the
    hostname is compiled in.

    What is asserted is that the clash is SEEN. Behind it the responder probes
    for its name again (RFC 6762 section 9) and takes another one when the
    answers go on, which the reboot below undoes.

    The same answer from another source port comes first, and must NOT count:
    section 6, "Multicast DNS implementations MUST silently ignore any Multicast
    DNS responses they receive where the source UDP port is not 5353".

    The flag latches and is never cleared, so this runs last and reboots the
    device afterwards - otherwise every later suite, and the `mdns/conflict`
    check at the top of this one on the next run, would see a device that looks
    permanently conflicted.
    """
    name = mdns_query.qualify(device_hostname_of(host) or "")
    if not name.strip("."):
        record("mdns/conflict-detect", False,
               "could not learn the device's hostname")
        return

    # An unsolicited mDNS RESPONSE claiming the device's name for a different
    # address. Sent from this host, so the device's own `from_us` filter does
    # not discard it.
    answer = (struct.pack("!HHHHHH", 0, 0x8400, 0, 1, 0, 0)
              + mdns_query.encode(name)
              # A, IN, ttl 120, rdlength 4
              + struct.pack("!HHIH", 1, 1, 120, 4)
              # TEST-NET-3: cannot be real
              + socket.inet_aton("203.0.113.9"))

    def claim(source_port):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # Port 5353 is shared with whatever else speaks mDNS on this host.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        if iface_ip:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                            socket.inet_aton(iface_ip))
        try:
            sock.bind(("", source_port))
            for _ in range(3):
                sock.sendto(answer, ("224.0.0.251", mdns_query.PORT))
                time.sleep(0.5)
        finally:
            sock.close()

    claim(0)
    time.sleep(1.0)
    state = parse(admin(host, "services") or "").get("mdns_conflict")
    record("mdns/foreign-port-ignored", state == "0",
           f"an answer from a port other than {mdns_query.PORT}: mdns_conflict={state}")

    claim(mdns_query.PORT)

    seen = False
    deadline = time.time() + 15
    while time.time() < deadline:
        time.sleep(1.0)
        if parse(admin(host, "services") or "").get("mdns_conflict") == "1":
            seen = True
            break
    record("mdns/conflict-detect", seen,
           f"a foreign A record for {name} was noticed"
           if seen else f"a foreign A record for {name} went unnoticed")

    # Latched - clear it, or everything after this looks conflicted for ever. The reboot clears the counters too, of
    # every check above: whoever judges them gets them first.
    if counters:
        with contextlib.suppress(OSError), open(counters, "w") as out:
            json.dump(net_metrics.fetch(host), out)
    admin(host, "reboot")
    back = False
    deadline = time.time() + 120
    while time.time() < deadline:
        time.sleep(5)
        if parse(admin(host, "status") or "").get("ipv4") == host:
            back = True
            break
    record("mdns/conflict-cleared-by-reboot", back
           and parse(admin(host, "services") or "").get("mdns_conflict") == "0",
           "the device came back with a clean slate")


def device_hostname_of(host):
    state = parse(admin(host, "status") or "")
    return state.get("hostname")


def check_slook(host, state, slook_state, seconds):
    record("slook/started", slook_state.get("slook_started") == "1",
           "joined 239.255.13.37:7331")
    record("slook/announced", slook_state.get("slook_announced") == "1",
           "services published")

    tool = slook_tool()
    if tool is None:
        return record("slook/host", False, "could not build tools/slook_query.cpp")

    hostname = state.get("hostname", "")
    # 1. The device ANSWERS: ask the group for its services and read them back.
    # Two windows, not one: the query and the answers are multicast frames on
    # a snooped group, and right after a flash the access point's forwarding
    # for that group can still be converging - one lost exchange failed this
    # twice in otherwise-green runs while a rerun minutes later found
    # everything. A device that genuinely answers nothing fails both windows.
    services = {}
    for _attempt in range(2):
        found = subprocess.run([tool, "find", f"{hostname}#", str(seconds),
                                host_address_for(host)],
                               capture_output=True, text=True)
        for line in found.stdout.splitlines():
            m = re.match(r"service (\S+) (\S+) (\d+) (\S+)", line)
            if m:
                services[m.group(1)] = (m.group(2), int(m.group(3)))
        if f"{hostname}.echo" in services and f"{hostname}.admin" in services:
            break
    echo = services.get(f"{hostname}.echo")
    admin_svc = services.get(f"{hostname}.admin")
    record("slook/answers", echo is not None and admin_svc is not None,
           f"found {len(services)}: {', '.join(sorted(services)) or 'nothing'}")
    if echo:
        record("slook/address", host in echo[0].split(",") and echo[1] == 8080,
               f"{hostname}.echo at {echo[0]}:{echo[1]}")

    # 2. The device ASKS: advertise something here and make it look for it. This
    #    is the half no other test in the tree exercises - mDNS only responds.
    name = "hosttest.probe"
    advert = subprocess.Popen([tool, "advertise", name, "4242", str(seconds + 6),
                               host_address_for(host)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(1)
        admin(host, "slook find hosttest#")
        deadline = time.time() + seconds
        rows = []
        asked_again = time.time()
        while time.time() < deadline:
            time.sleep(1.5)
            # `slook_service` repeats, so this reads the raw reply rather than
            # the parsed dict, which would keep only the last row.
            rows = re.findall(r"slook_service (\S+) (\S+) (\d+)",
                              admin(host, "slook") or "")
            if any(r[0] == name for r in rows):
                break
            # Re-issue the find every few seconds: the device's query is one
            # multicast frame, and losing it must cost a retry, not the case.
            if time.time() - asked_again > 4.0:
                asked_again = time.time()
                admin(host, "slook find hosttest#")
        hit = next((r for r in rows if r[0] == name), None)
        ok = hit is not None and int(hit[2]) == 4242
        record("slook/asks", ok,
               f"device found {name} at {hit[1]}:{hit[2]}" if hit else "device found nothing")
    finally:
        admin(host, "slook stop")
        advert.terminate()
        try:
            advert.wait(timeout=5)
        except subprocess.TimeoutExpired:
            advert.kill()
    return True


def self_test():
    """PeerNames' choice of who holds the names, against made-up tools on PATH (no daemon, no socket): avahi where
    avahi-publish establishes the names, its host name from dbus-send; our own responder where avahi-publish is not
    on PATH, where it fails, and with --own-responder even where it would establish them - then it is never run.
    That the counters are read before the last check's reboot clears them. And that the slook tool is built again when
    its source or a header is newer, and only then."""
    import tempfile

    class Responder:
        def __init__(self, names, iface_ip):
            self.names = names

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def tool(directory, name, body):
        path = os.path.join(directory, name)
        with open(path, "w") as out:
            out.write(f"#!{sys.executable}\nimport os, sys, time\n{body}\n")
        os.chmod(path, 0o755)

    names = {"peer.local": "192.0.2.77", "peer6.local": "2001:db8::77"}
    failed = []
    saved = os.environ.get("PATH", "")
    with tempfile.TemporaryDirectory() as scratch:
        runs = os.path.join(scratch, "runs")
        empty, works, refuses = (os.path.join(scratch, d)
                                 for d in ("empty", "works", "refuses"))
        for d in (empty, works, refuses):
            os.mkdir(d)
        # Each start of avahi-publish leaves a line in `runs`; the working one holds its name until stopped.
        tool(works, "avahi-publish", f"open({runs!r}, 'a').write(sys.argv[-2] + '\\n')\n"
             "print('Established under name ' + sys.argv[-2], flush=True)\ntime.sleep(60)")
        tool(works, "dbus-send", "print('method return\\n   string \"made-up.local\"')")
        tool(refuses, "avahi-publish", f"open({runs!r}, 'a').write(sys.argv[-2] + '\\n')\n"
             "print('Failed to create client object: Daemon not running', flush=True)")
        cases = [
            ("avahi on PATH", works, False, "avahi", "made-up.local", 2),
            ("avahi on PATH, --own-responder",
             works, True, "own responder", None, 0),
            ("no avahi on PATH", empty, False, "own responder", None, 0),
            ("avahi-publish without a daemon",
             refuses, False, "own responder", None, 1),
        ]
        for what, path, own, kind, host_name, started in cases:
            if os.path.exists(runs):
                os.remove(runs)
            os.environ["PATH"] = path
            try:
                with PeerNames(names, "192.0.2.1", own=own, responder=Responder) as peer:
                    got = (peer.kind, peer.host_name)
            finally:
                os.environ["PATH"] = saved
            ran = len(open(runs).read().split()) if os.path.exists(runs) else 0
            if got != (kind, host_name) or ran != started:
                failed.append(
                    f"{what}: {got}, avahi-publish started {ran}x; want {(kind, host_name)}, {started}x")
        # The counters are read before the reboot of the last check clears them.
        asked, conflict, kept = [], iter(
            "010"), os.path.join(scratch, "counters.json")

        def told(_host, command):
            asked.append(command)
            return f"mdns_conflict {next(conflict)}\n" if command == "services" else "ipv4 192.0.2.7\nhostname x\n"

        now = [0.0]
        clock = types.SimpleNamespace(
            time=lambda: now[0], sleep=lambda seconds: now.append(now.pop() + seconds))
        with mock.patch.dict(globals(), admin=told, time=clock, results=[]), \
                mock.patch.object(socket, "socket"), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(net_metrics, "fetch", lambda _host: asked.append("metrics") or {"net.a": 1}):
            check_mdns_conflict("192.0.2.7", None, kept)
            right = [ok for _, ok, _ in results]
        with open(kept) as written:
            got = json.load(written), asked[asked.index("reboot") - 1], right
        if got != ({"net.a": 1}, "metrics", [True] * 3):
            failed.append(f"the counters before the reboot: {got}")
        others = "mdns-lookup,dns,sntp,diag,slook,ptp"
        with mock.patch.dict(globals(), admin=lambda *_: "mdns_conflict 0\n", check_mdns=lambda *_: None, results=[],
                             default_iface=lambda _host: "x", host_address_for=lambda _host: "192.0.2.1",
                             check_mdns_conflict=lambda *given: asked.append(given)), \
                mock.patch.object(sys, "argv", ["x", "192.0.2.7", "--skip", others, "--counters", kept]), \
                contextlib.redirect_stdout(io.StringIO()):
            main()
        if asked[-1] != ("192.0.2.7", "192.0.2.1", kept):
            failed.append(
                f"the file the caller names is not what the last check gets: {asked[-1]}")
        repo, slook = os.path.join(
            scratch, "repo"), os.path.join(scratch, "slook")
        files = {"the tool": os.path.join(repo, "build", "slook_query"),
                 "its source": os.path.join(repo, "tools", "slook_query.cpp"),
                 "a header of slook": os.path.join(slook, "src", "slook", "slook.hpp"),
                 "a header of aglio": os.path.join(scratch, "aglio", "src", "aglio", "serializer.hpp")}
        for path in files.values():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").close()
        built = []
        for newest in files:   # the tool is always newer than what is not
            for name, path in files.items():
                os.utime(
                    path, (3000 if name == newest else 2000 if name == "the tool" else 1000,) * 2)
            with mock.patch.dict(globals(), REPO=repo), mock.patch.dict(os.environ, SLOOK_ROOT=slook), \
                    mock.patch.object(subprocess, "run", lambda *_, **__: built.append(newest) or
                                      types.SimpleNamespace(returncode=0)):
                slook_tool(quiet=True)
        if built != list(files)[1:]:
            failed.append(
                f"the slook tool is built again with the newest file being: {built}; want {list(files)[1:]}")
    checks = len(cases) + 3
    for line in failed:
        print(f"net_services self-test: {line}")
    print(f"net_services self-test: {checks - len(failed)}/{checks} passed")
    return 1 if failed else 0


def main():
    p = argparse.ArgumentParser(
        description="check every service the device runs")
    p.add_argument("host", nargs="?")
    p.add_argument("--iface", default=None,
                   help="interface for the PTP master (default: the route to the device)")
    p.add_argument("--ptp-offset-ms", type=int, default=250)
    p.add_argument("--seconds", type=int, default=12,
                   help="how long each waiting check may take")
    p.add_argument("--clock-tolerance", type=int, default=120,
                   help="seconds the device's SNTP clock may differ from this host's")
    p.add_argument("--resolve-name", default="example.com",
                   help="name the device is asked to resolve while we watch")
    p.add_argument("--skip", default="",
                   help="comma separated: mdns,mdns-lookup,dns,sntp,ptp,slook,diag (each said as [SKIP])")
    p.add_argument("--own-responder", action="store_true",
                   help="mdns-lookup: the names held by this script's own responder even where avahi answers "
                        "(never avahi-publish)")
    p.add_argument("--counters", metavar="FILE",
                   help="write the board's counter table to FILE right before the reboot that ends the suite")
    p.add_argument("--self-test", action="store_true",
                   help="who holds mdns-lookup's names, with a made-up avahi on PATH and without")
    args = p.parse_args()
    if args.self_test:
        return self_test()
    if args.host is None:
        p.error("the device's address is needed")

    skip = {s.strip() for s in args.skip.split(",") if s.strip()}

    # Wait for the device rather than demanding it already be up.
    #
    # Flashing returns as soon as the image is written; the device still has to
    # boot, take a DHCP lease and open its ports. Run straight after a flash,
    # the single probe this used to be failed the whole suite with "the device
    # did not answer" - which reads like a broken build and is nothing of the
    # kind. A device that is genuinely absent still fails, one minute later.
    deadline = time.time() + 60
    state = parse(admin(args.host, "services") or "")
    while not state and time.time() < deadline:
        time.sleep(2)
        state = parse(admin(args.host, "services") or "")
    if not state:
        print(
            f"{RED}the device did not answer `services` on {args.host}:{ADMIN_PORT}{RESET}")
        print("(is it reachable, and does it run this tree's firmware? flash it first)")
        return 2
    identity = parse(admin(args.host, "status") or "")
    state.update({k: v for k, v in identity.items()
                 if k in ("hostname", "role", "mac")})

    print(
        f"services on {args.host} ({identity.get('hostname', '?')}, role {identity.get('role', '?')})\n")
    # Asked for, but said: a case left out is no pass (hostcheck.sh fails on every [SKIP] it does not expect).
    for name in sorted(skip):
        print(skip_line(name))

    if "mdns" not in skip:
        check_mdns(args.host, state, host_address_for(args.host))
    iface = args.iface or default_iface(args.host)
    if "mdns-lookup" not in skip:
        if iface is None:
            record("mdns-lookup", False, "no interface found; pass --iface")
        else:
            check_mdns_lookup(args.host, iface, args.seconds,
                              own_responder=args.own_responder)
    if "dns" not in skip:
        if iface is None:
            record("dns", False, "no interface found; pass --iface")
        else:
            check_dns(args.host, iface, state, args.seconds)
    if "sntp" not in skip:
        check_sntp(args.host, state, args.clock_tolerance, args.seconds)
        if iface is not None:
            check_sntp_served(args.host, iface, state, args.seconds)
    if "diag" not in skip:
        check_diagnostics(args.host)
    if "slook" not in skip:
        check_slook(args.host, state, parse(
            admin(args.host, "slook") or ""), args.seconds)
    if "ptp" not in skip:
        if iface is None:
            record("ptp", False, "no interface found; pass --iface")
        else:
            # The device names its own link: a `wifi_` build is judged by
            # radio physics (see the bounds in check_ptp), a wired one by the
            # wire's. Absent or unreadable, the stricter wired tier applies.
            wifi = "wifi_" in identity.get("build", "")
            check_ptp(args.host, iface, args.ptp_offset_ms,
                      args.seconds, wifi=wifi)

    # LAST of all, because it latches a flag and then reboots to clear it -
    # anything after it would be talking to a device that is restarting.
    if "mdns-conflict" not in skip and "mdns" not in skip:
        check_mdns_conflict(
            args.host, host_address_for(args.host), args.counters)

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n  --> {passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


def default_iface(host):
    out = subprocess.run(["ip", "-4", "route", "get", host],
                         capture_output=True, text=True).stdout.split()
    for prev, tok in zip(out, out[1:]):
        if prev == "dev":
            return tok
    return None


if __name__ == "__main__":
    sys.exit(main())
