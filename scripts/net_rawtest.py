#!/usr/bin/env python3
"""Malformed-packet tests that need raw sockets (and therefore root).

net_robustness.py abuses the device through ordinary sockets, so the kernel
still builds well-formed IP/TCP/UDP for it. Everything a real attacker can do
below that line - bad checksums, impossible header lengths, overlapping
fragments, forged sequence numbers - needs a raw socket, which needs
CAP_NET_RAW.

Each test injects hostile packets and is then followed by a RECOVERY CHECK
over an ordinary socket: the stack is allowed to ignore anything malformed,
but it must keep serving afterwards. Silence is a pass; a wedged stack is not.

Run:
    sudo ./scripts/enable_raw_tests.sh   # ONCE, installs a capability helper
    ./net_rawtest.py 192.168.1.186       # then runs as a normal user
    ./net_rawtest.py --check             # report whether it can run
    ./net_rawtest.py --self-test         # without a device: a full queue of this host's costs no frame

See docs/TESTING.md for how privileges are obtained (a small root-owned
helper holds CAP_NET_RAW, opens one socket, drops all capabilities and execs
this script unprivileged - no sudoers entry, no privileged Python).
"""
import argparse
import errno
import math
import os
import random
import socket
import struct
import subprocess
import sys
import time

import net_metrics

ECHO_PORT = 8080
SOURCE_PORT = 8082      # the device blasts data at us
UDP_ECHO_PORT = 9000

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


HELPER = "/usr/local/libexec/kvasir-rawsock"
INHERITED_FD = 3          # AF_INET/SOCK_RAW, IP_HDRINCL
INHERITED_PACKET_FD = 4   # AF_PACKET/SOCK_RAW - bypasses kernel IP validation
SOL_PACKET = 263              # linux/socket.h
PACKET_IGNORE_OUTGOING = 23   # linux/if_packet.h


def inherited_socket():
    """The raw socket handed to us on fd 3 by the capability helper, if any."""
    try:
        s = socket.socket(fileno=INHERITED_FD)
    except OSError:
        return None
    try:
        if s.family == socket.AF_INET and s.type == socket.SOCK_RAW:
            return s
    except OSError:
        pass
    s.detach()
    return None


_raw_socket = None


def open_raw():
    """A raw socket, however we can get one - opened at most once.

    Preference order: a socket inherited from the capability helper (no
    privilege in this process at all), then opening one directly (we are root
    or hold CAP_NET_RAW ourselves). Returns None if neither works.

    The result is cached deliberately. The inherited descriptor is a single
    fd handed to us on exec: probing for it by opening and closing would shut
    the only raw socket we are ever going to get.
    """
    global _raw_socket
    if _raw_socket is not None:
        return _raw_socket

    s = inherited_socket()
    if s is None:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_RAW,
                              socket.IPPROTO_RAW)
        except (PermissionError, OSError):
            return None
    s.setsockopt(socket.IPPROTO_IP, socket.IP_HDRINCL, 1)
    _raw_socket = s
    return _raw_socket


def have_raw():
    return open_raw() is not None


def relaunch_via_helper(script=None):
    """Re-exec a script through the capability helper, once.

    `script` defaults to this file, but other tools (ptp_master.py) import this
    module and need their *own* path re-executed, not ours - passing the wrong
    one silently runs the wrong program with the wrong arguments.
    """
    if os.environ.get("KVASIR_RAW_RELAUNCHED") or not os.access(HELPER, os.X_OK):
        return
    target = os.path.abspath(script if script is not None else __file__)
    os.environ["KVASIR_RAW_RELAUNCHED"] = "1"
    os.execv(HELPER, [HELPER, sys.executable, target] + sys.argv[1:])


# ---------------------------------------------------------------------------
# Packet construction
# ---------------------------------------------------------------------------
def checksum(data):
    if len(data) % 2:
        data += b"\0"
    total = 0
    for i in range(0, len(data), 2):
        total += (data[i] << 8) + data[i + 1]
    total = (total >> 16) + (total & 0xFFFF)
    total += total >> 16
    return ~total & 0xFFFF


def ipv4_header(src, dst, proto, payload_len, *, ihl=5, total_len=None,
                frag_off=0, ttl=64, bad_checksum=False, version=4, ident=None):
    """The fragments of one datagram share `ident`; without one the packet gets its own."""
    total = total_len if total_len is not None else (ihl * 4 + payload_len)
    ver_ihl = (version << 4) | ihl
    hdr = struct.pack("!BBHHHBBH4s4s", ver_ihl, 0, total, random.randint(1, 0xFFFF) if ident is None else ident,
                      frag_off, ttl, proto, 0,
                      socket.inet_aton(src), socket.inet_aton(dst))
    cs = checksum(hdr)
    if bad_checksum:
        cs ^= 0xFFFF  # deliberately wrong
    return hdr[:10] + struct.pack("!H", cs) + hdr[12:]


def udp_header(sport, dport, payload, src, dst, *, bad_checksum=False, bad_len=None):
    length = bad_len if bad_len is not None else 8 + len(payload)
    hdr = struct.pack("!HHHH", sport, dport, length, 0)
    pseudo = socket.inet_aton(src) + socket.inet_aton(dst) + struct.pack("!BBH", 0, 17,
                                                                         8 + len(payload))
    cs = checksum(pseudo + hdr + payload)
    if bad_checksum:
        cs ^= 0xFFFF
    return struct.pack("!HHHH", sport, dport, length, cs or 0xFFFF)


def tcp_header(sport, dport, seq, ack, flags, src, dst, payload=b"", *,
               window=1024, bad_checksum=False, data_offset=None, options=b""):
    """A TCP header with `options` (whole 32-bit words) behind it; `data_offset` overrides the length field only."""
    if data_offset is None:
        data_offset = 5 + len(options) // 4
    offset_flags = (data_offset << 12) | flags
    hdr = struct.pack("!HHIIHHHH", sport, dport, seq,
                      ack, offset_flags, window, 0, 0) + options
    pseudo = socket.inet_aton(src) + socket.inet_aton(dst) + struct.pack("!BBH", 0, 6,
                                                                         len(hdr) + len(payload))
    cs = checksum(pseudo + hdr + payload)
    if bad_checksum:
        cs ^= 0xFFFF
    return hdr[:16] + struct.pack("!H", cs) + hdr[18:]


def local_address_for(host):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 9))
        return s.getsockname()[0]
    finally:
        s.close()


_packet_socket = None


def open_packet(interface):
    """The AF_PACKET socket, bound to `interface`.

    The kernel validates packets sent through IP_HDRINCL, so an impossible IHL
    or total length is rejected locally and never reaches the device. Link
    layer injection has no such checks - it is the only way to ask "what does
    the device's own parser do with this?".
    """
    global _packet_socket
    if _packet_socket is not None:
        return _packet_socket
    try:
        s = socket.socket(fileno=INHERITED_PACKET_FD)
        if s.family != socket.AF_PACKET:
            s.detach()
            return None
    except OSError:
        try:
            s = socket.socket(socket.AF_PACKET,
                              socket.SOCK_RAW, socket.htons(0x0003))
        except (PermissionError, OSError):
            return None
    try:
        s.bind((interface, 0))
    except OSError:
        return None
    # Capture only what arrives. Every reader here wants the DEVICE's frames,
    # and our own injections - a 400-datagram flood is one test - otherwise
    # fill the receive buffer (~200 frames at the default 212992 bytes)
    # before the device's answers come back over the link, and the kernel
    # drops those (PACKET_STATISTICS, 2026-11-04: 400 of 435 frames dropped
    # during port-unreachable-flood on the radio). Linux 4.20+; older kernels
    # keep capturing both ways, and the drain in RawSender still helps.
    try:
        s.setsockopt(SOL_PACKET, PACKET_IGNORE_OUTGOING, 1)
    except OSError:
        pass
    _packet_socket = s
    return _packet_socket


def route_to(host):
    """(interface, source ip, device mac) for reaching `host`."""
    import subprocess
    out = subprocess.run(["ip", "route", "get", host],
                         capture_output=True, text=True).stdout
    iface, src = None, None
    parts = out.split()
    for i, tok in enumerate(parts):
        if tok == "dev":
            iface = parts[i + 1]
        elif tok == "src":
            src = parts[i + 1]
    mac = None
    if iface:
        neigh = subprocess.run(["ip", "neigh", "show", host, "dev", iface],
                               capture_output=True, text=True).stdout.split()
        if "lladdr" in neigh:
            mac = neigh[neigh.index("lladdr") + 1]
    return iface, src, mac


def ethernet_frame(dst_mac, src_mac, payload, ethertype=0x0800):
    def mac_bytes(m):
        return bytes(int(b, 16) for b in m.split(":"))
    return mac_bytes(dst_mac) + mac_bytes(src_mac) + struct.pack("!H", ethertype) + payload


def icmp_echo(ident, seq, payload=b"security-probe"):
    """An ICMP echo request with a valid checksum."""
    head = struct.pack("!BBHHH", 8, 0, 0, ident, seq)
    body = head + payload
    return struct.pack("!BBHHH", 8, 0, checksum(body), ident, seq) + payload


def wifi_station(iface):
    """Is `iface` a WiFi interface in station (managed) mode - this host a client of the device's access point?"""
    if not iface or not os.path.isdir(f"/sys/class/net/{iface}/wireless"):
        return False
    try:
        info = subprocess.run(["iw", "dev", iface, "info"],
                              capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return any(line.split() == ["type", "managed"] for line in info.splitlines())


class RawSender:
    # A frame the host's own queue refuses (ENOBUFS) is offered again: this pause, at most this many times. `fq` takes
    # 100 packets of one flow, and a flood of 300 fills that on a slow link before the first hundred are out.
    REFUSED_PAUSE = 0.002
    REFUSED_TRIES = 500

    def __init__(self, host):
        self.refused = 0
        self.host = host
        self.src = local_address_for(host)
        self.sock = open_raw()
        if self.sock is None:
            raise PermissionError("no raw socket available")

        self.iface, _, self.device_mac = route_to(host)
        self.packet_sock = open_packet(self.iface) if self.iface else None
        self.host_mac = None
        if self.iface:
            try:
                with open(f"/sys/class/net/{self.iface}/address") as f:
                    self.host_mac = f.read().strip()
            except OSError:
                pass
        self.station_link = wifi_station(self.iface)

    def send(self, packet):
        self.sock.sendto(packet, (self.host, 0))

    def push(self, frame, pause=time.sleep):
        """One frame out of the packet socket, waiting for room in the host's queue.

        A refused frame never left the host, so it says nothing about the device - and a test that goes on without it
        sent less than it says. `refused` counts them, and main() says so with the test's result. A queue that stays
        full to the bound raises as before: then the link does not send at all.
        """
        for _ in range(self.REFUSED_TRIES):
            try:
                self.packet_sock.send(frame)
                return
            except OSError as e:
                if e.errno != errno.ENOBUFS:
                    raise
            self.refused += 1
            pause(self.REFUSED_PAUSE)
        self.packet_sock.send(frame)

    def send_frame(self, ip_packet):
        """Inject at the link layer, bypassing the kernel's IP validation.

        Returns False when link-layer injection is unavailable (no AF_PACKET
        socket, or the device's MAC is not in the neighbour table yet), so a
        test can report that it was skipped rather than silently passing.
        """
        if self.packet_sock is None or self.device_mac is None or self.host_mac is None:
            return False
        frame = ethernet_frame(self.device_mac, self.host_mac, ip_packet)
        self.push(frame)
        return True

    def drain_capture(self):
        """Throw away what the capture socket queued while nobody read it.

        It is opened once per run and sees every frame on the interface; on a
        busy LAN it is full long before a test starts reading (~200 frames,
        then the kernel drops the rest - the device's answers included). That
        was raw/port-unreachable-flood's intermittent "no Port Unreachable at
        all" on the radio: 406 frames dropped in 30 s of an unread socket,
        then the replies raced the counting loop for room. Called before
        every test, so each one's capture starts with an empty buffer.
        """
        if self.packet_sock is None:
            return 0
        drained = 0
        self.packet_sock.setblocking(False)
        try:
            while True:
                self.packet_sock.recv(4096)
                drained += 1
        except (BlockingIOError, InterruptedError):
            pass
        finally:
            self.packet_sock.setblocking(True)
        return drained

    # The AF_PACKET socket both injects and observes; sniffing is how the
    # tests below check what the device did *not* send.
    @property
    def sniff_sock(self):
        return self.packet_sock

    def send_frame_to_broadcast(self, ip_packet):
        """Inject an IP packet addressed to the link-layer broadcast."""
        if self.packet_sock is None or self.host_mac is None:
            return False
        self.push(ethernet_frame(
            "ff:ff:ff:ff:ff:ff", self.host_mac, ip_packet))
        return True

    def send_frame_from(self, src_mac, ip_packet, dst_mac=None):
        """Inject an IP packet with an arbitrary source hardware address.

        Needed to impersonate a host that does not exist: the device will ARP
        for it, and the reply has to come from the same fake MAC the packets
        claim to be from, or the device will not believe either.
        """
        if self.packet_sock is None or self.device_mac is None:
            return False
        src = ":".join(f"{b:02x}" for b in src_mac)
        self.push(ethernet_frame(
            dst_mac or self.device_mac, src, ip_packet))
        return True

    def sniff(self, predicate, seconds):
        """Return the first captured frame matching `predicate`, or None."""
        if self.packet_sock is None:
            return None
        deadline = time.time() + seconds
        while time.time() < deadline:
            self.packet_sock.settimeout(max(0.02, deadline - time.time()))
            try:
                frame = self.packet_sock.recv(2048)
            except (socket.timeout, OSError):
                return None
            if predicate(frame):
                return frame
        return None

    def send_arp(self, op, sender_mac, sender_ip, target_ip):
        """Inject an ARP request/reply with forged sender fields."""
        if self.packet_sock is None or self.device_mac is None:
            return False

        def ip_bytes(a):
            return bytes(int(x) for x in a.split("."))
        target_mac = bytes(int(b, 16) for b in self.device_mac.split(":"))
        arp = struct.pack("!HHBBH", 1, 0x0800, 6, 4, op)
        arp += sender_mac + ip_bytes(sender_ip) + \
            target_mac + ip_bytes(target_ip)
        src = ":".join(f"{b:02x}" for b in sender_mac)
        # Through a WiFi station the frame's source MAC is the 802.11 transmitter, and one this host never associated
        # with reaches no stack: the device's radio, as access point, answers each with a deauthentication (class 3
        # frame from a non-associated station) and held its own transmissions ~30 s after 200 of them (2026-11-24) -
        # a radio-firmware test, not an ARP one. There the forgery stays in the ARP payload, which is what a cache reads.
        if self.station_link and self.host_mac:
            src = self.host_mac
        self.push(ethernet_frame(
            self.device_mac, src, arp, ethertype=0x0806))
        return True

    def address_is_free(self, ip, wait=0.4):
        """Is `ip` unclaimed on this link?

        The ghost tests below impersonate a host that must belong to nobody -
        their own comment says so. On the isolated test network that is true by
        construction; on a shared LAN it is not, and the consequences do not
        look like an environment problem. On 2026-08-21 `tcp-reorder` reported
        "out-of-order data was dropped" on the home LAN because 192.168.1.231
        was a live host: it received the device's SYN-ACK for a connection it
        had never opened and, correctly, answered RST - so the device's
        connection died and the suite blamed the stack for a defect it did not
        have. Check the assumption instead of documenting it.

        A broadcast ARP request from OUR address (a normal request, not a
        probe: we want any occupant to answer, and answering us is harmless).
        Any reply means the address is taken.
        """
        if self.packet_sock is None or self.host_mac is None:
            return True     # cannot tell; assume free, as before

        def ip_bytes(a):
            return bytes(int(x) for x in a.split("."))
        sender = bytes(int(b, 16) for b in self.host_mac.split(":"))
        arp = struct.pack("!HHBBH", 1, 0x0800, 6, 4, 1)
        arp += sender + ip_bytes(self.src) + b"\x00" * 6 + ip_bytes(ip)
        try:
            self.push(ethernet_frame(
                "ff:ff:ff:ff:ff:ff", self.host_mac, arp, ethertype=0x0806))
        except OSError:
            return True
        deadline = time.time() + wait
        while time.time() < deadline:
            self.packet_sock.settimeout(max(0.01, deadline - time.time()))
            try:
                frame = self.packet_sock.recv(2048)
            except (socket.timeout, OSError):
                break
            if len(frame) < 42 or frame[12:14] != b"\x08\x06":   # ARP
                continue
            a = frame[14:42]
            if struct.unpack_from("!H", a, 6)[0] != 2:      # replies only
                continue
            # sender protocol addr
            if a[14:18] == ip_bytes(ip):
                return False
        return True

    def free_ghost_address(self, preferred):
        """`preferred` if nobody owns it, else the next free address nearby.

        Returns None when the whole scan is occupied, which a caller reports as
        a skip rather than as a stack failure.
        """
        net = self.host.rsplit(".", 1)[0]
        last = int(preferred.rsplit(".", 1)[1])
        for candidate in [preferred] + [f"{net}.{n}" for n in range(last, 200, -1)]:
            if candidate in (self.host, self.src):
                continue
            if self.address_is_free(candidate):
                return candidate
        return None

    def count_icmp_type(self, icmp_type, drain_seconds=0.5):
        """Count ICMP messages of `icmp_type` from the device (any code)."""
        if self.packet_sock is None:
            return 0
        seen = 0
        deadline = time.time() + drain_seconds
        while time.time() < deadline:
            self.packet_sock.settimeout(max(0.01, deadline - time.time()))
            try:
                frame = self.packet_sock.recv(2048)
            except (socket.timeout, OSError):
                break
            if len(frame) < 42 or frame[12:14] != b"\x08\x00":
                continue
            ihl = (frame[14] & 0x0F) * 4
            ip = frame[14:14 + ihl]
            if len(ip) < 20 or ip[9] != 1:
                continue
            if ".".join(str(b) for b in ip[12:16]) != self.host:
                continue
            icmp = frame[14 + ihl:]
            if len(icmp) >= 8 and icmp[0] == icmp_type:
                seen += 1
        return seen

    def count_igmp_reports(self, drain_seconds=0.5):
        """Count IGMP membership reports (v2, type 0x16) from the device."""
        if self.packet_sock is None:
            return 0
        seen = 0
        deadline = time.time() + drain_seconds
        while time.time() < deadline:
            self.packet_sock.settimeout(max(0.01, deadline - time.time()))
            try:
                frame = self.packet_sock.recv(2048)
            except (socket.timeout, OSError):
                break
            if len(frame) < 42 or frame[12:14] != b"\x08\x00":
                continue
            ihl = (frame[14] & 0x0F) * 4
            ip = frame[14:14 + ihl]
            if len(ip) < 20 or ip[9] != 2:
                continue
            if ".".join(str(b) for b in ip[12:16]) != self.host:
                continue
            igmp = frame[14 + ihl:]
            if len(igmp) >= 8 and igmp[0] == 0x16:
                seen += 1
        return seen

    def count_icmp_replies(self, ident, drain_seconds=0.5):
        """Count ICMP echo replies from the device carrying `ident`."""
        if self.packet_sock is None:
            return 0
        seen = 0
        deadline = time.time() + drain_seconds
        while time.time() < deadline:
            self.packet_sock.settimeout(max(0.01, deadline - time.time()))
            try:
                frame = self.packet_sock.recv(2048)
            except socket.timeout:
                break
            except OSError:
                break
            if len(frame) < 42 or frame[12:14] != b"\x08\x00":
                continue
            ihl = (frame[14] & 0x0F) * 4
            ip = frame[14:14 + ihl]
            if len(ip) < 20 or ip[9] != 1:
                continue
            src = ".".join(str(b) for b in ip[12:16])
            icmp = frame[14 + ihl:]
            if len(icmp) < 8 or icmp[0] != 0:          # echo reply only
                continue
            if struct.unpack("!H", icmp[4:6])[0] != ident:
                continue
            if src == self.host:
                seen += 1
        return seen

    def close(self):
        pass   # the socket is process-wide and may be the inherited fd


# ---------------------------------------------------------------------------
# Recovery check
# ---------------------------------------------------------------------------
def recovers(host, timeout=20.0):
    deadline = time.time() + timeout
    probe = b"raw-recovery\n"
    while time.time() < deadline:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(4.0)
            s.connect((host, ECHO_PORT))
            s.sendall(probe)
            got = s.recv(len(probe))
            s.close()
            if got == probe:
                return True
        except OSError:
            pass
        time.sleep(1.5)
    return False


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
NO_INJECTION = "skipped: link-layer injection unavailable (no AF_PACKET or unknown MAC)"
# A path that takes a packet apart before the device sees it. Not the device's fault and not a missing helper: main()
# ends with INCOMPLETE then.
ON_THE_WAY = "skipped: something on the way collects fragments and checks IPv4 itself"
INCOMPLETE = 3   # soak.py's and run_all.sh's "could not run whole here"


def echoes_waiting(s):
    """How many datagrams wait at the socket `s`."""
    count = 0
    s.setblocking(False)
    try:
        while True:
            s.recv(4096)
            count += 1
    except BlockingIOError:
        return count


def counted(raw, names, before=None):
    """The device's counters `names`; what they moved by when `before` is given."""
    table = net_metrics.fetch(raw.host)
    return [table[name] - old for name, old in zip(names, before or [0] * len(names), strict=True)]


# a 10BASE-T1S device has room for two full frames: back to back it loses some of three
FRAGMENT_PAUSE = 0.005


def send_fragment(raw, packet):
    """One fragment at the link layer, and the time a slow device needs to take it out of its receive buffer."""
    sent = raw.send_frame(packet)
    time.sleep(FRAGMENT_PAUSE)
    return sent


def on_the_way(raw, pieces=9, tries=3):
    """(whether something between here and the device collects fragments, what was seen); None: it cannot be told.

    A bridge or router with connection tracking puts a fragmented datagram together, checks it and passes it on in
    pieces: a wrong IPv4 header, an overlap or an unfinished datagram never comes out of it. All pieces but the last
    are sent, and the device is asked what it holds. Without a collector it holds them all; behind one it holds
    nothing until the last piece has been sent, and then echoes the whole datagram.
    """
    names = ("net.fragments_held", "net.fragments_reassembled")
    payload = bytes(range(200)) * 8
    size = math.ceil((len(payload) + 8) / pieces / 8) * 8
    seen = "nothing"
    for _ in range(tries):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as echoes:
            echoes.bind((raw.src, 0))
            whole = udp_header(echoes.getsockname()[
                               1], UDP_ECHO_PORT, payload, raw.src, raw.host) + payload
            ident = random.randint(1, 0xFFFF)
            before = counted(raw, names)
            for start in range(0, len(whole), size):
                piece = whole[start:start + size]
                last = start + size >= len(whole)
                if last:
                    time.sleep(1.0)
                    early = counted(raw, names, before)
                send_fragment(raw, ipv4_header(raw.src, raw.host, 17, len(piece), ident=ident,
                                               frag_off=(0 if last else 0x2000) | start // 8) + piece)
            time.sleep(0.5)
            late = counted(raw, names, before)
            echoed = echoes_waiting(echoes)
        seen = (f"{pieces - 1} of {pieces} pieces sent, {early[0]} held by the device after 1 s; "
                f"after the last {late[0]} held, {late[1]} put together, {echoed} echoed")
        if early == [pieces - 1, 0] and late == [pieces - 1, 1] and echoed == 1:
            return False, seen
        if early == [0, 0] and late[0] > 0 and late[1] == 1 and echoed == 1:
            return True, seen
    return None, seen


def path_verdict(raw, exact, arrived, detail):
    """The result of a test whose packets a collector on the way would not pass on.

    `exact`: the device did what it has to, to the packet. `arrived`: it showed any sign of them. Only a test that saw
    no sign at all asks for the path, and only a collector that was seen there excuses it.
    """
    if exact or arrived:
        return exact, detail
    collects, seen = on_the_way(raw)
    if collects:
        return True, f"{ON_THE_WAY} ({seen}); {detail}"
    return False, f"{detail}; the path does not explain it ({seen})"


def bad_headers(raw, headers, counter, what):
    """Datagrams for the echo service behind each of `headers` (called with the length behind it), at the link layer:
    every one dropped and counted in `counter`, none echoed."""
    payload = b"badheader"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as echoes:
        echoes.bind((raw.src, 0))
        before = counted(raw, (counter,))
        for header in headers:
            udp = udp_header(echoes.getsockname()[
                             1], UDP_ECHO_PORT, payload, raw.src, raw.host)
            if not raw.send_frame(header(len(udp) + len(payload)) + udp + payload):
                return True, NO_INJECTION
        time.sleep(0.5)
        drops, = counted(raw, (counter,), before)
        echoed = echoes_waiting(echoes)
    return path_verdict(raw, drops == len(headers) and echoed == 0, drops != 0 or echoed != 0,
                        f"{len(headers)} packets with {what} injected at layer 2: {drops} counted in {counter}, "
                        f"{echoed} echoed")


def test_bad_ip_checksum(raw, rounds=25):
    """A corrupt IPv4 header checksum must cause a silent drop, counted as one, and no echo.

    Must go out at the link layer: on an IP_HDRINCL socket the kernel writes this checksum itself, so every packet
    sent there arrives valid and is echoed.
    """
    return bad_headers(raw, [lambda length: ipv4_header(raw.src, raw.host, 17, length, bad_checksum=True)] * rounds,
                       "net.frames_dropped_checksum", "corrupt IP checksums")


def test_bad_udp_checksum(raw, rounds=25):
    """A corrupt UDP checksum must cause a silent drop, not an echo."""
    payload = b"badudpcsum"
    for _ in range(rounds):
        udp = udp_header(4445, UDP_ECHO_PORT, payload,
                         raw.src, raw.host, bad_checksum=True)
        ip = ipv4_header(raw.src, raw.host, 17, len(udp) + len(payload))
        raw.send(ip + udp + payload)
    return True, f"{rounds} packets with corrupt UDP checksums injected"


def test_impossible_header_lengths(raw, rounds=7):
    """IHL smaller than the header, total length beyond the packet, IHL > packet: each a counted drop.

    Must go out at the link layer: the local kernel rejects these on an
    IP_HDRINCL socket, so they would never reach the device otherwise.
    """
    return bad_headers(raw, [lambda length, lie=lie: ipv4_header(raw.src, raw.host, 17, length, **lie)
                             for lie in ({"ihl": 2}, {"total_len": 9000}, {"ihl": 15})] * rounds,
                       "net.frames_dropped_malformed", "impossible IHL/total-length")


def test_wrong_ip_version(raw, rounds=4):
    """Version nibble that is neither 4 nor 6: a counted drop."""
    return bad_headers(raw, [lambda length, version=version: ipv4_header(raw.src, raw.host, 17, length, version=version)
                             for version in (0, 5, 7, 15)] * rounds,
                       "net.frames_dropped_malformed", "IP version 0/5/7/15")


def test_udp_length_lies(raw, rounds=20):
    """UDP length field shorter/longer than the actual payload."""
    payload = b"y" * 64
    for i in range(rounds):
        bad = 4 if i % 2 == 0 else 60000
        udp = udp_header(4448, UDP_ECHO_PORT, payload,
                         raw.src, raw.host, bad_len=bad)
        ip = ipv4_header(raw.src, raw.host, 17, len(udp) + len(payload))
        raw.send(ip + udp + payload)
    return True, f"{rounds} datagrams with lying UDP length fields injected"


def test_overlapping_fragments(raw, rounds=10):
    """A fragment that overlaps a part of what is held discards the datagram (the classic teardrop shape).

    RFC 5722 section 4 demands it for IPv6; the reassembly both families share does the same for IPv4, where RFC 791
    would take the later copy. Each datagram comes as its head, its tail, and a middle piece that fills the hole and
    reaches back into the head: a stack that takes it has the whole datagram, with a right UDP checksum, and echoes
    it. One datagram whose middle piece only fills the hole shows that the pieces arrive and are put together.

    Must go out at the link layer: connection tracking on this host collects the fragments of an IP_HDRINCL socket,
    and what never becomes whole never leaves.
    """
    payload = bytes(range(200)) * 8
    more = 0x2000

    def send(sport, middle_from):
        """The datagram in three pieces: [0, 808), [1200, 1608) and [middle_from, 1200)."""
        whole = udp_header(sport, UDP_ECHO_PORT, payload,
                           raw.src, raw.host) + payload
        ident = random.randint(1, 0xFFFF)
        return all([send_fragment(raw, ipv4_header(raw.src, raw.host, 17, end - start, frag_off=flag | start // 8,
                                                   ident=ident) + whole[start:end])
                    for start, end, flag in ((0, 808, more), (1200, len(whole), 0), (middle_from, 1200, more))])

    names = ("net.reassembly_abandoned", "net.fragments_held")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as echoes:
        echoes.bind((raw.src, 0))
        sport = echoes.getsockname()[1]
        if not send(sport, 808):
            return True, NO_INJECTION
        time.sleep(0.5)
        whole = echoes_waiting(echoes)
        before = counted(raw, names)
        for _ in range(rounds):
            send(sport, 400)
        time.sleep(0.5)
        abandoned, held = counted(raw, names, before)
        echoed = echoes_waiting(echoes)
    return path_verdict(raw, whole == 1 and abandoned == rounds and echoed == 0,
                        whole != 1 or abandoned + held + echoed != 0,
                        f"{rounds} datagrams with an overlapping fragment injected at layer 2: {abandoned} given up, "
                        f"{echoed} echoed; {whole} of 1 without an overlap echoed")


def test_fragment_never_completed(raw, rounds=15):
    """First fragments that are never followed by their tail.

    Each one takes a reassembly context, more of them than there are; a newer one or the timeout must free it.
    At the link layer for the reason of test_overlapping_fragments.
    """
    payload = b"Q" * 1000
    before = counted(raw, ("net.fragments_held",))
    for _ in range(rounds):
        udp = udp_header(4450, UDP_ECHO_PORT, payload * 3, raw.src, raw.host)
        first = udp + payload
        if not send_fragment(raw, ipv4_header(raw.src, raw.host, 17,
                                              len(first), frag_off=0x2000) + first):
            return True, NO_INJECTION
    time.sleep(0.5)
    held, = counted(raw, ("net.fragments_held",), before)
    return path_verdict(raw, held == rounds, held != 0,
                        f"{rounds} abandoned first-fragments injected at layer 2: {held} held "
                        "(reassembly must time out)")


def test_tcp_forged_segments(raw, rounds=30):
    """Segments for a connection that does not exist, and bad checksums.

    A SYN-less ACK/RST/FIN storm must not create state; the stack should
    answer a stray segment with RST and otherwise stay quiet.
    """
    flags = [0x10, 0x04, 0x01, 0x18, 0x02 | 0x10,
             0x3F]  # ACK RST FIN PSH|ACK SYN|ACK all
    for i in range(rounds):
        f = flags[i % len(flags)]
        payload = b"forged" if f & 0x08 else b""
        tcp = tcp_header(5555 + i, ECHO_PORT, random.getrandbits(32), random.getrandbits(32),
                         f, raw.src, raw.host, payload,
                         bad_checksum=(i % 4 == 0))
        ip = ipv4_header(raw.src, raw.host, 6, len(tcp) + len(payload))
        raw.send(ip + tcp + payload)
    return True, f"{rounds} forged TCP segments injected (stray flags, bad checksums)"


def test_tcp_bad_data_offset(raw, rounds=20):
    """TCP data offset smaller than the header or past the packet end."""
    for i in range(rounds):
        off = 0 if i % 2 == 0 else 15
        tcp = tcp_header(6000 + i, ECHO_PORT, random.getrandbits(32), 0, 0x02,
                         raw.src, raw.host, data_offset=off)
        ip = ipv4_header(raw.src, raw.host, 6, len(tcp))
        raw.send(ip + tcp)
    return True, f"{rounds} segments with impossible data offsets injected"


def test_syn_flood(raw, rounds=200):
    """SYNs from many forged source ports, never completing the handshake.

    The connection pool must not be permanently consumed by half-open
    connections; recovery afterwards is the real assertion.
    """
    for i in range(rounds):
        tcp = tcp_header(20000 + i, ECHO_PORT, random.getrandbits(32), 0, 0x02,
                         raw.src, raw.host)
        ip = ipv4_header(raw.src, raw.host, 6, len(tcp))
        raw.send(ip + tcp)
    return True, f"{rounds} SYNs injected without completing any handshake"


def test_syn_flood_silent(raw, rounds=60):
    """SYNs from source addresses that will never answer the SYN-ACK.

    This is the case the ordinary SYN flood above cannot reach. There the
    forged sources are *this host*, so the local kernel sees an unsolicited
    SYN-ACK and RSTs it, which tears the half-open connection down cleanly and
    hands the device's slot straight back. A real half-open - a station that
    dropped off the air mid-handshake, or a SYN-ACK lost on the radio - gets
    no such courtesy: the device retransmits until it gives up, and the
    connection dies without the application ever having accepted it.

    Sources are taken from TEST-NET-2, which is off-link and unrouted here, so
    nothing on the LAN can rescue the device by replying.
    """
    for i in range(rounds):
        src = f"198.51.100.{(i % 200) + 10}"
        tcp = tcp_header(21000 + i, ECHO_PORT, random.getrandbits(32), 0, 0x02,
                         src, raw.host)
        ip = ipv4_header(src, raw.host, 6, len(tcp))
        raw.send(ip + tcp)
    # Half-opens wait in the listen backlog, not the connection pool, until
    # their SYN-ACKs are given up (243 s since tcpMaxRetries 8); a new SYN
    # evicts the oldest when the backlog is full, so the recovery check does
    # not depend on this pause - kept from when half-opens held pool slots.
    time.sleep(20)
    return True, f"{rounds} silent half-open SYNs injected from unreachable sources"


def test_blind_rst(raw, rounds=40):
    """Try to kill a live connection with forged resets (RFC 5961).

    An off-path attacker who knows the four-tuple - and that is often
    guessable - can end a TCP connection with a single RST if the stack
    accepts any sequence number inside the receive window. RFC 5961 narrows
    acceptance to one exact value, which turns a handful of guesses into
    billions.

    The connection is opened through the kernel so it is genuinely
    established; the resets are forged on the raw socket.
    """
    victim = socket.socket()
    victim.settimeout(4)
    try:
        victim.connect((raw.host, ECHO_PORT))
        victim.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sport = victim.getsockname()[1]
        victim.sendall(b"alive?")
        if victim.recv(16) != b"alive?":
            return False, "victim connection did not echo before the attack"

        # Sequence numbers all over the space, including a wide sweep around
        # plausible values. None of them is the one the device is waiting for.
        for i in range(rounds):
            seq = (0x40000000 + i * 0x01000000) & 0xFFFFFFFF
            tcp = tcp_header(sport, ECHO_PORT, seq, 0, 0x04, raw.src, raw.host)
            ip = ipv4_header(raw.src, raw.host, 6, len(tcp))
            raw.send(ip + tcp)

        # If the stack obeyed any of them the connection is gone and this
        # round trip fails.
        victim.sendall(b"still-here")
        if victim.recv(16) != b"still-here":
            return False, "connection died from a forged RST (blind reset accepted)"
        return True, f"{rounds} forged RSTs ignored, connection survived"
    except (socket.timeout, ConnectionResetError, BrokenPipeError) as e:
        return False, f"connection did not survive forged resets: {type(e).__name__}"
    finally:
        victim.close()


def test_isn_predictability(raw, samples=12):
    """Sample initial sequence numbers and look for structure (RFC 6528).

    If the ISN is a plain function of the clock - the naive `now * constant`
    - then successive connections differ by a near-constant stride, and an
    attacker who opens one connection can predict the ISN of the next. That
    is the ingredient blind spoofing needs.

    This is a smoke test, not a randomness test: it catches the failure mode
    that actually occurs in small stacks (a counter or a clock multiple),
    not subtle bias.
    """
    isns = []
    for i in range(samples):
        s = socket.socket()
        s.settimeout(3)
        try:
            s.connect((raw.host, ECHO_PORT))
            # The device's ISN is our connection's inbound sequence space; the
            # kernel does not expose it, so read it off the wire instead.
            isns.append(sniff_device_isn(raw, s))
        except Exception:
            pass
        finally:
            s.close()
        time.sleep(0.05)

    isns = [i for i in isns if i is not None]
    if len(isns) < 4:
        return True, f"skipped: only captured {len(isns)} ISNs"

    diffs = [(b - a) & 0xFFFFFFFF for a, b in zip(isns, isns[1:])]
    unique = len(set(diffs))
    # A clock-derived ISN gives strides that cluster tightly; a keyed hash
    # scatters them across the whole 32-bit space.
    spread = max(diffs) - min(diffs)
    if unique <= max(2, len(diffs) // 4):
        return False, f"ISNs advance with a repeating stride ({unique} distinct deltas) - predictable"
    if spread < (1 << 24):
        return False, f"ISN deltas span only {spread} - looks clock-derived"
    return True, f"{len(isns)} ISNs sampled, {unique} distinct deltas, spread 0x{spread:x}"


def sniff_device_isn(raw, connected_socket):
    """Read the device's chosen ISN for an already-open connection.

    The kernel hides it, but the connection's inbound sequence numbers start
    there, so a single sniffed segment carrying data from the device reveals
    it modulo the bytes already exchanged. Simplest reliable route: ask for an
    echo and capture the reply's sequence number, then subtract nothing - we
    only care about the *differences* between connections, and every
    connection is measured the same way.
    """
    if raw.sniff_sock is None:
        return None
    try:
        connected_socket.sendall(b"isn")
        deadline = time.time() + 1.0
        peer_port = connected_socket.getsockname()[1]
        while time.time() < deadline:
            raw.sniff_sock.settimeout(max(0.05, deadline - time.time()))
            try:
                frame = raw.sniff_sock.recv(2048)
            except socket.timeout:
                return None
            if len(frame) < 54:
                continue
            if frame[12:14] != b"\x08\x00" or frame[23] != 6:
                continue
            ihl = (frame[14] & 0x0F) * 4
            tcp = frame[14 + ihl:]
            if len(tcp) < 20:
                continue
            sport, dport = struct.unpack("!HH", tcp[0:4])
            if sport != ECHO_PORT or dport != peer_port:
                continue
            return struct.unpack("!I", tcp[4:8])[0]
    except Exception:
        return None
    return None


def test_smurf(raw, rounds=6):
    """Ping a broadcast address and check the device stays quiet.

    One echo request to a broadcast address, with the source forged to name a
    victim, makes every host that answers pile onto that victim at once. The
    device must not take part (RFC 1122 section 3.2.2.6).
    """
    net = raw.host.rsplit(".", 1)[0]
    targets = [f"{net}.255", "255.255.255.255"]
    replies = 0
    for target in targets:
        for i in range(rounds):
            icmp = icmp_echo(0x4242, i)
            ip = ipv4_header(raw.src, target, 1, len(icmp))
            raw.send_frame_to_broadcast(ip + icmp)
    time.sleep(0.5)
    replies = raw.count_icmp_replies(0x4242)
    if replies:
        return False, f"device answered {replies} broadcast pings (smurf amplifier)"
    return True, f"{len(targets) * rounds} broadcast pings ignored"


def test_port_unreachable_flood(raw, rounds=400):
    """A UDP flood at a closed port must not become an ICMP flood.

    Every unreachable is a packet to whoever the source address names. The
    stack budgets them (IcmpErrorsPerSecond, 20) since the 2026-08-21 audit;
    before that this was a line-rate 1:1 reflector (H1). The first few must
    still be answered, or a closed port would be indistinguishable from a
    black hole.
    """
    payload = b"x" * 4
    for i in range(rounds):
        udp = udp_header(40000 + (i % 20000), 9999, payload, raw.src, raw.host)
        ip = ipv4_header(raw.src, raw.host, 17, len(udp) + len(payload))
        raw.send(ip + udp + payload)
    unreachables = raw.count_icmp_type(3, drain_seconds=1.0)
    if unreachables == 0:
        return False, "no Port Unreachable at all - a closed port reads as a black hole"
    if unreachables > 60:
        return False, f"{unreachables} unreachables for {rounds} datagrams in an instant (unbudgeted reflector)"
    return True, f"{rounds} datagrams at a closed port -> {unreachables} unreachables (budgeted)"


def test_igmp_query_flood(raw, rounds=300):
    """Forged IGMP queries must not draw a report per group each.

    The responder used to check one byte and answer every query with a
    report per joined group, unbudgeted (M3). A query with a bad checksum
    draws nothing; a flood of good ones draws at most the reply budget.
    """
    def igmp_query(good):
        q = bytearray([0x11, 100, 0, 0, 0, 0, 0, 0])
        s = 0
        for i in range(0, 8, 2):
            s += (q[i] << 8) | q[i + 1]
        s = (s & 0xFFFF) + (s >> 16)
        cs = (~s) & 0xFFFF
        if not good:
            cs ^= 1
        q[2], q[3] = cs >> 8, cs & 0xFF
        return bytes(q)

    bad = igmp_query(False)
    ip = ipv4_header(raw.src, "224.0.0.1", 2, len(bad))
    for _ in range(20):
        raw.send_frame_to_broadcast(ip + bad)
    if raw.count_igmp_reports(0.5):
        return False, "a query with a bad IGMP checksum drew a report"
    good = igmp_query(True)
    ipg = ipv4_header(raw.src, "224.0.0.1", 2, len(good))
    for _ in range(rounds):
        raw.send_frame_to_broadcast(ipg + good)
    reports = raw.count_igmp_reports(1.0)
    # The device joins a handful of groups (mDNS, PTP, metrics); at 50
    # answered queries per second and up to four groups, ~200 is the ceiling
    # for a budgeted responder; an unbudgeted one sends rounds * groups.
    if reports > 250:
        return False, f"{reports} IGMP reports for {rounds} queries in an instant (unbudgeted)"
    return True, f"{rounds} queries -> {reports} reports (budgeted)"


def test_arp_flood(raw, rounds=200):
    """Flood unsolicited ARP replies, including a forged one for ourselves.

    Two attacks in one. The bulk of the flood claims addresses nobody is
    using: a cache that accepts announcements it never asked for fills up with
    them and evicts the neighbours actually in use. Interleaved with it are
    replies claiming *this tester's* address at a bogus MAC - the classic ARP
    spoof, which redirects everything the device sends to us into a black
    hole.

    The assertion is the device's NEXT reply to this host, a UDP echo sent
    the moment the flood ends: it follows the device's cache, so a landed spoof
    sends it to the forged MAC. The recovery check after the test cannot see
    that - this host re-confirms its own entry for the device with a unicast ARP
    request, which corrects the poisoned one within seconds: a mutant that took
    every spoof (40 of 200 not refused) passed it, and fails this (2026-11-24).
    One echo just before the flood leaves neither cache anything to resolve.
    """
    if not udp_echoes(raw.host):
        return False, "the device did not echo UDP before the flood"
    sent = 0
    bogus = bytes([0x02, 0xDE, 0xAD, 0xBE, 0xEF, 0x01])
    for i in range(rounds):
        if i % 5 == 0:
            spa = raw.src                      # "I am the tester" - at the wrong MAC
            sha = bogus
        else:
            spa = f"{raw.host.rsplit('.', 1)[0]}.{(i % 200) + 20}"
            sha = bytes([0x02, 0x11, 0x22, 0x33, 0x44, i & 0xFF])
        if raw.send_arp(op=2, sender_mac=sha, sender_ip=spa, target_ip=raw.host):
            sent += 1
    if sent == 0:
        return True, "skipped: link-layer injection unavailable"
    via = " (forged in the ARP payload only: a WiFi station link)" if raw.station_link else ""
    detail = f"{sent} unsolicited ARP replies injected ({rounds // 5} spoofing the tester){via}"
    if not udp_echoes(raw.host):
        return False, detail + "; the device's next reply to this host was lost - a spoof landed"
    return True, detail


def udp_echoes(host, tries=3, timeout=0.5):
    """Does the device echo a UDP datagram (UDP_ECHO_PORT) within `tries` sends? Retries cover a lossy radio link;
    they stay well inside the ~30 s an entry of this host's neighbour cache is trusted without a new ARP request."""
    probe = b"arp-flood-check"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        for _ in range(tries):
            sock.sendto(probe, (host, UDP_ECHO_PORT))
            try:
                if sock.recv(len(probe) + 1) == probe:
                    return True
            except OSError:
                pass
    return False


def _ghost_open(raw, ip, mac, sport, seq, port, mss):
    """A connection to `port` on behalf of the ghost `ip`, its SYN offering `mss` and a 64 KiB window.

    Returns the device's initial sequence number, or None. The device's ARP request for the ghost is answered here.
    """
    syn = tcp_header(sport, port, seq, 0, 0x02, ip, raw.host, window=65535,
                     options=struct.pack("!BBH", 2, 4, mss))
    raw.send_frame_from(mac, ipv4_header(ip, raw.host, 6, len(syn)) + syn)
    isn = None
    for frame in _ghost_frames(raw, ip, mac, 3.0, until=lambda f: f["syn_ack"]):
        if frame["sport"] == port and frame["dport"] == sport and frame["syn_ack"]:
            isn = frame["seq"]
    if isn is not None:
        ack = tcp_header(sport, port, seq + 1, isn + 1,
                         0x10, ip, raw.host, window=65535)
        raw.send_frame_from(mac, ipv4_header(ip, raw.host, 6, len(ack)) + ack)
    return isn


def _ghost_frames(raw, ip, mac, seconds, until=None):
    """The device's IPv4 frames to the ghost `ip` for `seconds` (or up to the first one `until` takes), each a dict:
    the IP header and total length, whether it is a fragment, and for a whole TCP segment its ports, sequence number,
    payload length and whether it is a SYN-ACK. ARP requests for the ghost are answered on the way."""
    def ip_bytes(a):
        return bytes(int(x) for x in a.split("."))
    frames = []
    deadline = time.time() + seconds
    while time.time() < deadline:
        raw.packet_sock.settimeout(max(0.02, deadline - time.time()))
        try:
            frame = raw.packet_sock.recv(2048)
        except (socket.timeout, OSError):
            break
        if len(frame) < 42:
            continue
        if frame[12:14] == b"\x08\x06":
            arp = frame[14:42]
            if struct.unpack_from("!H", arp, 6)[0] == 1 and arp[24:28] == ip_bytes(ip):
                raw.send_arp(op=2, sender_mac=mac,
                             sender_ip=ip, target_ip=raw.host)
            continue
        if frame[12:14] != b"\x08\x00" or frame[14 + 9] != 6 or frame[14 + 16:14 + 20] != ip_bytes(ip):
            continue
        ihl = (frame[14] & 0x0F) * 4
        total, _, offset = struct.unpack_from("!HHH", frame, 16)
        one = {"ip": frame[14:14 + ihl], "total": total, "fragment": bool(offset & 0x3FFF), "at": time.monotonic(),
               "sport": None, "dport": None, "seq": None, "length": 0, "syn_ack": False, "tcp": b""}
        t = frame[14 + ihl:14 + total]
        if not one["fragment"] and len(t) >= 20:
            one["sport"], one["dport"], one["seq"] = struct.unpack_from(
                "!HHI", t, 0)
            one["length"] = len(t) - (t[12] >> 4) * 4
            one["syn_ack"] = (t[13] & 0x12) == 0x12
            one["tcp"] = t
        frames.append(one)
        if until is not None and until(one):
            break
    return frames


def test_path_mtu(raw):
    """Tell the device its segments are too big, and check it adapts.

    We set Don't Fragment on everything we send, so a router that cannot
    forward a full-size segment answers with "fragmentation needed". A stack
    that ignores that message black-holes: the handshake (small segments) works
    perfectly, then every full-size data segment vanishes and the connection
    hangs forever. It is one of the most confusing failures in networking, and
    it is entirely self-inflicted.

    The report has to quote a segment the device still has in flight: the stack acts on a report about TCP only when
    the quoted sequence number lies between SND.UNA and SND.NXT (RFC 5927 section 4.1), and learns the destination's
    path MTU only then (Linux v6.12 tcp_v4_err: the route learns in tcp_v4_mtu_reduced, after that check). A segment
    to this host's kernel is acknowledged before any report could arrive, so the connection is driven from raw sockets
    on behalf of an address nobody owns (as test_initial_window does): its SYN offers MSS 1460 and a 64 KiB window,
    and nothing it is sent is acknowledged. The test forges "fragmentation needed, next hop MTU 576" quoting one of
    those full-size segments, then checks that the connection sends what is outstanding again in datagrams of 576 B
    at most, and that the NEXT connection from that address sends no larger ones and no fragments - the path MTU
    holds for the destination (RFC 1191 section 6.4), not for the connection quoted.
    """
    if raw.packet_sock is None or raw.device_mac is None or raw.host_mac is None:
        return True, "skipped: link-layer injection unavailable"
    net = raw.host.rsplit(".", 1)[0]
    mac = bytes(int(b, 16) for b in raw.host_mac.split(":"))
    seq = 0x60000

    def close(ip, port):
        rst = tcp_header(port, SOURCE_PORT, seq + 1, 0, 0x04, ip, raw.host)
        raw.send_frame_from(mac, ipv4_header(ip, raw.host, 6, len(rst)) + rst)

    # An address whose path the device does not know yet: a run before this one on the same boot taught it 576 B for
    # its address, for ten minutes (RFC 1191 section 6.3), so the next one along is tried.
    ip = None
    for last in range(234, 240):
        candidate = raw.free_ghost_address(f"{net}.{last}")
        if candidate is None:
            break
        sport = 41234 + last - 234
        if _ghost_open(raw, candidate, mac, sport, seq, SOURCE_PORT, 1460) is None:
            return False, "could not establish the impersonated connection"
        # Its initial window, none of it acknowledged: every segment of it is in flight. Half a second: the
        # connection's retransmission timer stands at tcpRtoStart, 1 s (its SYN-ACK waited for this address's ARP,
        # so the handshake gave no RTT sample: Tcp::sampleHandshake). A capture of 1 s put the report on the wire
        # with the timer's full-size retransmission of SND.UNA, ~0.1 ms apart, and the one that left first decided
        # the case (7 runs in 100 at nice 0; none in 150 at nice 10, where poll()'s timer slack is 5 ms, not 1).
        flight = [f for f in _ghost_frames(raw, candidate, mac, 0.5)
                  if f["sport"] == SOURCE_PORT and f["dport"] == sport and f["length"] > 0]
        big = [f for f in flight if f["total"] > 576]
        if big:
            ip = candidate
            break
        close(candidate, sport)
    if ip is None:
        return False, "the device sent no segment larger than 576 B to a peer offering MSS 1460, at six addresses"
    # the first segment sent: SND.UNA, as nothing was acknowledged
    una = flight[0]["seq"]

    # ICMP type 3 code 4, next-hop MTU 576, quoting a full-size segment in flight: its IP header and the first eight
    # bytes of its TCP header, from this host as the router that could not forward it.
    quoted = big[0]["ip"] + big[0]["tcp"][:8]
    body = struct.pack("!BBHHH", 3, 4, 0, 0, 576) + quoted
    icmp = struct.pack("!BBHHH", 3, 4, checksum(body), 0, 576) + quoted
    for _ in range(3):
        raw.send(ipv4_header(raw.src, raw.host, 1, len(icmp)) + icmp)
    reported = time.monotonic()

    # The connection sends what is outstanding again, at the new size (Tcp::onPathMtu rewinds to SND.UNA), at once:
    # within 100 ms, long before the timer's 1 s, so a stack that only learns the size and leaves the resend to its
    # retransmission timer fails here. Judged from that resend on: anything before it left before the device read
    # the report.
    seen = [f for f in _ghost_frames(raw, ip, mac, 1.5)
            if f["fragment"] or (f["sport"] == SOURCE_PORT and f["dport"] == sport and f["length"] > 0)]
    close(ip, sport)
    took = next((i for i, f in enumerate(seen)
                 if not f["fragment"] and f["seq"] == una and f["total"] <= 576), None)
    if took is None:
        return False, (f"the report did not take: nothing was sent again from SND.UNA in 576 B at most "
                       f"({len(seen)} frames after it)")
    if seen[took]["at"] - reported > 0.1:
        return False, (f"the report took only on the retransmission timer: SND.UNA went again in 576 B "
                       f"{(seen[took]['at'] - reported) * 1e3:.0f} ms after it, not at once")
    again = seen[took:]
    if any(f["fragment"] or f["total"] > 576 for f in again):
        longest = max(f["total"] for f in again)
        return False, f"after the report the connection still sends datagrams of {longest} B or fragments"

    # The NEXT connection from that address: the report holds for the host, not for the connection it quoted.
    # Until 2026-12-14 every full segment of it left in three fragments, for ten minutes.
    if _ghost_open(raw, ip, mac, sport + 1, seq, SOURCE_PORT, 1460) is None:
        return False, "could not establish the second impersonated connection"
    second = [f for f in _ghost_frames(raw, ip, mac, 1.0)
              if f["fragment"] or (f["sport"] == SOURCE_PORT and f["dport"] == sport + 1 and f["length"] > 0)]
    close(ip, sport + 1)
    fragments = sum(f["fragment"] for f in second)
    longest = max((f["total"] for f in second), default=0)
    if fragments:
        return False, (f"a connection opened after the report sends in fragments "
                       f"({fragments} of {len(second)} frames)")
    if not second or longest > 576:
        return False, f"a connection opened after the report: {len(second)} datagrams, the longest {longest} B"
    return True, (f"a report quoting a segment in flight ({big[0]['total']} B) took: the flight went again in "
                  f"{max(f['total'] for f in again)} B datagrams, and the next connection sends {longest} B "
                  f"datagrams and no fragments")


def test_keepalive_reclaim(raw, victims=26, settle=80):
    """Peers that establish a connection and then genuinely vanish.

    Not a half-open (the handshake completes and the application accepts the
    connection) and not a reset (nothing is ever sent again). This is a station
    that walked out of range, or a process killed with the cable already
    unplugged - and it is the one case neither half-open eviction nor the RST
    path covers. Only keepalive reclaims these.

    The peers have to be impersonated: a real kernel socket cannot vanish,
    because the kernel answers with a RST the moment the device probes it. So
    the handshakes are driven from raw sockets on behalf of addresses nobody
    owns, and the device's ARP requests for those addresses are answered by us.

    The assertion is in two halves, and both matter: with every slot held, new
    connections must be refused; once keepalive gives up on the ghosts, they
    must work again.
    """
    if raw.packet_sock is None or raw.device_mac is None:
        return True, "skipped: link-layer injection unavailable"

    net = raw.host.rsplit(".", 1)[0]
    # The ghosts use OUR hardware address deliberately. An invented MAC would
    # be more realistic, but the device's replies would then be addressed to a
    # MAC this NIC does not own, and would be dropped before the sniffer sees
    # them (no promiscuous mode). Using our own keeps the replies visible; the
    # IP still belongs to nobody, so the kernel drops the TCP silently instead
    # of answering with a RST - which is exactly the "vanished" behaviour the
    # test needs.
    mac = bytes(int(b, 16) for b in raw.host_mac.split(":"))
    peers = [(f"{net}.{200 + i}", mac, 40000 + i) for i in range(victims)]

    def ip_bytes(a):
        return bytes(int(x) for x in a.split("."))

    established = 0
    for ip, mac, sport in peers:
        seq = 0x1000 + sport
        tcp = tcp_header(sport, ECHO_PORT, seq, 0, 0x02, ip, raw.host)   # SYN
        raw.send_frame_from(mac, ipv4_header(ip, raw.host, 6, len(tcp)) + tcp)

        # The device needs this peer's hardware address before it can reply,
        # and nobody else is going to answer for an address that does not
        # exist. Watch for the request and the SYN-ACK together.
        device_isn = None
        deadline = time.time() + 3.0
        while time.time() < deadline and device_isn is None:
            raw.packet_sock.settimeout(max(0.02, deadline - time.time()))
            try:
                frame = raw.packet_sock.recv(2048)
            except (socket.timeout, OSError):
                break
            if len(frame) < 42:
                continue
            ethertype = frame[12:14]

            if ethertype == b"\x08\x06":                      # ARP
                arp = frame[14:42]
                if struct.unpack_from("!H", arp, 6)[0] != 1:    # request only
                    continue
                # asking for our ghost?
                if arp[24:28] != ip_bytes(ip):
                    continue
                raw.send_arp(op=2, sender_mac=mac,
                             sender_ip=ip, target_ip=raw.host)
                continue

            if ethertype != b"\x08\x00":
                continue
            ihl = (frame[14] & 0x0F) * 4
            ip_hdr = frame[14:14 + ihl]
            if len(ip_hdr) < 20 or ip_hdr[9] != 6:
                continue
            # addressed to this ghost
            if ip_hdr[16:20] != ip_bytes(ip):
                continue
            tcp_hdr = frame[14 + ihl:]
            if len(tcp_hdr) < 20:
                continue
            s_port, d_port = struct.unpack_from("!HH", tcp_hdr, 0)
            flags = tcp_hdr[13]
            if s_port != ECHO_PORT or d_port != sport:
                continue
            if (flags & 0x12) == 0x12:                          # SYN|ACK
                device_isn = struct.unpack_from("!I", tcp_hdr, 4)[0]

        if device_isn is None:
            continue

        # Complete the handshake, then never speak again.
        ack = tcp_header(sport, ECHO_PORT, seq + 1,
                         device_isn + 1, 0x10, ip, raw.host)
        raw.send_frame_from(mac, ipv4_header(ip, raw.host, 6, len(ack)) + ack)
        established += 1

    if established == 0:
        return False, "could not establish any impersonated connection"

    # How much of the pool do the ghosts actually hold? Count how many real
    # connections still fit - a binary "is it blocked" claims more than the
    # measurement supports, because a few handshakes always fail to complete.
    time.sleep(1.0)

    # A connection counts once it ECHOES, not once connect() returns: the listen backlog
    # (kvasir_devices TcpBacklog.hpp) answers every SYN with a SYN-ACK whether or not a pool
    # slot is free, and with the pool full refuses only the third leg - so connect() succeeded
    # 24 of 24 times with the ghosts holding every slot, and the test failed on the first board
    # run after the backlog landed (2026-11-24, "24 connections fitted while the ghosts held
    # the pool, 24 afterwards"). Data on a connection whose third leg was refused is not echoed
    # until a slot frees.
    probe = b"k"

    def count_openable(limit=24):
        opened = []
        try:
            for _ in range(limit):
                c = socket.socket()
                c.settimeout(3.0)
                try:
                    c.connect((raw.host, ECHO_PORT))
                    c.sendall(probe)
                    if c.recv(len(probe)) != probe:
                        c.close()
                        break
                    opened.append(c)
                except OSError:
                    c.close()
                    break
            return len(opened)
        finally:
            for c in opened:
                c.close()

    while_held = count_openable()

    # Keepalive: 30s idle, then TcpKeepaliveProbes probes 5s apart. Give it room.
    time.sleep(settle)

    after = count_openable()
    if after == 0 or not recovers(raw.host, timeout=25.0):
        return False, (f"{established} vanished peers still hold their slots after "
                       f"{settle}s - keepalive is not reclaiming them")
    if after <= while_held:
        return False, (f"no slots came back: {while_held} connections fitted while the ghosts "
                       f"held the pool, {after} afterwards")
    return True, (f"{established} peers vanished mid-session; only {while_held} new connections "
                  f"fitted while they held slots, {after} once keepalive reclaimed them")


def _ghost_handshake(raw, ip, mac, sport, seq):
    """Drive a three-way handshake on behalf of an address nobody owns.

    Returns the device's initial sequence number, or None. The device has to
    ARP for the ghost first, so its request is answered here.
    """
    def ip_bytes(a):
        return bytes(int(x) for x in a.split("."))

    tcp = tcp_header(sport, ECHO_PORT, seq, 0, 0x02, ip, raw.host)
    raw.send_frame_from(mac, ipv4_header(ip, raw.host, 6, len(tcp)) + tcp)

    device_isn = None
    deadline = time.time() + 3.0
    while time.time() < deadline and device_isn is None:
        raw.packet_sock.settimeout(max(0.02, deadline - time.time()))
        try:
            frame = raw.packet_sock.recv(2048)
        except (socket.timeout, OSError):
            break
        if len(frame) < 42:
            continue
        if frame[12:14] == b"\x08\x06":
            arp = frame[14:42]
            if struct.unpack_from("!H", arp, 6)[0] == 1 and arp[24:28] == ip_bytes(ip):
                raw.send_arp(op=2, sender_mac=mac,
                             sender_ip=ip, target_ip=raw.host)
            continue
        if frame[12:14] != b"\x08\x00":
            continue
        ihl = (frame[14] & 0x0F) * 4
        if frame[14 + 9] != 6 or frame[14 + 16:14 + 20] != ip_bytes(ip):
            continue
        t = frame[14 + ihl:]
        if len(t) < 20:
            continue
        s_port, d_port = struct.unpack_from("!HH", t, 0)
        if s_port == ECHO_PORT and d_port == sport and (t[13] & 0x12) == 0x12:
            device_isn = struct.unpack_from("!I", t, 4)[0]

    if device_isn is not None:
        ack = tcp_header(sport, ECHO_PORT, seq + 1,
                         device_isn + 1, 0x10, ip, raw.host)
        raw.send_frame_from(mac, ipv4_header(ip, raw.host, 6, len(ack)) + ack)
    return device_isn


def _collect_ghost_payload(raw, ip, mac, sport, want, seconds, our_seq):
    """Reassemble the payload the device sends to a ghost, in sequence order.

    Acknowledges as it goes. Without that the device sends one segment and then
    waits - correctly, because Nagle holds a partial segment while anything is
    unacknowledged - and the collector would conclude that data was lost when
    it is merely waiting for us to behave like a TCP peer.
    """
    def ip_bytes(a):
        return bytes(int(x) for x in a.split("."))

    chunks = {}
    deadline = time.time() + seconds
    while time.time() < deadline and sum(len(v) for v in chunks.values()) < want:
        raw.packet_sock.settimeout(max(0.02, deadline - time.time()))
        try:
            frame = raw.packet_sock.recv(2048)
        except (socket.timeout, OSError):
            break
        if len(frame) < 42 or frame[12:14] != b"\x08\x00":
            continue
        ihl = (frame[14] & 0x0F) * 4
        if frame[14 + 9] != 6 or frame[14 + 16:14 + 20] != ip_bytes(ip):
            continue
        total = struct.unpack_from("!H", frame, 16)[0]
        t = frame[14 + ihl:14 + total]
        if len(t) < 20:
            continue
        s_port, d_port = struct.unpack_from("!HH", t, 0)
        if s_port != ECHO_PORT or d_port != sport:
            continue
        doff = (t[12] >> 4) * 4
        payload = t[doff:]
        if payload:
            seg_seq = struct.unpack_from("!I", t, 4)[0]
            chunks[seg_seq] = payload
            # Acknowledge everything contiguous we now hold, so the device is
            # free to send the rest.
            ack_to = None
            for k in sorted(chunks):
                if ack_to is None or k == ack_to:
                    ack_to = k + len(chunks[k])
            if ack_to is not None:
                ack = tcp_header(sport, ECHO_PORT, our_seq,
                                 ack_to, 0x10, ip, raw.host)
                raw.send_frame_from(mac, ipv4_header(
                    ip, raw.host, 6, len(ack)) + ack)
    return b"".join(chunks[k] for k in sorted(chunks))


def test_tcp_reordering(raw):
    """Deliver a stream out of order and check it is reassembled.

    A stack without an out-of-order cache throws away everything that arrives
    ahead of a gap, so the sender has to resend all of it. That costs
    throughput on any lossy link - and WiFi is one - but it is invisible to
    every test that delivers segments in order, which is every test that goes
    through a kernel socket.

    Driving the connection from raw sockets is the only way to control the
    order precisely: the segments are handed to the device as 3, 1, 2, and the
    echo that comes back must read 1, 2, 3.
    """
    if raw.packet_sock is None or raw.device_mac is None or raw.host_mac is None:
        return True, "skipped: link-layer injection unavailable"

    net = raw.host.rsplit(".", 1)[0]
    ip = raw.free_ghost_address(f"{net}.231")
    if ip is None:
        return True, "skipped: no unclaimed address to impersonate on this link"
    mac = bytes(int(b, 16) for b in raw.host_mac.split(":"))
    sport = 41231
    seq = 0x30000

    isn = _ghost_handshake(raw, ip, mac, sport, seq)
    if isn is None:
        return False, "could not establish the impersonated connection"

    part = 200
    a = b"A" * part
    b = b"B" * part
    c = b"C" * part
    base = seq + 1

    # Out of order on purpose: the last segment first, then the first, then the
    # middle one that closes the gap.
    for offset, chunk in ((2 * part, c), (0, a), (part, b)):
        tcp = tcp_header(sport, ECHO_PORT, base + offset,
                         isn + 1, 0x18, ip, raw.host, chunk)
        raw.send_frame_from(mac, ipv4_header(ip, raw.host, 6, len(tcp) + len(chunk))
                            + tcp + chunk)
        time.sleep(0.05)

    echoed = _collect_ghost_payload(raw, ip, mac, sport, 3 * part, seconds=6.0,
                                    our_seq=base + 3 * part)

    # Tidy up: reset the connection so the slot is not left to keepalive.
    rst = tcp_header(sport, ECHO_PORT, base + 3 *
                     part, isn + 1, 0x04, ip, raw.host)
    raw.send_frame_from(mac, ipv4_header(ip, raw.host, 6, len(rst)) + rst)

    expected = a + b + c
    if not echoed:
        return False, "the device echoed nothing at all - out-of-order data was dropped"
    if len(echoed) < len(expected):
        return False, (f"only {len(echoed)}/{len(expected)} bytes came back - segments ahead "
                       "of the gap were discarded")
    if echoed[:len(expected)] != expected:
        return False, "the reassembled stream is in the wrong order"
    return True, f"segments delivered 3-1-2 were reassembled and echoed as 1-2-3 ({len(expected)} B)"


def test_fast_retransmit(raw):
    """Make the device lose a segment, then ask for it with duplicate ACKs.

    Recovering a lost segment has two speeds. The slow one is the
    retransmission timeout - at least tens of milliseconds here, and it backs
    off. The fast one is RFC 5681 fast retransmit: three duplicate ACKs say
    "later segments arrived, the one before them did not", and a stack that
    understands that resends immediately.

    The difference is invisible unless you can control the acknowledgements
    exactly, which means driving the connection from raw sockets. We let the
    device send, deliberately withhold the acknowledgement for one segment
    while acknowledging nothing further, and time how long the retransmission
    takes.
    """
    if raw.packet_sock is None or raw.device_mac is None or raw.host_mac is None:
        return True, "skipped: link-layer injection unavailable"

    def ip_bytes(a):
        return bytes(int(x) for x in a.split("."))

    net = raw.host.rsplit(".", 1)[0]
    ip = raw.free_ghost_address(f"{net}.232")
    if ip is None:
        return True, "skipped: no unclaimed address to impersonate on this link"
    mac = bytes(int(b, 16) for b in raw.host_mac.split(":"))
    sport = 41232
    seq = 0x40000

    # Connect to the port where the device sends continuously.
    tcp = tcp_header(sport, SOURCE_PORT, seq, 0, 0x02, ip, raw.host)
    raw.send_frame_from(mac, ipv4_header(ip, raw.host, 6, len(tcp)) + tcp)

    isn = None
    deadline = time.time() + 3.0
    while time.time() < deadline and isn is None:
        raw.packet_sock.settimeout(max(0.02, deadline - time.time()))
        try:
            frame = raw.packet_sock.recv(2048)
        except (socket.timeout, OSError):
            break
        if len(frame) < 42:
            continue
        if frame[12:14] == b"\x08\x06":
            arp = frame[14:42]
            if struct.unpack_from("!H", arp, 6)[0] == 1 and arp[24:28] == ip_bytes(ip):
                raw.send_arp(op=2, sender_mac=mac,
                             sender_ip=ip, target_ip=raw.host)
            continue
        if frame[12:14] != b"\x08\x00" or frame[14 + 9] != 6:
            continue
        if frame[14 + 16:14 + 20] != ip_bytes(ip):
            continue
        ihl = (frame[14] & 0x0F) * 4
        t = frame[14 + ihl:]
        if len(t) < 20:
            continue
        s_port, d_port = struct.unpack_from("!HH", t, 0)
        if s_port == SOURCE_PORT and d_port == sport and (t[13] & 0x12) == 0x12:
            isn = struct.unpack_from("!I", t, 4)[0]
    if isn is None:
        return False, "could not establish the impersonated connection"

    ack = tcp_header(sport, SOURCE_PORT, seq + 1, isn + 1, 0x10, ip, raw.host)
    raw.send_frame_from(mac, ipv4_header(ip, raw.host, 6, len(ack)) + ack)

    def read_segment(timeout):
        end = time.time() + timeout
        while time.time() < end:
            raw.packet_sock.settimeout(max(0.02, end - time.time()))
            try:
                frame = raw.packet_sock.recv(2048)
            except (socket.timeout, OSError):
                return None
            if len(frame) < 42 or frame[12:14] != b"\x08\x00" or frame[14 + 9] != 6:
                continue
            if frame[14 + 16:14 + 20] != ip_bytes(ip):
                continue
            ihl = (frame[14] & 0x0F) * 4
            total = struct.unpack_from("!H", frame, 16)[0]
            t = frame[14 + ihl:14 + total]
            if len(t) < 20:
                continue
            s_port, d_port = struct.unpack_from("!HH", t, 0)
            if s_port != SOURCE_PORT or d_port != sport:
                continue
            doff = (t[12] >> 4) * 4
            payload = t[doff:]
            if payload:
                return struct.unpack_from("!I", t, 4)[0], len(payload)
        return None

    first = read_segment(5.0)
    if first is None:
        return False, "the device sent no data to acknowledge"
    hole_seq, hole_len = first

    # Take a few more segments without acknowledging any of them: from the
    # device's point of view everything after `hole_seq` arrived and
    # `hole_seq` itself did not.
    #
    # Within 300 ms, and only segments BEHIND the hole: the retransmission timer
    # starts at a second, and a device with two segments to send resends the
    # hole then. Waiting two seconds for each of three segments let the timer
    # run out every time and counted its resends as later segments - the case
    # passed on what a device answers after a timeout, and after one a stack
    # that follows RFC 6582 section 3.2 starts no fast retransmit.
    later = 0
    gathering = time.time() + 0.3
    while later < 3 and time.time() < gathering:
        seg = read_segment(max(0.02, gathering - time.time()))
        if seg is not None and ((seg[0] - hole_seq) & 0xFFFFFFFF) in range(1, 0x80000000):
            later += 1
    if later == 0:
        return True, "skipped: the device stopped sending before a gap could form"

    # Three duplicate acknowledgements, all naming the missing byte.
    for _ in range(3):
        dup = tcp_header(sport, SOURCE_PORT, seq + 1,
                         hole_seq, 0x10, ip, raw.host)
        raw.send_frame_from(mac, ipv4_header(ip, raw.host, 6, len(dup)) + dup)
        time.sleep(0.002)

    started = time.time()
    resent_after = None
    end = time.time() + 3.0
    while time.time() < end:
        seg = read_segment(max(0.05, end - time.time()))
        if seg is None:
            break
        if seg[0] == hole_seq:
            resent_after = time.time() - started
            break

    # Tidy up.
    rst = tcp_header(sport, SOURCE_PORT, seq + 1, 0, 0x04, ip, raw.host)
    raw.send_frame_from(mac, ipv4_header(ip, raw.host, 6, len(rst)) + rst)

    if resent_after is None:
        return False, "the missing segment was never retransmitted"
    ms = resent_after * 1000
    # The retransmission timeout floor is TcpRtoMinMs (60 ms) and it backs off;
    # anything comfortably under that could only have come from fast retransmit.
    if ms > 55:
        return False, (f"the segment came back after {ms:.0f} ms - that is the timeout, "
                       "not fast retransmit")
    return True, f"3 duplicate ACKs pulled the lost segment back in {ms:.1f} ms"


def test_initial_window(raw):
    """Measure how much the device puts in flight before anything is acked.

    We advertise a large receive window and then say nothing. A stack with no
    congestion control fills that window immediately - it has no other limit.
    A stack that implements RFC 5681 sends only its initial congestion window
    and waits, because the path has not yet proven it can carry more.

    The two are far enough apart to tell apart from outside: the initial window
    is a few segments, the send buffer is kilobytes.
    """
    if raw.packet_sock is None or raw.device_mac is None or raw.host_mac is None:
        return True, "skipped: link-layer injection unavailable"

    def ip_bytes(a):
        return bytes(int(x) for x in a.split("."))

    net = raw.host.rsplit(".", 1)[0]
    ip = raw.free_ghost_address(f"{net}.233")
    if ip is None:
        return True, "skipped: no unclaimed address to impersonate on this link"
    mac = bytes(int(b, 16) for b in raw.host_mac.split(":"))
    sport = 41233
    seq = 0x50000

    # A deliberately huge advertised window: the only thing that can hold the
    # device back now is its own congestion window.
    tcp = tcp_header(sport, SOURCE_PORT, seq, 0,
                     0x02, ip, raw.host, window=65535)
    raw.send_frame_from(mac, ipv4_header(ip, raw.host, 6, len(tcp)) + tcp)

    isn = None
    deadline = time.time() + 3.0
    while time.time() < deadline and isn is None:
        raw.packet_sock.settimeout(max(0.02, deadline - time.time()))
        try:
            frame = raw.packet_sock.recv(2048)
        except (socket.timeout, OSError):
            break
        if len(frame) < 42:
            continue
        if frame[12:14] == b"\x08\x06":
            arp = frame[14:42]
            if struct.unpack_from("!H", arp, 6)[0] == 1 and arp[24:28] == ip_bytes(ip):
                raw.send_arp(op=2, sender_mac=mac,
                             sender_ip=ip, target_ip=raw.host)
            continue
        if frame[12:14] != b"\x08\x00" or frame[14 + 9] != 6:
            continue
        if frame[14 + 16:14 + 20] != ip_bytes(ip):
            continue
        ihl = (frame[14] & 0x0F) * 4
        t = frame[14 + ihl:]
        if len(t) < 20:
            continue
        s_port, d_port = struct.unpack_from("!HH", t, 0)
        if s_port == SOURCE_PORT and d_port == sport and (t[13] & 0x12) == 0x12:
            isn = struct.unpack_from("!I", t, 4)[0]
    if isn is None:
        return False, "could not establish the impersonated connection"

    ack = tcp_header(sport, SOURCE_PORT, seq + 1, isn +
                     1, 0x10, ip, raw.host, window=65535)
    raw.send_frame_from(mac, ipv4_header(ip, raw.host, 6, len(ack)) + ack)

    # Now say nothing at all for a while, and total up what arrives.
    in_flight = {}
    end = time.time() + 1.5
    while time.time() < end:
        raw.packet_sock.settimeout(max(0.02, end - time.time()))
        try:
            frame = raw.packet_sock.recv(2048)
        except (socket.timeout, OSError):
            break
        if len(frame) < 42 or frame[12:14] != b"\x08\x00" or frame[14 + 9] != 6:
            continue
        if frame[14 + 16:14 + 20] != ip_bytes(ip):
            continue
        ihl = (frame[14] & 0x0F) * 4
        total = struct.unpack_from("!H", frame, 16)[0]
        t = frame[14 + ihl:14 + total]
        if len(t) < 20:
            continue
        s_port, d_port = struct.unpack_from("!HH", t, 0)
        if s_port != SOURCE_PORT or d_port != sport:
            continue
        doff = (t[12] >> 4) * 4
        payload = t[doff:]
        if payload:
            in_flight[struct.unpack_from("!I", t, 4)[0]] = len(payload)

    rst = tcp_header(sport, SOURCE_PORT, seq + 1, 0, 0x04, ip, raw.host)
    raw.send_frame_from(mac, ipv4_header(ip, raw.host, 6, len(rst)) + rst)

    # Distinct sequence numbers only: retransmissions of the same segment are
    # the timer doing its job, not the window opening.
    unique = sum(in_flight.values())
    if unique == 0:
        return False, "the device sent nothing"
    # Without congestion control the limit would be the send buffer (8 KiB
    # here) or the 64 KiB window we advertised. With it, a few segments.
    if unique > 4096:
        return False, (f"{unique} B went out unacknowledged into a 64 KiB window - "
                       "that is the send buffer, not a congestion window")
    return True, (f"{unique} B in flight before any acknowledgement, into a 64 KiB "
                  "advertised window - bounded by cwnd, not by the peer")


def test_truncated_frames(raw, rounds=24):
    """Frames that end mid-header, at every plausible cut point.

    Only reachable at the link layer; the kernel would never emit them.
    """
    full = ipv4_header(raw.src, raw.host, 17, 8) + udp_header(4451, UDP_ECHO_PORT, b"", raw.src,
                                                              raw.host)
    sent = 0
    refused = []
    for cut in range(1, min(len(full), rounds) + 1):
        try:
            if raw.send_frame(full[:cut]):
                sent += 1
        except OSError as e:
            # THE HOST KERNEL refused to put this on the wire, which is not a
            # result about the device at all.
            #
            # AF_PACKET rejects a frame shorter than the interface's minimum
            # header length with EINVAL, so the first few cut points are
            # unsendable on some links and sendable on others - it depends on
            # the driver, not on anything under test. This suite ran green for
            # months on the wired bench and failed on every single T1S run with
            # a bare `OSError: [Errno 22]`, which reads like the device
            # rejecting the frame and is the opposite: the frame never left.
            #
            # Record which cuts the host would not carry, keep going, and judge
            # the test on what actually reached the device.
            refused.append((cut, e.errno))
    if sent == 0:
        if refused:
            return True, (f"skipped: this host refused every truncation "
                          f"(shortest {14 + refused[0][0]} B, errno {refused[0][1]})")
        return True, "skipped: link-layer injection unavailable"
    note = f", {len(refused)} too short for this host" if refused else ""
    return True, f"{sent} frames truncated at every offset injected{note}"


TESTS = [
    ("ip-checksum", test_bad_ip_checksum, "corrupt IPv4 header checksum"),
    ("udp-checksum", test_bad_udp_checksum, "corrupt UDP checksum"),
    ("header-lengths", test_impossible_header_lengths,
     "impossible IHL / total length"),
    ("truncated", test_truncated_frames, "frames cut mid-header"),
    ("ip-version", test_wrong_ip_version, "bogus IP version nibble"),
    ("udp-length", test_udp_length_lies, "lying UDP length field"),
    ("frag-overlap", test_overlapping_fragments,
     "overlapping/out-of-order fragments"),
    ("frag-abandon", test_fragment_never_completed, "abandoned first-fragments"),
    ("tcp-forged", test_tcp_forged_segments, "forged/stray TCP segments"),
    ("tcp-offset", test_tcp_bad_data_offset, "impossible TCP data offset"),
    ("syn-flood", test_syn_flood, "half-open SYN flood"),
    ("syn-flood-silent", test_syn_flood_silent, "half-opens nobody ever answers"),
    ("blind-rst", test_blind_rst, "forged resets against a live connection"),
    ("isn-predict", test_isn_predictability, "initial sequence number structure"),
    ("smurf", test_smurf, "broadcast ping amplification"),
    ("port-unreachable-flood", test_port_unreachable_flood,
     "ICMP errors are budgeted (H1)"),
    ("igmp-query-flood", test_igmp_query_flood,
     "IGMP queries validated and budgeted (M3)"),
    ("arp-flood", test_arp_flood, "unsolicited ARP replies flooding the cache"),
    ("path-mtu", test_path_mtu, "ICMP fragmentation-needed handling"),
    ("keepalive-reclaim", test_keepalive_reclaim,
     "peers that establish then vanish"),
    ("tcp-reorder", test_tcp_reordering, "out-of-order delivery is reassembled"),
    ("fast-retransmit", test_fast_retransmit,
     "duplicate ACKs recover a loss quickly"),
    ("initial-window", test_initial_window, "the first burst is bounded by cwnd"),
]


def refused_note(raw):
    """What a result says about frames this host did not take at once; nothing when it took them all."""
    return f" [this host's queue was full {raw.refused} time(s), the frame was offered again]" if raw.refused else ""


class FullQueue:
    """The self-test's packet socket: a queue of `room` frames that sends `drain` of them in every pause."""

    def __init__(self, room, drain, error=errno.ENOBUFS):
        self.room, self.drain, self.error, self.queued, self.sent = room, drain, error, 0, []

    def send(self, frame):
        if self.queued >= self.room:
            raise OSError(self.error, os.strerror(self.error))
        self.queued += 1
        self.sent.append(frame)

    def pause(self, _seconds):
        self.queued = max(0, self.queued - self.drain)

    def settimeout(self, _seconds):
        pass

    def recv(self, _size):
        raise TimeoutError


class EchoDevice:
    """A device on the packet socket: drops and counts a wrong IPv4 header, puts fragments together, gives a datagram
    up at a partial overlap (or, with `merges`, takes the later copy) and echoes every whole one. `counts_drops=False`:
    it drops wrong headers and says nothing."""

    def __init__(self, merges=False, counts_drops=True):
        self.merges = merges
        self.counts_drops = counts_drops
        self.pieces = {}
        self.counts = dict.fromkeys(("frames_dropped_checksum", "frames_dropped_malformed", "reassembly_abandoned",
                                     "fragments_held", "fragments_reassembled"), 0)

    @staticmethod
    def wrong(packet):
        """The counter of the drop a wrong header is, or None."""
        length, total = (packet[0] & 15) * \
            4, struct.unpack("!H", packet[2:4])[0]
        if packet[0] >> 4 != 4 or not 20 <= length <= len(packet) or not length <= total <= len(packet):
            return "frames_dropped_malformed"
        return "frames_dropped_checksum" if checksum(packet[:length]) != 0 else None

    def send(self, frame):
        wrong = self.wrong(frame[14:])
        if wrong:
            self.counts[wrong] += self.counts_drops
            return
        ident, flags = struct.unpack("!HH", frame[18:22])
        body = frame[34:]
        if flags & 0x3FFF:
            body = self.whole(ident, (flags & 0x1FFF) * 8,
                              body, more=bool(flags & 0x2000))
        if body:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.sendto(body[8:], (socket.inet_ntoa(
                    frame[26:30]), struct.unpack("!H", body[:2])[0]))

    def whole(self, ident, start, body, more):
        """The datagram when this fragment completes it, else None."""
        held, end = self.pieces.setdefault(ident, ({}, []))
        new = dict(enumerate(body, start))
        if held.keys() & new.keys() and not self.merges:
            del self.pieces[ident]
            self.counts["reassembly_abandoned"] += 1
            return None
        held.update(new)
        if not more:
            end.append(start + len(body))
        if end and len(held) == end[0]:
            del self.pieces[ident]
            self.counts["fragments_reassembled"] += 1
            return bytes(held[i] for i in range(end[0]))
        self.counts["fragments_held"] += 1
        return None

    def fetch(self, _host):
        return {f"net.{name}": count for name, count in self.counts.items()}


class LostOnTheWay(EchoDevice):
    """The same device behind a wire that carries nothing."""

    def send(self, frame):
        pass


class BehindACollector:
    """An EchoDevice behind a bridge that drops wrong headers and collects fragments: whole datagrams alone come out."""

    def __init__(self):
        self.device = EchoDevice()
        self.bridge = EchoDevice()
        self.waiting = {}
        self.fetch = self.device.fetch

    def send(self, frame):
        if self.bridge.wrong(frame[14:]):
            return
        ident, flags = struct.unpack("!HH", frame[18:22])
        if not flags & 0x3FFF:
            self.device.send(frame)
            return
        self.waiting.setdefault(ident, []).append(frame)
        if self.bridge.whole(ident, (flags & 0x1FFF) * 8, frame[34:], more=bool(flags & 0x2000)):
            for piece in self.waiting.pop(ident):
                self.device.send(piece)


def self_test():
    """A host whose queue is full does not cost a test its frames, nor the device its verdict; the tests of wrong
    headers and of fragments see whether what they sent arrived as it was. Needs no device."""
    from unittest import mock

    def sender(queue):
        raw = object.__new__(RawSender)
        raw.refused, raw.packet_sock, raw.station_link = 0, queue, False
        raw.host, raw.src, raw.host_mac, raw.device_mac = "192.0.2.67", "192.0.2.1", "02:00:00:00:00:01", "02:00:00:00:00:02"
        return raw

    # The flood as it is, 20 bad and 300 good queries into a queue of 100: every one goes out, and the result says it.
    queue = FullQueue(room=100, drain=10)
    raw = sender(queue)
    with mock.patch.object(time, "sleep", queue.pause), mock.patch.object(RawSender.push, "__defaults__", (queue.pause,)), \
            mock.patch.object(RawSender, "count_igmp_reports", lambda *_: 0):
        ok, detail = test_igmp_query_flood(raw)
    assert ok and len(queue.sent) == 320, (ok, detail, len(queue.sent))
    assert raw.refused == 22 and "full 22 time(s)" in refused_note(
        raw), raw.refused

    # Each way to inject a frame waits; in the order it was given.
    for name, call in (("send_frame", lambda r, i: r.send_frame(bytes([i]))),
                       ("send_frame_to_broadcast", lambda r,
                        i: r.send_frame_to_broadcast(bytes([i]))),
                       ("send_frame_from", lambda r, i: r.send_frame_from(
                           b"\x02\0\0\0\0\x09", bytes([i]))),
                       ("send_arp", lambda r, i: r.send_arp(2, b"\x02\0\0\0\0\x09", "192.0.2.9", f"192.0.2.{i}"))):
        queue = FullQueue(room=2, drain=1)
        raw = sender(queue)
        with mock.patch.object(RawSender.push, "__defaults__", (queue.pause,)):
            assert all(call(raw, i) for i in range(5)), name
        assert [f[-1] for f in queue.sent] == list(
            range(5)) and raw.refused == 3, (name, queue.sent, raw.refused)

    # A queue that never drains ends the test at the bound, and any other error at once.
    for error, tries in ((errno.ENOBUFS, RawSender.REFUSED_TRIES), (errno.EINVAL, 0), (errno.ENETDOWN, 0)):
        queue = FullQueue(room=0, drain=0, error=error)
        raw = sender(queue)
        try:
            raw.push(b"x", queue.pause)
        except OSError as e:
            assert e.errno == error and raw.refused == tries, (e, raw.refused)
        else:
            raise AssertionError(f"errno {error} was swallowed")

    # Wrong headers and fragments: counted one by one and never echoed. Red: packets that arrive valid (what an
    # IP_HDRINCL socket makes of a wrong checksum), fragments that belong to no common datagram, a device that takes an
    # overlap, one that drops and does not say so, a wire that carries nothing. A collector on the way is a skip that
    # says what was seen.
    real_header = ipv4_header

    def valid(*args, **wrong):
        return real_header(*args)

    idents = iter(range(1, 0x10000))

    def apart(*args, ident=None, **more):
        return real_header(*args, ident=next(idents), **more)

    collected = "skipped: something on the way collects fragments and checks IPv4 itself (8 of 9 pieces sent, " \
                "0 held by the device after 1 s; after the last 8 held, 1 put together, 1 echoed); "
    direct = "; the path does not explain it (8 of 9 pieces sent, 8 held by the device after 1 s; after the last " \
             "8 held, 1 put together, 1 echoed)"
    lost = "; the path does not explain it (8 of 9 pieces sent, 0 held by the device after 1 s; after the last " \
           "0 held, 0 put together, 0 echoed)"
    header_tests = ((test_bad_ip_checksum, "25 packets with corrupt IP checksums", "checksum", 25),
                    (test_impossible_header_lengths,
                     "21 packets with impossible IHL/total-length", "malformed", 21),
                    (test_wrong_ip_version, "16 packets with IP version 0/5/7/15", "malformed", 16))
    cases = []
    for test, what, counter, sent in header_tests:
        said = f"{what} injected at layer 2: {{}} counted in net.frames_dropped_{counter}, {{}} echoed"
        cases += [(test, EchoDevice(), real_header, True, said.format(sent, 0)),
                  (test, EchoDevice(), valid, False, said.format(0, sent)),
                  (test, EchoDevice(counts_drops=False),
                   real_header, False, said.format(0, 0) + direct),
                  (test, LostOnTheWay(), real_header,
                   False, said.format(0, 0) + lost),
                  (test, BehindACollector(), real_header, True, collected + said.format(0, 0))]
    said = "10 datagrams with an overlapping fragment injected at layer 2: {} given up, {} echoed; {} of 1 without " \
           "an overlap echoed"
    cases += [(test_overlapping_fragments, EchoDevice(), real_header, True, said.format(10, 0, 1)),
              (test_overlapping_fragments, EchoDevice(),
               apart, False, said.format(0, 0, 0)),
              (test_overlapping_fragments, EchoDevice(merges=True),
               real_header, False, said.format(0, 10, 1)),
              (test_overlapping_fragments, LostOnTheWay(),
               real_header, False, said.format(0, 0, 0)),
              (test_overlapping_fragments, BehindACollector(), real_header, True, collected + said.format(0, 0, 1))]
    said = "15 abandoned first-fragments injected at layer 2: {} held (reassembly must time out)"
    cases += [(test_fragment_never_completed, EchoDevice(), real_header, True, said.format(15)),
              (test_fragment_never_completed, LostOnTheWay(),
               real_header, False, said.format(0) + lost),
              (test_fragment_never_completed, BehindACollector(), real_header, True, collected + said.format(0))]
    for test, device, header, passes, wanted in cases:
        raw = sender(device)
        raw.src = "127.0.0.1"
        with mock.patch.dict(globals(), ipv4_header=header), mock.patch.object(net_metrics, "fetch", device.fetch), \
                mock.patch.object(time, "sleep", lambda _seconds: None):
            result = test(raw)
        assert result == (passes, wanted), (test.__name__, type(
            device).__name__, header.__name__, result, wanted)

    # Nothing refused: nothing said.
    raw = sender(FullQueue(room=1000, drain=0))
    assert raw.send_frame(
        b"x") and raw.refused == 0 and refused_note(raw) == ""
    log("net_rawtest self-test: ok")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", nargs="?", default="192.168.1.186")
    ap.add_argument("-t", "--test", action="append", metavar="NAME",
                    help="run only the named test (repeatable); see --list")
    ap.add_argument("--list", action="store_true",
                    help="list test names, then exit")
    ap.add_argument("--check", action="store_true",
                    help="report whether raw sockets are available, then exit")
    ap.add_argument("--self-test", action="store_true",
                    help="check the waiting for room in this host's queue, without a device, then exit")
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    if args.check:
        # Check what the suite will ACTUALLY have, which means relaunching
        # through the helper exactly as a real run does. Reporting the state of
        # this process before the relaunch said "NOT available" on a perfectly
        # working setup - which is worse than useless, because the same
        # unavailability is what makes eleven tests skip, and a skip used to be
        # tallied as a pass.
        if not have_raw():
            relaunch_via_helper()   # does not return on success
        if have_raw():
            log("raw sockets available")
            return 0
        helper = "present" if os.access(HELPER, os.X_OK) else "not installed"
        log(f"raw sockets NOT available (capability helper: {helper})")
        log("  enable with: sudo ./scripts/enable_raw_tests.sh")
        return 1

    if not have_raw():
        relaunch_via_helper()   # does not return on success
    if not have_raw():
        log(red("raw sockets unavailable."))
        log("  Enable them once with:")
        log("      sudo ./scripts/enable_raw_tests.sh")
        log("  after that this runs as your normal user. See docs/TESTING.md.")
        return 2

    if args.list:
        for name, _fn, desc in TESTS:
            log(f"  {name:<18} {desc}")
        return 0

    selected = TESTS
    if args.test:
        known = {name for name, _f, _d in TESTS}
        unknown = [t for t in args.test if t not in known]
        if unknown:
            log(red(f"unknown test(s): {', '.join(unknown)}  (see --list)"))
            return 2
        selected = [t for t in TESTS if t[0] in set(args.test)]

    host = args.host
    log(f"raw-packet suite against {host}")
    if not recovers(host):
        log(red("device unreachable before the suite started - aborting"))
        return 1

    raw = RawSender(host)
    results = []
    try:
        for name, fn, desc in selected:
            log(f"\n--- {name}: {desc}")
            raw.drain_capture()
            raw.refused = 0
            try:
                ok, detail = fn(raw)
            except Exception as e:
                ok, detail = False, f"test raised {type(e).__name__}: {e}"
            detail += refused_note(raw)
            log(f"    {detail}")
            time.sleep(1.0)  # let any reassembly timeout expire
            healthy = recovers(host)
            log(green("    recovered") if healthy else red("    RECOVERY FAILED"))
            results.append((name, ok and healthy, detail))
    finally:
        raw.close()

    log("\n=== SUMMARY")
    # A test that could not RUN is not a test that PASSED.
    #
    # Eleven tests in this file return `True, "skipped: ..."` when AF_PACKET or
    # the device MAC is unavailable, and they were tallied as passes - so on a
    # host without the raw-socket helper roughly half the security suite
    # reported green while injecting nothing. The worst of them is
    # isn-predictability: "could not capture enough ISNs" read as "the ISNs are
    # safe". Skips are now their own state, excluded from the pass tally, and
    # the exit code is non-zero if anything was skipped so a CI or soak run
    # cannot silently lose coverage. INCOMPLETE when only the path is the reason: no helper brings those back.
    failed = 0
    skipped = 0
    path = 0
    for name, ok, detail in results:
        is_skip = ok and detail.lstrip().lower().startswith("skipped")
        if is_skip:
            tag = yellow("[SKIP]")
            skipped += 1
            path += detail.startswith(ON_THE_WAY)
        elif ok:
            tag = green("[PASS]")
        else:
            tag = red("[FAIL]")
            failed += 1
        log(f"  {tag} {name:<16} {detail}")
    passed = len(results) - failed - skipped
    log(f"  --> {passed}/{len(results)} passed"
        + (yellow(f", {skipped} SKIPPED (coverage lost)") if skipped else "")
        + (red(f", {failed} failed") if failed else ""))
    if skipped > path:
        log(yellow("  run scripts/enable_raw_tests.sh once to enable the skipped tests"))
    if failed or skipped > path:
        return 1
    return INCOMPLETE if path else 0


if __name__ == "__main__":
    sys.exit(main())
