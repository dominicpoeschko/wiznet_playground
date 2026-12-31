#!/usr/bin/env python3
"""The device's DHCP client on a cable: net_dhcp_client.py's checks for the CH390 and the 10BASE-T1S board.

    ./scripts/net_dhcp_client.py 10.45.0.65 --wired-port enp6s0f0      # the test (needs the raw helper), ~10 min
    python3 -B scripts/net_dhcp_client_wired.py --restore             # put back what a killed run left
    python3 -B scripts/net_dhcp_client_wired.py --self-test

THE LINK. The lab ports have a DHCP server of NetworkManager's (scripts/wired_lab.sh, `ipv4.method shared`), and with
two servers the client takes whichever answers first. So the port gets a profile of its own for the length of the test:
fixed addresses, no DHCP server, `autoconnect no`, in NetworkManager's memory only (`save no`: a reboot forgets it).
Every way out of the test brings the former profile up again and deletes this one - the end, a failure, Ctrl-C, SIGTERM,
SIGHUP. After a SIGKILL the next run (or --restore) does it: the test's profile has the former one's UUID in its name.

ONLY the two boards' ports, by their networks (LAB below): a port that is named but has another address, carries a
default route, holds a TCP connection of this machine or has a second station on it is refused, untouched.

THE LINK GOES AWAY. The radio is made to join again by a fault; a cable has to drop. On the CH390's port
`net_host_link up forced` / `down` negotiates the link anew, which the board sees as a cable pulled and put back; on the
T1S segment the coordinator's PLCA is switched off for a moment (tools/t1s_plca_helper.c puts it back when it ends).

THE CHECKS are 33, as the radio's. The radio's own ("joins again after 30 s of silence", "asks for its lease on a new
association", "raises no access point") have a cable's counterpart, because a wired link has nothing to join:

  silent-server-*   the DISCOVERs go on, 4, 8, 16 and 32 s apart (+-1 s, RFC 2131 section 4.1), and end in one lease.
  held-lease-*      a cable that drops takes the address off the device, which asks for it again: the REQUEST of
                    INIT-REBOOT (section 4.3.2), once. Acknowledged, it is back; unanswered, the client starts over with
                    a DISCOVER and does not use the address meanwhile.
  gone-server-*     nobody answers until the lease is over: the renewal is unicast, the rebinding broadcast (section
                    4.4.5), at the end no frame comes from the address any more, and the client asks on by itself.
"""

import argparse
import errno
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import net_dhcp_client as base                                         # noqa: E402
from net_dhcp_client import (                                          # noqa: E402
    ACK, BROADCAST_MAC, CLIENT_IP, CLIENT_PORT, DISCOVER, LEASE_SECONDS, NAK, OFFER, OPT_LEASE_TIME, OPT_MSG_TYPE,
    OPT_REQUESTED_IP, OPT_SERVER_ID, REQUEST, SERVER_IP, SERVER_PORT, SKIPPED, build_options, is_lease_question,
    note, parse_kv, record,
)
from net_t1s import stick_plca, t1s_sticks                             # noqa: E402

# The networks this test may take over (scripts/wired_lab.sh, t1s_lab.sh), and how the link is made to drop there.
LAB = {"10.45.0.": "cable", "10.43.0.": "coordinator"}
# The test's profile: this, and the UUID of the one it stands in for.
PROFILE = "pico-dhcp-wired-"
HOST_LINK = "/usr/local/sbin/net_host_link"
HOST_LINK_STATE = "/run/net_host_link"
PLCA_HELPER = "/usr/local/libexec/kvasir-t1s-plca"
# Exit status for "this port is not for this test": nothing was touched.
REFUSED = 2
# RFC 2131 section 4.1: a retransmission is up to a second off its interval; the rest is this process's own delay.
JITTER = 1.4
# The longest interval between two DISCOVERs (64 s, section 4.1) with its jitter, the exchange and the address probe.
LONGEST_WAIT = 80


class Refused(Exception):
    """The port is not for this test, or cannot be taken over."""


class Stopped(Exception):
    """A signal asked this process to end."""


def nmcli(*arguments, timeout=60):
    """nmcli's output, or None. Never printed: it names connections."""
    got = base.run(["nmcli", *arguments], timeout=timeout)
    return got.stdout if got is not None and got.returncode == 0 else None


def ip_json(*arguments):
    got = base.run(["ip", "-j", *arguments])
    try:
        return json.loads(got.stdout or "[]") if got is not None and got.returncode == 0 else []
    except ValueError:
        return []


def read_number(path):
    try:
        with open(path) as f:
            return int(f.read())
    except (OSError, ValueError):
        return None


def leftovers():
    """[(UUID of a test profile, UUID of the one it stands in for)]."""
    found = []
    for line in (nmcli("-g", "UUID,NAME", "connection", "show") or "").splitlines():
        own, _, name = line.partition(":")
        if name.startswith(PROFILE):
            found.append((own, name.removeprefix(PROFILE)))
    return found


def bring_up(profile, port):
    """The port is named: a profile bound to no interface name could come up on another one (the second T1S stick)."""
    return nmcli("-w", "30", "connection", "up", "uuid", profile, "ifname", port) is not None


def put_back():
    """Every test profile's former one is up again on its port and the test's is deleted. True when none is left."""
    for own, former in leftovers():
        port = (nmcli("-g", "connection.interface-name",
                "connection", "show", "uuid", own) or "").strip()
        for _ in range(3):
            if bring_up(former, port):
                break
            base.time.sleep(2)
        nmcli("connection", "delete", "uuid", own)
    return not leftovers()


class Port:
    """The host's end of the board's link."""

    def __init__(self, name):
        self.name = name
        self.own = None        # the UUID of the test's profile
        self.before = None     # what is compared when the port is given back
        self.way = None        # how the link drops here

    # ---- whose port this is ----

    def addresses(self):
        return [f"{a['local']}/{a['prefixlen']}" for link in ip_json("-4", "addr", "show", "dev", self.name)
                for a in link.get("addr_info", [])]

    def check(self, host, board_mac):
        """Raises Refused unless this is the port of the board at `host`, and nothing else is on it."""
        own = self.addresses()
        nets = {net for net in LAB for a in own if a.startswith(net)}
        if len(nets) != 1 or len(own) != 1:
            raise Refused(
                f"{self.name} is not one of the two boards' ports ({', '.join(sorted(LAB))}x)")
        net = nets.pop()
        if not host.startswith(net):
            raise Refused(f"{host} is not on {self.name}'s network")
        if any(route.get("dev") == self.name for route in ip_json("route", "show", "default")):
            raise Refused(f"{self.name} carries a default route")
        if any(route.get("dev") != self.name for route in ip_json("route", "get", host)):
            raise Refused(f"{host} is not reached through {self.name}")
        address = own[0].partition("/")[0]
        sockets = base.run(
            ["ss", "-Htn", "state", "established", "src", address])
        if sockets is None or sockets.returncode != 0:
            raise Refused(
                "ss does not say which connections go through the port")
        if sockets.stdout.strip():
            raise Refused(
                f"{len(sockets.stdout.splitlines())} TCP connection(s) go through {self.name}")
        ours = {link.get("address", "").lower()
                for link in ip_json("link", "show")}
        for station in ip_json("neigh", "show", "dev", self.name):
            mac = station.get("lladdr", "").lower()
            if not mac or mac == board_mac or mac in ours:
                continue
            target = station["dst"] + \
                (f"%{self.name}" if ":" in station["dst"] else "")
            pinged = base.run(["ping", "-c", "1", "-W", "1", target])
            if pinged is not None and pinged.returncode == 0:
                raise Refused(
                    f"another station is on {self.name}: {station['dst']}")
        self.way = LAB[net]

    # ---- the test's profile ----

    def active(self):
        return (nmcli("-g", "GENERAL.CON-UUID", "device", "show", self.name) or "").strip()

    def state(self, former):
        """What has to be the same before and after, in no message: the values name a connection."""
        settings = nmcli("-t", "-f", "connection,802-3-ethernet,ipv4,ipv6",
                         "connection", "show", "uuid", former) or ""
        return {"active profile": self.active(), "addresses": self.addresses(),
                "settings": [line for line in settings.splitlines() if not line.startswith("connection.timestamp:")]}

    def take(self):
        former = self.active()
        if not former:
            raise Refused(
                f"{self.name} has no NetworkManager profile to come back to")
        self.before = (former, self.state(former))
        # The board's old network stays reachable from here until the board has left it.
        added = nmcli("connection", "add", "save", "no", "type", "ethernet", "ifname", self.name,
                      "con-name", PROFILE + former, "autoconnect", "no", "ipv4.method", "manual",
                      "ipv4.addresses", f"{SERVER_IP}/24,{self.before[1]['addresses'][0]}",
                      "ipv4.never-default", "yes", "ipv6.method", "link-local")
        self.own = next((own for own, _ in leftovers()), None)
        if added is None or self.own is None or not self.ensure_up():
            raise Refused("NetworkManager did not take the test's profile")

    def ensure_up(self):
        """The test's profile on the port, again if a dropped link took it off - until the port is given back."""
        own = self.own
        return own is not None and (self.active() == own or bring_up(own, self.name))

    def give_back(self):
        """(whether all is as it was, what is not)."""
        self.own = None
        wrong = [] if put_back() else ["the test's profile is left"]
        if self.before is not None:
            former, before = self.before
            for _ in range(20):
                now = self.state(former)
                if now == before:
                    break
                base.time.sleep(1)
            wrong += [what for what in before if now[what] != before[what]]
        return not wrong, ", ".join(wrong)

    # ---- the link goes away and comes back ----

    def drops(self):
        """How often the port's link has changed so far, or None."""
        return read_number(f"/sys/class/net/{self.name}/carrier_changes")

    def drop(self):
        """The board sees its link go and come back. None, or why it could not be done."""
        why = self.drop_cable() if self.way == "cable" else self.drop_coordinator()
        until = base.time.monotonic() + 15
        while base.time.monotonic() < until and read_number(f"/sys/class/net/{self.name}/carrier") != 1:
            base.time.sleep(0.2)
        return why if self.ensure_up() else why or "the test's profile did not come up again"

    def drop_cable(self):
        forced = base.run(["sudo", "-n", HOST_LINK, "up",
                          "forced", self.name, "100", "full"])
        if forced is None or forced.returncode != 0:
            return "net_host_link did not renegotiate the port"
        return self.negotiate_again()

    def negotiate_again(self):
        back = base.run(["sudo", "-n", HOST_LINK, "down", self.name])
        return None if back is not None and back.returncode == 0 else \
            f"THE PORT IS LEFT FORCED: sudo {HOST_LINK} down {self.name}"

    def drop_coordinator(self):
        stick = next((name for _, name, _ in t1s_sticks() if (stick_plca(name) or {}).get("enabled")
                      and stick_plca(name).get("id") == 0), None)
        if stick is None:
            return "no stick of this machine is the segment's coordinator"
        return hold_plca_off(stick, 2.5)


def hold_plca_off(stick, seconds):
    """PLCA off on that stick for so long. The board asks its chip for the link once a second."""
    try:
        with subprocess.Popen([PLCA_HELPER, stick, "off"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True) as helper:
            ready = helper.stdout.readline().strip()
            if ready == "ready":
                time.sleep(seconds)
            helper.stdin.close()
            status = helper.wait(timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return "the PLCA helper did not run (sudo ./scripts/enable_t1s_tests.sh, once)"
    return None if ready == "ready" and status == 0 else "the PLCA helper refused"


class LinkSocket:
    """The packet socket: what the board sends is noted by its source address, and a port that is down is silence."""

    def __init__(self, sock, board_mac):
        self.sock = sock
        self.board = board_mac
        # (time.monotonic(), the IPv4 address a frame of the board's names as its sender)
        self.sources = []

    def settimeout(self, seconds):
        self.sock.settimeout(seconds)

    def send(self, frame):
        return self.sock.send(frame)

    def recv(self, size):
        try:
            frame = self.sock.recv(size)
        except OSError as error:
            if error.errno not in (errno.ENETDOWN, errno.ENXIO):
                raise
            base.time.sleep(0.05)
            raise TimeoutError from error
        if frame[6:12] == self.board:
            source = None
            if frame[12:14] == b"\x08\x00" and len(frame) >= 34:
                source = frame[26:30]
            elif frame[12:14] == b"\x08\x06" and len(frame) >= 42:
                source = frame[28:32]
            if source is not None:
                self.sources.append(
                    (base.time.monotonic(), socket.inet_ntoa(source)))
        return frame

    def drain(self):
        """What came before now goes: it was said on the network before."""
        self.sock.settimeout(0.01)
        try:
            while self.sock.recv(4096):
                pass
        except OSError:
            pass

    def used(self, address, since, until=float("inf")):
        """When the board sent from that address, between the two times."""
        return [at for at, source in self.sources if source == address and since <= at < until]


# ---------------------------------------------------------------------------
# The board
# ---------------------------------------------------------------------------

def status(host, timeout=4):
    return parse_kv(base.admin(host, "status", timeout=timeout) or "")


def address_of_the_board(timeout):
    return status(CLIENT_IP, timeout).get("ipv4")


def leases_acquired():
    value = parse_kv(base.admin(CLIENT_IP, "metrics", timeout=4)
                     or "").get("net.dhcp_leases_acquired", "")
    return int(value) if value.isdigit() else None


class Beside:
    """`function` in a thread of its own: the pump goes on and stamps each message when it arrives."""

    def __init__(self, function, *arguments):
        self.result = None
        self.thread = threading.Thread(
            target=self._run, args=(function, arguments), daemon=True)
        self.thread.start()

    def _run(self, function, arguments):
        self.result = function(*arguments)

    def wait(self):
        self.thread.join(timeout=60)
        return self.result


def end_the_lease(host):
    """The device's lease is over now. Its reply does not come back: the address goes with the lease."""
    Beside(base.admin, host, "fault dhcp_expire 1")


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------

def messages(server, since):
    return list(zip(server.at[since:], server.log[since:], server.messages[since:]))


def questions(server, since):
    """When the device asked for the address it had (INIT-REBOOT)."""
    return [at for at, entry, message in messages(server, since) if is_lease_question(entry, message)]


def discovers(server, since):
    return [at for at, entry, _ in messages(server, since) if entry[0] == DISCOVER]


def lease_comes_back(server, seconds=LONGEST_WAIT):
    """The device has the test's address within that time, and what it says it has."""
    has = None
    deadline = base.time.monotonic() + seconds
    while base.time.monotonic() < deadline and has != CLIENT_IP:
        server.pump(2)
        has = address_of_the_board(3)
    return has


def gaps(times):
    return " ".join(f"{b - a:.1f}" for a, b in zip(times, times[1:]))


def board_takes_the_link(server, port, host):
    """The device leaves its network for ours: its cable drops, its old address is refused, it starts over."""
    dropping = Beside(port.drop)
    server.pump(30, until=lambda s: bool(s.log))
    why = dropping.wait()
    if why is not None:
        note(f"the link was not dropped: {why}")
        if not server.log and status(host).get("ipv4") == host:
            end_the_lease(host)
            server.pump(15, until=lambda s: bool(s.log))
    record("board-takes-the-link", bool(server.log),
           f"{len(server.log)} DHCP message(s) after its old network went")
    return why is None


def nobody_answers(server):
    """The lease is taken away and the server is silent: the client's own schedule, and one lease at its end."""
    leases = leases_acquired()
    if not record("silent-server-counter", leases is not None, f"net.dhcp_leases_acquired = {leases}"):
        return
    server.policy = "silent"
    mark = len(server.log)
    end_the_lease(CLIENT_IP)
    note("the server is silent and the lease is gone; watching five DISCOVERs, about a minute")
    server.pump(80, until=lambda s: len(discovers(s, mark)) >= 5)
    asked = discovers(server, mark)
    record("silent-server-is-asked", len(asked) >= 5,
           f"{len(asked)} DISCOVER, {gaps(asked)} s apart")
    steps = [b - a for a, b in zip(asked, asked[1:])]
    record("silent-server-schedule", len(steps) >= 4
           and all(abs(step - want) <= JITTER for step, want in zip(steps, (4, 8, 16, 32))),
           f"{gaps(asked)} s (want 4 8 16 32, +-1 each)")
    server.policy = "ack"
    has = lease_comes_back(server)
    record("silent-server-answers-again", has ==
           CLIENT_IP, f"ip={has} once the server answered")
    now = leases_acquired()
    record("silent-server-one-lease", now == leases + 1,
           f"net.dhcp_leases_acquired {leases} -> {now}")


def cable_drops(server, port, link):
    """The address goes with the link, and is asked for when the link is back."""
    leases = leases_acquired()
    if not record("held-lease-counters", leases is not None, f"net.dhcp_leases_acquired = {leases}"):
        return

    # ---- the server acknowledges ----
    mark, before = len(server.log), port.drops()
    dropping = Beside(port.drop)
    note("the link drops and comes back; the server acknowledges")
    server.pump(40, until=lambda s: bool(questions(s, mark)))
    why = dropping.wait()
    server.pump(5)
    has = lease_comes_back(server, 20)
    asked, restarted = questions(server, mark), discovers(server, mark)
    moved = (port.drops() or 0) - (before or 0)
    record("held-lease-link-dropped", why is None,
           why or f"the port's own link changed {moved} time(s)")
    record("held-lease-is-asked-for", bool(asked),
           "a REQUEST for the address held: option 50, no server named, 'ciaddr' zero, to everyone from 0.0.0.0"
           if asked else f"no such REQUEST ({len(server.log) - mark} DHCP message(s) seen)")
    record("held-lease-acknowledged-once", 1 <= len(asked) <= max(1, moved // 2) and not restarted,
           f"{len(asked)} question(s), {len(restarted)} DISCOVER")
    record("held-lease-kept", has == CLIENT_IP, f"ip={has} after the question")

    # ---- nobody acknowledges ----
    leases = leases_acquired()
    server.policy = "silent"
    mark = len(server.log)
    dropping = Beside(port.drop)
    note("the same with a silent server; watching for 32 s from the question")
    server.pump(40, until=lambda s: bool(questions(s, mark)))
    server.pump(32)
    why = dropping.wait()
    silent_until = base.time.monotonic()
    asked, restarted = questions(server, mark), discovers(server, mark)
    record("held-lease-unanswered-asked-once", why is None and 1 <= len(asked) <= 2,
           why or f"{len(asked)} question(s) (section 3.2: silence is an answer to it)")
    after = [at for at in restarted if asked and at > asked[-1]]
    record("held-lease-unanswered-starts-over",
           len(after) >= 3 and abs(after[0] - asked[-1] - 4) <= JITTER,
           f"{len(after)} DISCOVER" + (f", the first {after[0] - asked[-1]:.1f} s after the question (want 4 +-1)"
                                       if after else ""))
    used = link.used(CLIENT_IP, asked[-1], silent_until) if asked else []
    record("held-lease-not-used-meanwhile", bool(asked) and not used,
           f"{len(used)} frame(s) from {CLIENT_IP} while nobody had acknowledged it")
    server.policy = "ack"
    has = lease_comes_back(server)
    record("held-lease-answers-again", has == CLIENT_IP,
           f"ip={has} once the server answered")
    now = leases_acquired()
    record("held-lease-one-lease", None not in (now, leases) and now == leases + 1,
           f"net.dhcp_leases_acquired {leases} -> {now}")


def server_goes_and_returns(server, link):
    """Nobody answers until the lease is over. The client that found this held its address for ever: the expiry was
    looked at in the one state a client whose renewal goes unanswered has left."""
    has, leases = address_of_the_board(4), leases_acquired()
    if not record("gone-server-lease-held", has == CLIENT_IP and leases is not None,
                  f"ip={has}, net.dhcp_leases_acquired = {leases}"):
        return
    server.policy = "silent"
    mark = len(server.log)
    # RFC 2131 section 4.4.5: the lease counts from the REQUEST that was acknowledged.
    over = server.seen_at(REQUEST)[-1] + LEASE_SECONDS
    note(
        f"nobody answers from here on; the lease has {over - base.time.monotonic():.0f} s left")
    server.pump(over + 20 - base.time.monotonic())
    asked = [(at, entry) for at, entry, message in messages(server, mark)
             if entry[0] == REQUEST and message["ciaddr"] == CLIENT_IP]
    renewals = [at for at, entry in asked if entry[1]
                == SERVER_IP and not entry[2]]
    rebindings = [at for at, entry in asked if entry[2]]
    restarted = [at for at in discovers(server, mark) if at > over - 1]
    record("gone-server-asks-on", bool(renewals and rebindings and restarted) and renewals[0] < rebindings[0],
           f"{len(renewals)} renewal(s) by unicast, {len(rebindings)} rebinding(s) by broadcast, then "
           f"{len(restarted)} DISCOVER")
    late = link.used(CLIENT_IP, over + 1)
    record("gone-server-ends-the-lease", not late,
           f"{len(late)} frame(s) from {CLIENT_IP} after its lease was over"
           + (f", the last {late[-1] - over:.1f} s after" if late else ""))
    server.policy = "ack"
    has = lease_comes_back(server)
    record("gone-server-lease-again-by-itself", has ==
           CLIENT_IP, f"ip={has} once a server answered")
    now = leases_acquired()
    record("gone-server-no-restart", now == leases + 1,
           f"net.dhcp_leases_acquired {leases} -> {now} (a device that restarted counts from 0)")


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

def stop_on_signals():
    def stop(number, _frame):
        raise Stopped(signal.Signals(number).name)
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, stop)


def ignore_signals():
    """While the port is given back: a second Ctrl-C must not leave it half done."""
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, signal.SIG_IGN)


def restore():
    """What a killed run left goes: the test's profile, and with it a port that no longer negotiates (one that is
    forced without that profile is somebody else's test). (all put back, whether there was anything)"""
    if not leftovers():
        return True, False
    note("a run before this one was killed: its profile goes, the former one comes back")
    ok = put_back()
    for link in ip_json("-4", "addr", "show"):
        cable = any(a["local"].startswith(net) for a in link.get("addr_info", [])
                    for net, way in LAB.items() if way == "cable")
        if cable and os.path.exists(f"{HOST_LINK_STATE}/{link['ifname']}"):
            note("... and its port negotiates again")
            ok = Port(link["ifname"]).negotiate_again() is None and ok
    return ok, True


def checks(server, port, link, host, quick):
    can_drop = board_takes_the_link(server, port, host)
    if not base.lease_phases(server, address_of_the_board, quick) or quick:
        return can_drop
    nobody_answers(server)
    if can_drop:
        cable_drops(server, port, link)
    server_goes_and_returns(server, link)
    return can_drop


def run(host, name, quick=False):
    ok, found = restore()
    if not ok:
        print("    [FAIL] what a killed run left could not be put back")
        return 1
    identity = status(host, 5)
    # After a killed run the device may still be on its way back: a lease of the test's lasts a minute.
    until = base.time.monotonic() + (120 if found else 0)
    while not identity and base.time.monotonic() < until:
        base.time.sleep(2)
        identity = status(host, 5)
    board_mac = identity.get("mac", "").lower()
    if len(board_mac) != 17:
        print("    [FAIL] the admin port did not answer")
        return 1
    port = Port(name)
    complete, stopped = False, None
    stop_on_signals()
    try:
        port.check(host, board_mac)
        sock, mac = base.raw.open_packet(name), base.host_mac(name)
        if sock is None or mac is None:
            note("no AF_PACKET socket; run sudo ./scripts/enable_raw_tests.sh")
            return SKIPPED
        port.take()
        record("test-link-up", True,
               f"{name}: we are {SERVER_IP}, no DHCP server but this one")
        link = LinkSocket(sock, bytes.fromhex(board_mac.replace(":", "")))
        link.drain()
        server = base.Server(link, mac)
        complete = checks(server, port, link, host, quick)
        # A REQUEST after an OFFER names the server it took (option 54).
        others = {message["server_id"]
                  for message in server.messages} - {None, SERVER_IP}
        if others:
            record("only-our-server", False, f"the device took an offer of {', '.join(sorted(others))}: another DHCP "
                   "server is on this link, and no result above means anything")
    except Refused as error:
        note(f"refused: {error}")
        return REFUSED
    except Stopped as error:
        stopped = str(error)
        note(f"stopped by {stopped}")
    finally:
        ignore_signals()
        if port.before is not None:
            # The device still has our address: its lease ends now, not up to a minute from now.
            if address_of_the_board(3) == CLIENT_IP:
                end_the_lease(CLIENT_IP)
                base.time.sleep(0.5)
            same, wrong = port.give_back()
            deadline = base.time.monotonic() + 120
            has = None
            while base.time.monotonic() < deadline and has != host:
                base.time.sleep(2)
                has = status(host).get("ipv4")
            record("returns-to-its-network", same and has == host,
                   f"device at {has}, the port " + ("as before" if same else f"NOT as before: {wrong}"))
    passed = sum(1 for _, ok, _ in base.results if ok)
    print(f"\n  --> {passed}/{len(base.results)} passed")
    if stopped is not None or passed != len(base.results):
        return 1
    return 0 if complete else SKIPPED


# ---------------------------------------------------------------------------
# Self-test: the whole run against a made-up machine and a made-up device, on a clock of its own
# ---------------------------------------------------------------------------

FORMER, OTHER = "0f0f-former", "0a0a-other"


class MadeWorld:
    """This machine (nmcli, ip, ss, ping, sudo), the cable, the lab's DHCP server, the device's client, the clock."""

    MAC, HOST_MAC, HOME = "de:ad:be:ef:00:04", "02:00:00:00:00:01", "10.45.0.68"

    def __init__(self, **faults):
        self.faults = faults
        self.now = 1000.0
        self.profiles = {FORMER: "somebody's own name", OTHER: "another"}
        self.memory_only = set()
        self.active = FORMER
        self.settings = "ipv4.method:shared"
        self.commands = []
        self.changes = 10
        self.frames = []            # on their way to the packet socket
        self.timeout = 0.5
        # the device's client
        self.ip, self.kept, self.leases = self.HOME, None, 1
        self.lease = (self.now, 3600.0)     # since when, how long
        self.timer = None                   # (when, what)
        self.interval = 4
        self.asked = self.now
        self.xid = 1
        if "leftover" in faults:
            self.profiles["left"] = PROFILE + FORMER
            self.active = "left"

    # ---- the clock ----
    def monotonic(self):
        return self.now

    time = monotonic

    def sleep(self, seconds):
        until = self.now + seconds
        while self.step(until):
            pass

    def step(self, until):
        """The device's next event up to then, if there is one; the clock is there afterwards."""
        due = [self.timer] if self.timer else []
        if self.ip:
            since, lasts = self.lease
            if not self.timer:
                due.append((since + lasts * 0.47, "renew"))
            if not self.faults.get("never_expires"):
                due.append((since + lasts, "expire"))
        due = [entry for entry in due if entry[0] <= until]
        if not due:
            self.now = max(self.now, until)
            return False
        at, what = min(due)
        self.now = max(self.now, at)
        getattr(self, "on_" + what)()
        return True

    # ---- the packet socket ----
    def settimeout(self, seconds):
        self.timeout = seconds

    def recv(self, _size):
        if self.timeout < 0.05:
            raise TimeoutError   # drain()
        if self.now >= self.faults.get("stopped_at", float("inf")):
            raise self.faults["by"]
        until = self.now + self.timeout
        while not self.frames:
            if not self.step(until):
                raise TimeoutError
        return self.frames.pop(0)

    def send(self, frame):
        if self.profiles.get(self.active, "").startswith(PROFILE):
            self.answer(base.parse_dhcp4(frame[42:]))

    # ---- the device ----
    def say(self, kind, *options, source="0.0.0.0", to=None):
        self.xid += kind == DISCOVER
        ciaddr = source if to or source != "0.0.0.0" else "0.0.0.0"
        packet = struct.pack("!BBBBIHH4s4s4s4s16s64s128s4s", 1, 1, 6, 0, self.xid, 0, 0x8000,
                             socket.inet_aton(ciaddr), b"", b"", b"", bytes.fromhex(
                                 self.MAC.replace(":", "")),
                             b"", b"", base.MAGIC_COOKIE) + build_options([(OPT_MSG_TYPE, bytes([kind])), *options])
        frame = base.udp4_frame(bytes.fromhex(self.MAC.replace(":", "")),
                                bytes.fromhex(self.HOST_MAC.replace(
                                    ":", "")) if to else BROADCAST_MAC,
                                source, to or "255.255.255.255", CLIENT_PORT, SERVER_PORT, packet)
        if self.active != FORMER:
            self.frames.append(frame)
        # The lab's own server: on the former profile, and where the test's did not get rid of it. An address of
        # another network is no business of its.
        message = base.parse_dhcp4(packet)
        wanted = message["options"].get(
            OPT_REQUESTED_IP, socket.inet_aton(self.HOME))
        if (self.active == FORMER or self.faults.get("two_servers")) and wanted == socket.inet_aton(self.HOME):
            self.answer({"type": OFFER if kind == DISCOVER else ACK, "yiaddr": self.HOME, "xid": message["xid"],
                         "server_id": "10.45.0.1", "options": {OPT_LEASE_TIME: struct.pack("!I", 3600)}})

    def begin(self, kept=None):
        self.ip, self.kept, self.interval = None, None if self.faults.get(
            "no_question") else kept, 4
        self.timer = (self.now + 0.2,
                      "question") if self.kept else (self.now + 1, "discover")

    def on_question(self):
        self.asked, self.interval = self.now, 8
        self.timer = (
            self.now + 4, "question" if self.faults.get("question_repeated") else "discover")
        if self.faults.get("uses_address"):
            self.frames.append(base.udp4_frame(bytes.fromhex(self.MAC.replace(":", "")), BROADCAST_MAC, self.kept,
                                               "224.0.0.251", 5353, 5353, b""))
        self.say(REQUEST, (OPT_REQUESTED_IP, socket.inet_aton(self.kept)))

    def on_discover(self):
        self.timer = (self.now + self.interval, "discover")
        self.interval = 4 if self.faults.get(
            "no_backoff") else min(64, 2 * self.interval)
        self.say(DISCOVER)

    def on_renew(self, copies=0):
        rebinding = self.now >= self.lease[0] + self.lease[1] * \
            0.85 and not self.faults.get("never_rebinds")
        self.asked = self.now
        self.timer = (self.now + 8, "renew")
        self.say(REQUEST, source=self.ip,
                 to=None if rebinding or self.faults.get("renews_by_broadcast") else SERVER_IP)

    def on_expire(self):
        self.begin()

    def on_commit(self):
        self.ip, self.timer, self.leases = self.granted, None, self.leases + 1
        if self.faults.get("restarts_at") and self.now > self.faults["restarts_at"]:
            self.leases, self.faults = 1, {}

    def answer(self, reply):
        if reply["type"] == NAK:
            if not self.faults.get("ignores_nak") or not self.ip:
                self.begin()
        elif reply["type"] == OFFER:
            self.asked, self.timer = self.now, (self.now + 4, "discover")
            self.say(REQUEST, (OPT_SERVER_ID, socket.inet_aton(reply["server_id"])),
                     (OPT_REQUESTED_IP, socket.inet_aton(reply["yiaddr"])))
        elif self.timer and self.timer[1] != "commit":
            self.granted = reply["yiaddr"]
            self.lease = (self.asked, float(struct.unpack(
                "!I", reply["options"][OPT_LEASE_TIME])[0]))
            if self.ip:
                self.on_commit()
            else:
                self.timer = (self.now + 1, "commit")

    def link_dropped(self):
        self.changes += 2
        self.begin(self.ip or self.kept)

    def admin(self, host, command, timeout=8.0):
        if host != self.ip:
            self.sleep(timeout)
            return None
        if command == "fault dhcp_expire 1":
            self.begin()
            return None
        return {"status": f"ipv4 {self.ip}\nmac {self.MAC}\n",
                "metrics": f"net.dhcp_leases_acquired {self.leases}\n",
                "services": "dns_started 1\ndns_resolved 0\nmdns_started 1\n"}[command]

    # ---- the machine ----
    def run(self, command, timeout=30):
        self.commands.append(command)
        said = getattr(self, "do_" + command[0])(command[1:])
        return subprocess.CompletedProcess(command, 0 if said is not None else 1, said or "", "")

    def up(self, profile):
        if profile not in self.profiles or profile == FORMER and self.faults.get("former_stays_down"):
            return None
        self.active = profile
        return ""

    def do_nmcli(self, words):
        text = " ".join(words)
        if text == "-g UUID,NAME connection show":
            return "".join(f"{uuid}:{name}\n" for uuid, name in self.profiles.items())
        if text.startswith("-g GENERAL.CON-UUID device show"):
            return self.active + "\n"
        if text.startswith("-g connection.interface-name connection show uuid"):
            return "lab0\n" if words[-1] in self.profiles else None
        if "connection show uuid" in text:
            return f"connection.timestamp:{self.now}\n{self.settings}\n"
        if "connection up uuid" in text:
            return self.up(words[words.index("uuid") + 1]) if words[-2:] == ["ifname", "lab0"] else None
        if text.startswith("connection delete uuid"):
            if self.active == words[-1]:
                self.active = ""
            return "" if self.profiles.pop(words[-1], None) else None
        if text.startswith("connection add save no") and "autoconnect no" in text \
                and "ipv4.method manual" in text and not self.faults.get("no_profile"):
            self.profiles["own"] = words[words.index("con-name") + 1]
            if self.faults.get("changes_the_former"):
                self.settings = "ipv4.method:manual"
            return "added\n"
        return None

    def do_ip(self, words):
        text = " ".join(words)
        address = self.faults.get("address", "10.45.0.1")
        if "addr show" in text:
            return json.dumps([{"ifname": "lab0", "addr_info": [{"local": address, "prefixlen": 24}]}])
        if "route show default" in text:
            return json.dumps([{"dev": self.faults.get("default_route", "home0")}])
        if "route get" in text:
            return json.dumps([{"dev": self.faults.get("reached_through", "lab0")}])
        if "neigh show" in text:
            return json.dumps([{"dst": self.HOME, "lladdr": self.MAC},
                               {"dst": "10.45.0.90", "lladdr": "02:00:00:00:00:77"}])
        return json.dumps([{"address": self.HOST_MAC}])

    def do_ss(self, _words):
        return self.faults.get("connections", "")

    def do_ping(self, _words):
        return "" if self.faults.get("second_station") else None

    def do_sudo(self, words):
        if "forced" in words:
            if self.faults.get("no_forced"):
                return None
            self.link_dropped()
        return ""


class MadeBeside:
    """Beside, without a thread: what it does has happened when it returns."""

    def __init__(self, function, *arguments):
        self.result = function(*arguments)

    def wait(self):
        return self.result


def made_run(quick=False, host=MadeWorld.HOME, **faults):
    """(exit status, the checks that failed, how many there were, the world afterwards)."""
    world = MadeWorld(**faults)
    base.results.clear()
    raw = mock.Mock(open_packet=lambda _name: world)
    with mock.patch.multiple(base, time=world, run=world.run, admin=world.admin, raw=raw,
                             host_mac=lambda _name: bytes.fromhex(world.HOST_MAC.replace(":", ""))), \
            mock.patch.multiple(sys.modules[__name__], Beside=MadeBeside, HOST_LINK_STATE="/nonexistent",
                                read_number=lambda path: 1 if path.endswith(
                                    "/carrier") else world.changes,
                                stop_on_signals=lambda: None, ignore_signals=lambda: None), \
            mock.patch("builtins.print"):
        try:
            code = run(host, "lab0", quick)
        except (RuntimeError, KeyboardInterrupt) as error:
            code = type(error).__name__
    return code, sorted(name for name, ok, _ in base.results if not ok), len(base.results), world


def self_test():
    failures = []

    def expect(what, got, wanted):
        if got != wanted:
            failures.append(f"{what}: {got!r}, expected {wanted!r}")

    def as_before(world):
        return world.active == FORMER and sorted(world.profiles) == sorted((FORMER, OTHER))

    code, failed, count, world = made_run()
    expect("a good run", (code, failed, count,
           as_before(world)), (0, [], 33, True))
    code, failed, count, world = made_run(leftover=True)
    expect("a run after a killed one", (code, failed,
           count, as_before(world)), (0, [], 33, True))
    for left, wanted in (({"leftover": True}, [["down", "lab0"]]), ({}, [])):
        world = MadeWorld(**left)
        with mock.patch.multiple(base, time=world, run=world.run), mock.patch("builtins.print"), \
                mock.patch("os.path.exists", lambda _path: True):
            ok, found = restore()
        expect("a forced port is a killed run's only beside its profile",
               (ok, found, as_before(world), [
                c[-2:] for c in world.commands if c[0] == "sudo"]),
               (True, bool(left), True, wanted))

    # Each fault of the device's client, and the checks it has to fail (others may fail with them).
    for fault, wanted in (
            ("renews_by_broadcast",
             "renew-is-unicast"), ("ignores_nak", "nak-rediscovers"),
            ("no_backoff", "silent-server-schedule"), ("never_expires",
                                                       "gone-server-ends-the-lease"),
            ("never_rebinds", "gone-server-asks-on"), ("no_question",
                                                       "held-lease-is-asked-for"),
            ("question_repeated", "held-lease-unanswered-starts-over"),
            ("uses_address", "held-lease-not-used-meanwhile"), ("two_servers", "only-our-server")):
        code, failed, _, world = made_run(**{fault: True})
        expect(fault, (code, wanted in failed, as_before(world)), (1, True, True))
    code, failed, _, _ = made_run(restarts_at=1350)
    expect("a device that restarts while nobody answers",
           (code, "gone-server-no-restart" in failed), (1, True))

    # The port is given back on every way out.
    for by in (Stopped("SIGTERM"), RuntimeError("a mistake of this script"), KeyboardInterrupt()):
        for at in (1001, 1060, 1200, 1300):
            code, _, _, world = made_run(stopped_at=at, by=by)
            expect(f"{type(by).__name__} at {at}", (code, as_before(world)),
                   (1 if isinstance(by, Stopped) else type(by).__name__, True))
    code, failed, _, _ = made_run(former_stays_down=True)
    expect("the former profile does not come up",
           (code, failed), (1, ["returns-to-its-network"]))
    code, failed, _, _ = made_run(changes_the_former=True)
    expect("the former profile is changed",
           (code, failed), (1, ["returns-to-its-network"]))
    code, failed, _, world = made_run(no_forced=True)
    expect("a link that cannot be dropped is a gap, not a pass",
           (code, failed, as_before(world)), (SKIPPED, [], True))

    # A port that is not for this test: nothing is changed on it.
    for what, faults in (("the probe's network", {"address": "10.42.0.1"}),
                         ("the home network", {"address": "192.0.2.7"}),
                         ("a default route", {"default_route": "lab0"}), ("another port", {
                             "reached_through": "lab1"}),
                         ("a second station", {"second_station": True}), ("a connection", {
                             "connections": "0 0 a b\n"}),
                         ("the other lab port's board", {"address": "10.43.0.1"})):
        code, _, _, world = made_run(**faults)
        changed = [c for c in world.commands if c[0] ==
                   "sudo" or {"add", "up", "delete"} & set(c)]
        expect(f"refused: {what}", (code, changed), (REFUSED, []))
    code, _, _, world = made_run(no_profile=True)
    expect("NetworkManager refuses the profile",
           (code, as_before(world)), (REFUSED, True))

    # The signals themselves.
    before = {number: signal.getsignal(number) for number in (
        signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        for number in before:
            stop_on_signals()
            try:
                signal.raise_signal(number)
                failures.append(f"{number!r} did not stop the run")
            except Stopped as error:
                expect("the signal's name", str(error),
                       signal.Signals(number).name)
            ignore_signals()
            signal.raise_signal(number)
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)

    for line in failures:
        print(f"net_dhcp_client_wired: {line}")
    print(
        f"net_dhcp_client_wired: {'FAILED' if failures else 'ok'} (self-test)")
    return 1 if failures else 0


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--self-test", action="store_true")
    what.add_argument("--restore", action="store_true",
                      help="put back what a killed run left, and nothing else")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    ok, found = restore()
    print("net_dhcp_client_wired: " +
          ("NOT put back" if not ok else "put back" if found else "nothing was left"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
