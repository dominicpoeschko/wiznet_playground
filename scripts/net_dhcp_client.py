#!/usr/bin/env python3
"""The device's DHCP CLIENT, driven by a server this host controls completely.

    ./scripts/net_dhcp_client.py 192.168.1.186
    ./scripts/net_dhcp_client.py 192.168.1.186 --quick     # skip the NAK phase
    ./scripts/net_dhcp_client.py 192.168.1.186 --wifi-dev wlan0
    ./scripts/net_dhcp_client.py 10.45.0.65 --wired-port enp6s0f0    # a board on a cable: net_dhcp_client_wired.py

WHY THIS EXISTS

`net_dhcp_server.py` covers the device SERVING addresses. Nothing covered the
device TAKING one, and the client has its own bug history - two of them found by
reading the code rather than by any test:

  * the renewal was sent BROADCAST although the comment beside it said unicast,
  * lease expiry became unreachable once renewal had begun.

Neither is visible from "the board has an address": a client that renews by
broadcast still works perfectly on a quiet link, and a lease that never expires
looks exactly like one that keeps being renewed. Catching either needs a server
that decides WHEN to answer, WHAT to answer, and when to refuse - so this host
becomes that server rather than borrowing the LAN's.

That is also why it does not run on the device's normal network: two DHCP
servers on one link is legal and the client picks whichever answers, so the
result would depend on a race with the real one. Instead the host raises an
access point with NO DHCP server of its own (`ipv4.method manual`, so
NetworkManager starts no dnsmasq), tells the device to join it through the
portal, and answers every DHCP packet itself.

WHAT IT PROVES

  acquire            DISCOVER -> OFFER -> REQUEST -> ACK, and the device
                     actually installs the address we chose.
  renew-is-unicast   at T1 the REQUEST arrives addressed TO US - not broadcast.
                     This is the 2026-08-12 bug, and a broadcast renewal passes
                     every other test in this repository.
  renew-keeps-lease  an ACKed renewal leaves the address unchanged.
  nak-rediscovers    a NAKed renewal sends the client back to DISCOVER rather
                     than leaving it wedged on an address the server rejected.

Prerequisites: the raw helper (`sudo ./scripts/enable_raw_tests.sh`) and a free
WiFi interface. Without either it SKIPs and says why. A wired build needs
--wired-port, the host's port of the board's cable (the CH390's or the T1S
segment's, no other): net_dhcp_client_wired.py takes the port over, runs the same
checks on it and gives it back. Without that option a wired build is a SKIP - no
suite takes a port from its network unasked.
"""

import argparse
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import net_rawtest as raw                                             # noqa: E402
from wifi_settings import access_point                               # noqa: E402
from net_dhcp_server import (                                         # noqa: E402
    BROADCAST_MAC, MAGIC_COOKIE, OPT_DNS, OPT_END, OPT_LEASE_TIME, OPT_MSG_TYPE,
    OPT_REQUESTED_IP, OPT_ROUTER, OPT_SERVER_ID, OPT_SUBNET, build_options, parse_dhcp4,
)
from net_switch import (                                              # noqa: E402
    GREEN, RED, RESET, YELLOW, admin, parse_kv, portal_status, run, wifi_device,
)

SERVER_PORT, CLIENT_PORT = 67, 68
DISCOVER, OFFER, REQUEST, DECLINE, ACK, NAK, RELEASE = 1, 2, 3, 4, 5, 6, 7

AP_SSID = "pico-dhcp-test"
# The device's own access point (--wifi-credentials), for its recovery: (ssid, passphrase), empty without a file.
OWN_AP = ("", "")
AP_CON = "pico-dhcp-test"
AP_CHANNEL = 6
SERVER_IP = "10.42.5.1"
CLIENT_IP = "10.42.5.50"
SUBNET = "255.255.255.0"

# Short, so T1 (half the lease) arrives inside a test rather than inside a
# coffee break. Not shorter: a client is entitled to treat an absurd lease as
# nonsense, and this suite is not the place to find out where that line is.
LEASE_SECONDS = 60

# Exit status for "could not run here, tested nothing". run_all.sh lists it as
# a skip. It used to be 0, and a wired build was reported as passing this
# suite without a single frame being sent.
SKIPPED = 3

results = []


def record(name, ok, detail=""):
    results.append((name, ok, detail))
    tag = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
    print(f"    [{tag}] {name:<22} {detail}")
    return ok


def note(text):
    print(f"    [{YELLOW}NOTE{RESET}] {text}")


# ---------------------------------------------------------------------------
# Wire
# ---------------------------------------------------------------------------

def checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\0"
    total = sum(struct.unpack("!%dH" % (len(data) // 2), data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return (~total) & 0xFFFF


def udp4_frame(src_mac, dst_mac, src_ip, dst_ip, src_port, dst_port, payload):
    udp = struct.pack("!HHHH", src_port, dst_port,
                      8 + len(payload), 0) + payload
    ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 0, 0, 64,
                     socket.IPPROTO_UDP, 0,
                     socket.inet_aton(src_ip), socket.inet_aton(dst_ip))
    ip = ip[:10] + struct.pack("!H", checksum(ip)) + ip[12:]
    return dst_mac + src_mac + b"\x08\x00" + ip + udp


def dissect(frame: bytes):
    """(eth_dst, ip_src, ip_dst, dhcp) for a DHCP frame, else None."""
    if len(frame) < 14 or frame[12:14] != b"\x08\x00":
        return None
    eth_dst, eth_src = frame[0:6], frame[6:12]
    ip = frame[14:]
    if len(ip) < 20 or (ip[0] >> 4) != 4 or ip[9] != socket.IPPROTO_UDP:
        return None
    ihl = (ip[0] & 0x0F) * 4
    udp = ip[ihl:]
    if len(udp) < 8:
        return None
    sport, dport, length = struct.unpack("!HHH", udp[0:6])
    if (sport, dport) != (CLIENT_PORT, SERVER_PORT):
        return None
    payload = udp[8:max(8, length)]
    if len(payload) < 240 or payload[236:240] != MAGIC_COOKIE:
        return None
    return eth_src, eth_dst, socket.inet_ntoa(ip[12:16]), socket.inet_ntoa(ip[16:20]), \
        parse_dhcp4(payload)


def build_reply(msg_type, request, server_mac, *, yiaddr, lease):
    options = [
        (OPT_MSG_TYPE, bytes([msg_type])),
        (OPT_SERVER_ID, socket.inet_aton(SERVER_IP)),
    ]
    if msg_type != NAK:
        options += [
            (OPT_LEASE_TIME, struct.pack("!I", lease)),
            (OPT_SUBNET, socket.inet_aton(SUBNET)),
            (OPT_ROUTER, socket.inet_aton(SERVER_IP)),
            (OPT_DNS, socket.inet_aton(SERVER_IP)),
        ]
    packet = struct.pack(
        "!BBBBIHH4s4s4s4s16s64s128s4s",
        2, 1, 6, 0,                                   # BOOTREPLY, Ethernet
        request["xid"], 0, 0,
        b"\0" * 4,
        socket.inet_aton(yiaddr if msg_type != NAK else "0.0.0.0"),
        b"\0" * 4, b"\0" * 4,
        request["chaddr"] + b"\0" * 10,
        b"\0" * 64, b"\0" * 128, MAGIC_COOKIE,
    )
    return packet + build_options(options)


class Server:
    """A DHCP server whose behaviour each phase of the test dictates."""

    def __init__(self, sock, server_mac):
        self.sock = sock
        self.mac = server_mac
        self.policy = "ack"      # or "nak", or "silent"
        self.lease = LEASE_SECONDS
        self.log = []            # (kind, dst_ip, eth_broadcast, src_ip)
        self.at = []             # time.monotonic() of each entry of `log`
        self.messages = []       # the message of each entry of `log`, as parse_dhcp4 gives it

    def pump(self, seconds, until=None):
        """Serve for `seconds`, or until `until(self)` is true."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if until and until(self):
                return True
            self.sock.settimeout(
                max(0.05, min(0.5, deadline - time.monotonic())))
            try:
                frame = self.sock.recv(4096)
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                return False
            got = dissect(frame)
            if got is None:
                continue
            eth_src, eth_dst, ip_src, ip_dst, msg = got
            if eth_src == self.mac or msg is None:
                continue

            kind = msg["type"]
            self.log.append((kind, ip_dst, eth_dst == BROADCAST_MAC, ip_src))
            self.at.append(time.monotonic())
            self.messages.append(msg)
            if self.policy == "silent":
                continue
            if kind == DISCOVER:
                self.send(build_reply(OFFER, msg, self.mac,
                                      yiaddr=CLIENT_IP, lease=self.lease), msg, eth_src)
            elif kind == REQUEST:
                # INIT-REBOOT: a client new on this link asks for the address it had on the last one. RFC 2131
                # section 4.3.2: the server SHOULD answer NAK "if the requested IP address is incorrect, or is on
                # the wrong network" - the client then starts over with a DISCOVER.
                options = msg["options"]
                foreign = (OPT_SERVER_ID not in options and msg["ciaddr"] == "0.0.0.0"
                           and options.get(OPT_REQUESTED_IP) != socket.inet_aton(CLIENT_IP))
                reply = NAK if self.policy == "nak" or foreign else ACK
                self.send(build_reply(reply, msg, self.mac,
                                      yiaddr=CLIENT_IP, lease=self.lease), msg, eth_src)
        return until(self) if until else True

    def send(self, packet, request, client_mac):
        # BROADCAST, at both layers, and not because it is tidy.
        #
        # A client in SELECTING has no address yet. Unicasting the OFFER to the
        # address being offered means the device's IP layer sees a packet for an
        # address it does not own and drops it before DHCP ever sees it - which
        # is not a hang or an error, it is simply eight DISCOVERs and no REQUEST,
        # exactly as if the server were absent. RFC 2131 4.1 says to honour the
        # client's BROADCAST flag; broadcasting unconditionally is a superset of
        # that and is safe here, because this link has exactly one client on it.
        frame = udp4_frame(self.mac, BROADCAST_MAC, SERVER_IP, "255.255.255.255",
                           SERVER_PORT, CLIENT_PORT, packet)
        try:
            self.sock.send(frame)
        except OSError:
            pass

    def seen(self, kind):
        return [e for e in self.log if e[0] == kind]

    def seen_at(self, kind):
        """When each message of that kind arrived (time.monotonic())."""
        return [at for e, at in zip(self.log, self.at) if e[0] == kind]


# ---------------------------------------------------------------------------
# The link
# ---------------------------------------------------------------------------

def ap_up(dev, passphrase):
    """An access point with NO DHCP server of its own.

    `nmcli device wifi hotspot` would give ipv4.method=shared, which starts
    dnsmasq - and then two servers answer every DISCOVER and the test measures a
    race. `manual` gives the interface an address and nothing else, which is
    exactly what is wanted: this script is the only server on the link.
    """
    run(["nmcli", "con", "delete", AP_CON], timeout=30)
    made = run(["nmcli", "con", "add", "type", "wifi", "ifname", dev,
                "con-name", AP_CON, "autoconnect", "no", "ssid", AP_SSID,
                "802-11-wireless.mode", "ap",
                "802-11-wireless.band", "bg",
                "802-11-wireless.channel", str(AP_CHANNEL),
                "wifi-sec.key-mgmt", "wpa-psk",
                "wifi-sec.psk", passphrase,
                "ipv4.method", "manual",
                "ipv4.addresses", f"{SERVER_IP}/24",
                "ipv6.method", "ignore"], timeout=60)
    if made is None or made.returncode != 0:
        return False, (made.stderr.strip() if made else "nmcli con add timed out")
    up = run(["nmcli", "con", "up", AP_CON], timeout=90)
    if up is None or up.returncode != 0:
        return False, (up.stderr.strip() if up else "nmcli con up timed out")
    return True, None


def ap_down():
    run(["nmcli", "con", "down", AP_CON], timeout=30)
    run(["nmcli", "con", "delete", AP_CON], timeout=30)


def seen_on_air(ssid, seconds):
    """Scan for `seconds`; True as soon as a network of that name is listed."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        run(["nmcli", "dev", "wifi", "rescan"], timeout=30)
        listed = run(["nmcli", "-t", "-f", "SSID",
                     "dev", "wifi", "list"], timeout=30)
        if ssid in (listed.stdout if listed else "").splitlines():
            return True
        time.sleep(3)
    return False


def network_goes_and_returns(dev, passphrase, server):
    """The network the device is on goes away for longer than the fallback's grace, and comes back.

    A station that HAS been on its network keeps looking for it. The provisioning fallback makes an access point
    of a station that joins nothing for half a minute, so that the page which sets the network can be reached -
    and until 2026-11-27 it did that to a station whose network had only gone for a while, and the access point
    then stood: a router that reboots took the board off its network until somebody power-cycled it. So the
    device must not raise its access point while this one is gone, and must be back on it by itself.
    """
    provision = parse_kv(admin(CLIENT_IP, "provision") or "")
    own_ap = portal_status(CLIENT_IP, timeout=4).get(
        "ap_ssid") or OWN_AP[0]
    grace = int(provision.get("grace_ms", "30000")) / 1000
    kept_before = int(provision.get("kept_station", "0"))
    if not record("station-knows-its-network", provision.get("joined_this_network") == "1",
                  f"joined_this_network={provision.get('joined_this_network')}"):
        return
    away = grace + 20
    note(
        f"taking {AP_SSID} away for {away:.0f} s (the fallback's grace is {grace:.0f} s)")
    ap_down()
    raised = seen_on_air(own_ap, away)
    record("gone-network-raises-no-access-point", not raised,
           "the device's own access point came on the air" if raised
           else f"the device's own access point stayed off the air for {away:.0f} s")
    ok, why = ap_up(dev, passphrase)
    if not record("test-link-up-again", ok, why or f"{AP_SSID} is back"):
        return
    # The interface went down with the access point: a socket bound to it reports that once and is done.
    server.sock = raw.open_packet(dev)
    back = {}
    deadline = time.time() + 90
    while time.time() < deadline and back.get("ip") != CLIENT_IP:
        server.pump(2)
        back = portal_status(CLIENT_IP, timeout=3)
    record("gone-network-rejoined-by-itself", back.get("ip") == CLIENT_IP and back.get("role") == "sta",
           f"role={back.get('role')} ip={back.get('ip')} within 90 s of its return")
    provision = parse_kv(admin(CLIENT_IP, "provision") or "")
    record("gone-network-kept-the-station",
           provision.get("fallback_triggered") == "0" and int(
               provision.get("kept_station", "0")) > kept_before,
           f"fallback_triggered={provision.get('fallback_triggered')} kept_station={provision.get('kept_station')} "
           f"(was {kept_before})")


def driver_counter(name):
    """A counter of the device's link driver (`metrics`, `drv.<name>`), or None while the device does not answer."""
    value = parse_kv(admin(CLIENT_IP, "metrics") or "").get("drv." + name)
    return int(value) if value is not None and value.isdigit() else None


# How long the DHCP client asks without a reply before the radio joins again (the stack's Traits::dhcpSilence).
DHCP_SILENCE = 30


def unanswered_client_joins_again(server):
    """Nobody answers the client's requests: the station must join its network again, and ask at once.

    A station can be associated, receive every frame addressed to it and next to none of the broadcast ones - and
    the replies to a client that has no address come by broadcast. Met on a network of several access points
    (2026-11-28): no OFFER for as long as anybody looked, the firmware content with a DISCOVER every 64 s, and a
    new join ended it at once. The driver now takes a client nobody has answered for 30 s as the sign, joins
    again, and the client asks on the new association straight away.

    Here the server is silent and the lease is taken away (fault `dhcp_expire`). The client's own schedule is a
    DISCOVER at 0, 4, 12, 28 and 60 s (RFC 2131 section 4.1): one that arrives between 30 and 45 s was sent
    because the station joined again.
    """
    # The phase before ended in a new lease; its address may still be on probation.
    rejoins_before = None
    deadline = time.time() + 30
    while time.time() < deadline and rejoins_before is None:
        server.pump(2)
        rejoins_before = driver_counter("dhcp_silence_rejoins")
    if not record("silent-server-counter", rejoins_before is not None,
                  f"drv.dhcp_silence_rejoins = {rejoins_before}"):
        return
    server.policy = "silent"
    expired = time.monotonic()
    # Beside the pump, not before it: the address goes with the lease, the command's reply does not come back,
    # and a pump that starts when the wait for it is over stamps the DISCOVERs of those seconds with one time.
    threading.Thread(target=admin, args=(
        CLIENT_IP, "fault dhcp_expire 1"), daemon=True).start()
    note(
        f"the server is silent and the lease is gone; watching the DISCOVERs for {DHCP_SILENCE + 18} s")
    server.pump(DHCP_SILENCE + 18)
    discovers = [
        at - expired for at in server.seen_at(DISCOVER) if at >= expired]
    # Counted from the client's first DISCOVER, as the client counts.
    since_first = [at - discovers[0] for at in discovers]
    after_join = [at for at in since_first if DHCP_SILENCE -
                  1 <= at <= DHCP_SILENCE + 14]
    listing = " ".join(f"{at:.1f}" for at in since_first)
    record("silent-server-is-asked", len(discovers) >= 4,
           f"DISCOVER at {listing} s (from the first)")
    record("silent-server-asked-anew", len(after_join) >= 2,
           f"{len(after_join)} DISCOVER between {DHCP_SILENCE - 1} and {DHCP_SILENCE + 14} s after the first "
           "(the client's own schedule has one there at most: 28 s +-3, then 60)")

    server.policy = "ack"
    back = {}
    deadline = time.time() + 60
    while time.time() < deadline and back.get("ip") != CLIENT_IP:
        server.pump(2)
        back = portal_status(CLIENT_IP, timeout=3)
    if not record("silent-server-answers-again", back.get("ip") == CLIENT_IP,
                  f"ip={back.get('ip')} once the server answered"):
        return
    rejoins = driver_counter("dhcp_silence_rejoins")
    record("silent-server-joined-again", rejoins == rejoins_before + 1,
           f"drv.dhcp_silence_rejoins {rejoins_before} -> {rejoins} (one join for one window of silence)")


def is_lease_question(entry, message):
    """The REQUEST of INIT-REBOOT for the test's address, as a station that holds it sends it.

    RFC 2131 section 4.3.2: the address in option 50, no server identifier, 'ciaddr' zero. Sent to everyone from
    0.0.0.0, so that the acknowledgement comes by broadcast (section 4.1) - a renewal has 'ciaddr' set and goes to
    the server.
    """
    kind, ip_dst, eth_broadcast, ip_src = entry
    options = message["options"]
    return (kind == REQUEST and message["ciaddr"] == "0.0.0.0"
            and options.get(OPT_REQUESTED_IP) == socket.inet_aton(CLIENT_IP) and OPT_SERVER_ID not in options
            and eth_broadcast and ip_dst == "255.255.255.255" and ip_src == "0.0.0.0")


def restart_the_chip():
    """One transmit stall (fault `send_ok_lost`): the radio driver restarts its chip after 2 s and joins again.

    The station keeps its addresses through that. The stall needs frames to send, so the device is talked to
    meanwhile; a reply that does not come back is the fault at work.
    """
    admin(CLIENT_IP, "fault send_ok_lost 1", timeout=4)
    until = time.monotonic() + 4
    while time.monotonic() < until:
        admin(CLIENT_IP, "status", timeout=2)
        time.sleep(0.2)


def held_lease_is_asked_for(server):
    """A station that kept its lease and joined its network again must ask for that lease, by broadcast.

    The association that brings no broadcast (unanswered_client_joins_again above) was met a second time the same
    day, in a soak: the fault suite restarted the chip, the station joined again and kept its lease - and received
    2 ARP requests in 100 s where its network sends 27 in 20 s. Nothing asked, so nothing noticed; it ended only
    because the next fault case happened to restart the chip again. A station that holds a lease now asks for it
    on every new association with the one request whose answer comes by broadcast, and joins again when none
    comes.

    The lever is the chip restart the driver answers a transmit stall with. First the server acknowledges: one
    question, no join. Then it is silent: the question at 0, 4, 12 and 28 s, a join after 30 s, the question again
    at once - and the address in use all the while.
    """
    def questions(since):
        return [at for entry, at, message in zip(server.log[since:], server.at[since:], server.messages[since:])
                if is_lease_question(entry, message)]

    def serving_again(seconds):
        deadline = time.time() + seconds
        while time.time() < deadline:
            server.pump(2)
            if driver_counter("chip_restarts") is not None:
                return True
        return False

    # T1 would end the question: the test's lease is a minute, its T1 30 s. An hour's lease, taken at the next
    # renewal.
    server.policy = "ack"
    server.lease = 3600
    renewals = len(server.seen(REQUEST))
    server.pump(LEASE_SECONDS, until=lambda s: len(s.seen(REQUEST)) > renewals)
    server.pump(3)
    restarts_before = driver_counter("chip_restarts")
    rejoins_before = driver_counter("dhcp_silence_rejoins")
    if not record("held-lease-counters", restarts_before is not None and rejoins_before is not None,
                  f"drv.chip_restarts = {restarts_before}, drv.dhcp_silence_rejoins = {rejoins_before}"):
        server.lease = LEASE_SECONDS
        return

    # ---- the server acknowledges ------------------------------------------------------------------------------
    mark = len(server.log)
    threading.Thread(target=restart_the_chip, daemon=True).start()
    note("a transmit stall: the chip is restarted and the station joins again; the server acknowledges")
    server.pump(40, until=lambda s: bool(questions(mark)))
    asked = questions(mark)
    record("held-lease-is-asked-for", len(asked) >= 1,
           "a REQUEST for the address held: option 50, no server named, 'ciaddr' zero, to everyone from 0.0.0.0"
           if asked else f"no such REQUEST in 40 s ({len(server.log) - mark} DHCP message(s) seen)")
    # past the window: a join would have come by now
    server.pump(DHCP_SILENCE + 8)
    serving_again(20)
    restarts = driver_counter("chip_restarts")
    rejoins = driver_counter("dhcp_silence_rejoins")
    record("held-lease-chip-restarted", restarts == restarts_before + 1,
           f"drv.chip_restarts {restarts_before} -> {restarts}")
    record("held-lease-acknowledged-once", len(questions(mark)) == 1 and rejoins == rejoins_before,
           f"{len(questions(mark))} question(s), drv.dhcp_silence_rejoins {rejoins_before} -> {rejoins}")
    record("held-lease-kept", portal_status(CLIENT_IP,
           timeout=4).get("ip") == CLIENT_IP, f"still at {CLIENT_IP}")

    # ---- nobody acknowledges ----------------------------------------------------------------------------------
    try:
        admin(CLIENT_IP, "fault none")
    except Exception:  # noqa: BLE001 - a fault that is still armed may eat the reply
        pass
    server.policy = "silent"
    mark = len(server.log)
    threading.Thread(target=restart_the_chip, daemon=True).start()
    note(
        f"the same with a silent server; watching the questions for {DHCP_SILENCE + 18} s from the first")
    server.pump(40, until=lambda s: bool(questions(mark)))
    in_use = {}

    def look():
        in_use.update(portal_status(CLIENT_IP, timeout=6))

    # Beside the pump: a call that waits would stamp the questions of those seconds with one time.
    threading.Timer(15, look).start()
    server.pump(DHCP_SILENCE + 18)
    asked = questions(mark)
    since_first = [at - asked[0] for at in asked]
    after_join = [at for at in since_first if DHCP_SILENCE -
                  1 <= at <= DHCP_SILENCE + 14]
    listing = " ".join(f"{at:.1f}" for at in since_first)
    record("held-lease-unanswered-is-repeated", len(asked)
           >= 4, f"asked at {listing} s (from the first)")
    record("held-lease-in-use-meanwhile", in_use.get("ip") == CLIENT_IP,
           f"ip={in_use.get('ip')} 15 s into the silence")
    record("held-lease-unanswered-joins-again", len(after_join) >= 2,
           f"{len(after_join)} question(s) between {DHCP_SILENCE - 1} and {DHCP_SILENCE + 14} s after the first "
           "(the schedule of one association has one there at most: 28 s, then 60)")

    server.policy = "ack"
    # the second window is 60 s: no join inside it once the server answers
    server.pump(45)
    serving_again(20)
    rejoins = driver_counter("dhcp_silence_rejoins")
    record("held-lease-joined-again-once", rejoins == rejoins_before + 1,
           f"drv.dhcp_silence_rejoins {rejoins_before} -> {rejoins} (one join for one window of silence)")
    record("held-lease-kept-through-it", portal_status(CLIENT_IP, timeout=4).get("ip") == CLIENT_IP,
           f"still at {CLIENT_IP}")
    try:
        admin(CLIENT_IP, "fault none")
    except Exception:  # noqa: BLE001
        pass
    server.lease = LEASE_SECONDS


def host_mac(dev):
    got = run(["ip", "-br", "link", "show", dev])
    m = re.search(r"([0-9a-f]{2}(?::[0-9a-f]{2}){5})",
                  got.stdout if got else "", re.I)
    return bytes.fromhex(m.group(1).replace(":", "")) if m else None


def portal_post(host, path, body, timeout=10):
    payload = body.encode()
    head = (f"POST {path} HTTP/1.1\r\nHost: {host}\r\n"
            f"Content-Type: application/x-www-form-urlencoded\r\n"
            f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n").encode()
    try:
        with socket.create_connection((host, 80), timeout) as s:
            s.sendall(head + payload)
            s.settimeout(timeout)
            raw_reply = b""
            while True:
                data = s.recv(4096)
                if not data:
                    break
                raw_reply += data
        return raw_reply.split(b"\r\n")[0].decode(errors="replace")
    except OSError as e:
        return f"(no response: {e})"


def reachable(host):
    return parse_kv(admin(host, "status", timeout=5) or "")


def restore(args, started, passphrase, dev):
    """Put the device back, from wherever this left it.

    REBOOT, not `connect()`, and the order matters. Once the device has joined
    the test access point, its "last credentials" name that access point - so
    telling it to go back to station mode after the AP is gone sends it looking
    for a network that no longer exists, and it loops there. A reboot restores
    the stored credentials (`wifi`, src/services/WifiSettings.hpp), which is the
    whole reason RebootCommand exists.

    Three places it might be, tried in the order that costs least:
      1. on the test link, addressed - reboot it there, before tearing the link
         down, because that is the only moment it is cheaply reachable;
      2. already back on its own network - nothing to do;
      3. joined nothing and fallen back to serving its own access point - which
         is what ProvisionFallback is for, and is recovered by joining that and
         rebooting through it.
    """
    note("restoring the device to its own network")

    if started and reachable(CLIENT_IP):
        admin(CLIENT_IP, "reboot")
    elif reachable(args.host):
        return True
    if started:
        ap_down()

    deadline = time.time() + args.return_timeout
    while time.time() < deadline:
        time.sleep(5)
        back = reachable(args.host)
        if back.get("ipv4") == args.host and back.get("role") == "sta":
            return True

    # Case 3. The device could not rejoin anything and raised its own access
    # point instead; that is a recovery, not a failure, and it is reachable.
    note("not back on its own network - looking for its fallback access point")
    before = portal_status(args.host, timeout=3)
    ap_ssid = before.get("ap_ssid") or OWN_AP[0]
    run(["nmcli", "dev", "wifi", "rescan"], timeout=30)
    listed = run(["nmcli", "-t", "-f", "SSID",
                 "dev", "wifi", "list"], timeout=30)
    if ap_ssid not in (listed.stdout if listed else ""):
        note(f"{ap_ssid} is not on the air either; the device needs a reflash")
        return False
    note(f"found {ap_ssid}; rebooting through it")
    run(["nmcli", "device", "wifi", "connect", ap_ssid,
         "password", args.ap_pass, "ifname", dev], timeout=90)
    time.sleep(5)
    admin("192.168.42.1", "reboot")
    run(["nmcli", "con", "down", ap_ssid], timeout=30)
    run(["nmcli", "con", "delete", ap_ssid], timeout=30)

    deadline = time.time() + args.return_timeout
    while time.time() < deadline:
        time.sleep(5)
        back = reachable(args.host)
        if back.get("ipv4") == args.host and back.get("role") == "sta":
            return True
    return False


def lease_phases(server, reported, quick):
    """The checks every link has: a lease taken, renewed, without an upstream, refused. False: no use to go on.

    `reported(timeout)` is the address the device says it has, or None.
    """
    server.pump(90, until=lambda s: len(s.seen(REQUEST)) >= 1
                and len(s.seen(DISCOVER)) >= 1)
    record("acquire-discover", len(server.seen(DISCOVER)) >= 1,
           f"{len(server.seen(DISCOVER))} DISCOVER seen")
    if not record("acquire-request", len(server.seen(REQUEST)) >= 1,
                  f"{len(server.seen(REQUEST))} REQUEST seen"):
        return False

    # The device must actually install what we chose, not merely ask.
    installed = None
    deadline = time.time() + 30
    while time.time() < deadline:
        server.pump(2)
        installed = reported(3)
        if installed == CLIENT_IP:
            break
    record("acquire-installs-address", installed == CLIENT_IP,
           f"device reports ip={installed}, we offered {CLIENT_IP}")

    # ---- the renewal, and the bit that matters about it ----------------
    before_renew = len(server.seen(REQUEST))
    note(f"waiting up to {LEASE_SECONDS}s for the T1 renewal")
    server.pump(LEASE_SECONDS + 15,
                until=lambda s: len(s.seen(REQUEST)) > before_renew)
    renewals = server.seen(REQUEST)[before_renew:]
    if not record("renew-happens", bool(renewals),
                  f"{len(renewals)} renewal(s) after T1"):
        return False

    # THE REGRESSION. A renewing client is required to unicast to the server
    # that granted the lease (RFC 2131 4.4.5). Broadcasting works on a quiet
    # link and is invisible to every other test here.
    kind, dst_ip, was_broadcast, _ = renewals[0]
    record("renew-is-unicast", dst_ip == SERVER_IP and not was_broadcast,
           f"renewal addressed to {dst_ip}"
           + (" (ETHERNET BROADCAST)" if was_broadcast else " unicast"))

    server.pump(6)
    kept = reported(4)
    record("renew-keeps-address", kept == CLIENT_IP,
           f"ip={kept} after the renewal was ACKed")

    # ---- a network that goes nowhere ------------------------------------
    #
    # This link is exactly the "restricted upstream" a real device meets
    # behind a captive portal or on a segment with no route out: it has an
    # address, a gateway and a DNS server, and none of them lead anywhere -
    # the DNS server we handed out is this script, which does not answer
    # DNS. What must NOT happen is wedging. The device should keep its
    # address, keep answering, and report the lookup as unresolved rather
    # than spinning on it or taking the rest of the services down with it.
    state = parse_kv(admin(CLIENT_IP, "services") or "")
    record("degrades-without-dns",
           state.get("dns_started") == "1" and state.get(
               "dns_resolved") != "1",
           f"dns_started={state.get('dns_started')} "
           f"dns_resolved={state.get('dns_resolved')} "
           f"server={state.get('dns_server')} name={state.get('dns_name')}")
    record("stays-responsive-without-upstream",
           bool(parse_kv(admin(CLIENT_IP, "status") or "")),
           "the admin port still answers on a link with no route out")
    # And the services that do not need an upstream must be unaffected.
    record("local-services-unaffected", state.get("mdns_started") == "1",
           "mDNS still running")

    # ---- refusal -------------------------------------------------------
    if not quick:
        before_nak = len(server.seen(DISCOVER))
        before_req = len(server.seen(REQUEST))
        server.policy = "nak"
        note(f"refusing the next renewal; waiting for the client to start over")
        # Wait for the renewal REQUEST we are going to NAK, then give the
        # client a few seconds. RFC 2131 section 4.4.5: on NAK it MUST
        # return to INIT at once. The old version of this test waited
        # LEASE_SECONDS + 20 - past the lease's own expiry - so a client
        # that ignored the NAK entirely and re-DISCOVERed on expiry passed
        # it. That was the client we had (audit 2026-08-21, M10).
        server.pump(LEASE_SECONDS,
                    until=lambda s: len(s.seen(REQUEST)) > before_req)
        t_nak = time.monotonic()
        server.pump(8, until=lambda s: len(s.seen(DISCOVER)) > before_nak)
        record("nak-rediscovers", len(server.seen(DISCOVER)) > before_nak,
               "a NAKed renewal sends the client back to DISCOVER within "
               f"seconds of the NAK (took {time.monotonic() - t_nak:.1f}s)")
        server.policy = "ack"
        server.pump(10)
    return True


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host")
    ap.add_argument("--wifi-dev", default=None)
    ap.add_argument("--wired-port", metavar="INTERFACE",
                    help="the board is on a cable: the host's port of it, taken over for the test")
    ap.add_argument("--quick", action="store_true",
                    help="skip the NAK phase and what follows it")
    ap.add_argument("--wifi-credentials", metavar="FILE",
                    help="the mode-600 credentials file the board's networks were provisioned from "
                         "(scripts/wifi_settings.py): its access point is used only to recover the device if it "
                         "falls back to serving one")
    ap.add_argument("--return-timeout", type=int, default=120)
    args = ap.parse_args()
    global OWN_AP
    OWN_AP = access_point(args.wifi_credentials)[0] or ("", "")
    args.ap_pass = OWN_AP[1]

    # The AF_PACKET socket comes from the capability helper, which re-execs
    # this script. Nothing above this line may have side effects.
    raw.relaunch_via_helper(os.path.abspath(__file__))

    print(f"\n  dhcp client on {args.host}")
    if args.wired_port:
        import net_dhcp_client_wired
        return net_dhcp_client_wired.run(args.host, args.wired_port, args.quick)

    identity = parse_kv(admin(args.host, "status") or "")
    if not identity:
        print(f"    [{RED}FAIL{RESET}] the admin port did not answer")
        return 1
    if "wifi_" not in identity.get("build", ""):
        note("wired build: name the host's port of the board's cable (--wired-port)")
        return SKIPPED

    before = portal_status(args.host)
    if before.get("role") != "sta":
        note(
            f"device is role={before.get('role')}; run this from station mode")
        return SKIPPED

    dev, why = wifi_device(args.wifi_dev)
    if dev is None:
        note(f"no usable WiFi interface to serve from: {why}")
        return SKIPPED

    passphrase = "dhcptest12345"
    started = False
    try:
        ok, why = ap_up(dev, passphrase)
        if not ok:
            note(f"could not raise the test access point: {why}")
            return SKIPPED
        started = True
        mac = host_mac(dev)
        sock = raw.open_packet(dev)
        if sock is None or mac is None:
            note("no AF_PACKET socket; run sudo ./scripts/enable_raw_tests.sh")
            return SKIPPED
        record("test-link-up", True,
               f"{AP_SSID} on {dev}, we are {SERVER_IP}, no dnsmasq")

        server = Server(sock, mac)

        # Tell the device to join, through the page, then answer its DHCP.
        status = portal_post(args.host, "/connect",
                             f"ssid={AP_SSID}&other=&pass={passphrase}")
        if not record("portal-accepts-join", "200" in status, status):
            return 1

        if not lease_phases(server, lambda timeout: portal_status(CLIENT_IP, timeout=timeout).get("ip"), args.quick):
            return 1

        if not args.quick:
            # ---- nobody answers: the station joins again -------------------
            unanswered_client_joins_again(server)

            # ---- a lease that is held, on a new association ----------------
            held_lease_is_asked_for(server)

            # ---- the network goes away, and comes back ---------------------
            network_goes_and_returns(dev, passphrase, server)

    finally:
        record("returns-to-its-network", restore(args, started, passphrase, dev),
               f"back at {args.host}")

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n  --> {passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
