#!/usr/bin/env python3
"""A minimal PTP (IEEE 1588-2008) master, for testing a slave implementation.

This is NOT a grandmaster you should put on a real network. It has no
best-master-clock algorithm, no hardware timestamping, and it announces itself
with a made-up clock identity. It exists so the device's PTP slave has
something correct to talk to, and so the offset it computes can be checked
against a number we chose on purpose.

    ./scripts/ptp_master.py enp0s31f6
    ./scripts/ptp_master.py enp0s31f6 --offset-ms 250 --seconds 30

`--offset-ms` shifts the master's clock relative to this host's, so the slave
should report an offset of about that value. That is the whole test: we know
the answer in advance.

Two-step mode (the default) sends Sync with a placeholder and the real
timestamp in a following Follow_Up, which is what most real masters do because
it is what hardware timestamping needs.
"""

import argparse
import os
import socket
import struct
import sys
import time

# The PTP ports are privileged, so an ordinary socket cannot bind them. Rather
# than demand sudo for a test tool, borrow the capability helper the raw-packet
# suite already installs: it hands us a raw socket and an AF_PACKET socket, and
# with those we can build the UDP packets ourselves and sniff the replies -
# no privileged bind involved.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import net_rawtest as raw_tools   # noqa: E402

PTP_GROUP = "224.0.1.129"
EVENT_PORT = 319
GENERAL_PORT = 320

MSG_SYNC = 0x0
MSG_DELAY_REQ = 0x1
MSG_FOLLOW_UP = 0x8
MSG_DELAY_RESP = 0x9
MSG_ANNOUNCE = 0xB

HEADER_SIZE = 34
FLAG_TWO_STEP = 0x0200

CLOCK_IDENTITY = bytes([0xAA, 0xBB, 0xCC, 0xFF, 0xFE, 0x11, 0x22, 0x33])


def now_ns(offset_ns):
    """The master's idea of the time: this host's clock plus a chosen offset."""
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC) + offset_ns


def timestamp_bytes(ns):
    seconds, nanos = divmod(ns, 1_000_000_000)
    return seconds.to_bytes(6, "big") + struct.pack("!I", nanos)


# correctionField (IEEE 1588-2008 13.3.2.7): a residence time accumulated by
# transparent clocks on the path, in nanoseconds scaled by 2^16. A slave must
# SUBTRACT it from the timestamp difference. Zero here means "no such clock";
# --correction-ns sets it on Sync/Follow_Up, and the master sends t1 EARLY by
# the same amount, so a slave that applies the field lands on --offset-ms and
# one that ignores it reports an offset displaced by half the correction
# (the Sync leg is long by `corr`, the path delay absorbs half of it).
# Audit 2026-08-21, M17.
CORRECTION_NS = 0
TWO_STEP = True


def header(msg_type, length, sequence, two_step=False, control=0, log_interval=0x7F):
    h = bytearray(HEADER_SIZE)
    h[0] = msg_type            # transportSpecific 0 | messageType
    h[1] = 0x02                # PTP v2
    struct.pack_into("!H", h, 2, length)
    h[4] = 0                   # domainNumber
    struct.pack_into("!H", h, 6, FLAG_TWO_STEP if two_step else 0)
    # IEEE 1588 11.3: the slave SUMS the Sync's and the Follow_Up's
    # correctionField. A two-step transparent clock writes its residence time
    # into the Follow_Up only; a one-step one into the Sync. Writing it into
    # both (as the first version of this did) doubled it, and the device then
    # computed a negative path delay and - correctly - refused the sample.
    if CORRECTION_NS and ((msg_type == MSG_FOLLOW_UP) or (msg_type == MSG_SYNC and not TWO_STEP)):
        struct.pack_into("!q", h, 8, CORRECTION_NS << 16)
    h[20:28] = CLOCK_IDENTITY  # sourcePortIdentity: clockIdentity
    struct.pack_into("!H", h, 28, 1)          # ... portNumber
    struct.pack_into("!H", h, 30, sequence)
    h[32] = control
    h[33] = log_interval & 0xFF
    return h


def make_sync(sequence, ts_ns, two_step):
    body = timestamp_bytes(0 if two_step else ts_ns)
    return bytes(header(MSG_SYNC, HEADER_SIZE + 10, sequence, two_step, control=0)) + body


def make_follow_up(sequence, ts_ns):
    body = timestamp_bytes(ts_ns)
    return bytes(header(MSG_FOLLOW_UP, HEADER_SIZE + 10, sequence, control=2)) + body


def make_announce(sequence):
    # originTimestamp + currentUtcOffset .. grandmasterIdentity .. stepsRemoved,
    # timeSource. The slave here only reads the header, but a real one would
    # run the best-master algorithm over these fields.
    body = timestamp_bytes(0)
    # utcOffset, reserved, priority1
    body += struct.pack("!hBB", 37, 0, 0)
    body += bytes([0x80])                        # grandmasterClockClass
    body += bytes([0xFE])                        # accuracy: unknown
    body += struct.pack("!H", 0xFFFF)            # offsetScaledLogVariance
    body += bytes([128])                         # priority2
    body += CLOCK_IDENTITY                       # grandmasterIdentity
    body += struct.pack("!H", 0)                 # stepsRemoved
    # timeSource: internal oscillator
    body += bytes([0xA0])
    return bytes(header(MSG_ANNOUNCE, HEADER_SIZE + len(body), sequence, control=5)) + body


def make_delay_resp(sequence, rx_ns, requesting_identity, requesting_port):
    body = timestamp_bytes(rx_ns)
    body += requesting_identity + struct.pack("!H", requesting_port)
    return bytes(header(MSG_DELAY_RESP, HEADER_SIZE + len(body), sequence, control=3)) + body


class RawTransport:
    """Send with ordinary sockets, receive by sniffing.

    Only *binding* a port below 1024 is privileged - sending to one is not. So
    the Sync/Announce/Follow_Up path uses an ordinary UDP socket, which leaves
    multicast routing, the TTL and the checksum to the kernel instead of to
    hand-built headers.

    Receiving the device's Delay_Req is the part that would need port 319, and
    that is done with AF_PACKET from the capability helper instead.
    """

    def __init__(self, interface, group):
        self.group = group
        self.packet_sock = raw_tools.open_packet(interface)
        if self.packet_sock is None:
            raise PermissionError(
                "no AF_PACKET socket; run scripts/enable_raw_tests.sh once")
        self.packet_sock.settimeout(0.05)

        ifaddr = socket.inet_aton(_addr_of(interface))
        self.tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, ifaddr)
        self.tx.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)

        # Join the group, on an unprivileged port. Nothing is read from this
        # socket - the membership exists so that IGMP snooping forwards the
        # group to this port at all. Without it the device's Delay_Req is
        # dropped by the switch before AF_PACKET can see it, and the master
        # sits there apparently ignored.
        self.member = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.member.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.member.bind(("", 0))
        self.member.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                               socket.inet_aton(group) + ifaddr)

    def send(self, payload, sport, dport):
        del sport   # the source port is ours to choose; nothing reads it
        self.tx.sendto(payload, (self.group, dport))

    def recv_event(self):
        """One UDP datagram addressed to the PTP event port, or None."""
        try:
            frame = self.packet_sock.recv(2048)
        except (socket.timeout, OSError):
            return None, None
        if len(frame) < 42 or frame[12:14] != b"\x08\x00":
            return None, None
        ihl = (frame[14] & 0x0F) * 4
        ip = frame[14:14 + ihl]
        if len(ip) < 20 or ip[9] != 17:
            return None, None
        udp = frame[14 + ihl:]
        if len(udp) < 8:
            return None, None
        dport = struct.unpack_from("!H", udp, 2)[0]
        if dport != EVENT_PORT:
            return None, None
        src = ".".join(str(b) for b in ip[12:16])
        return udp[8:], src


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("interface", help="interface to send the multicast on")
    ap.add_argument("--offset-ms", type=float, default=0.0,
                    help="shift the master clock by this much (the slave should report it)")
    ap.add_argument("--interval", type=float, default=1.0,
                    help="seconds between Sync messages")
    ap.add_argument("--seconds", type=float,
                    default=60.0, help="how long to run")
    ap.add_argument("--one-step", action="store_true",
                    help="put the timestamp in Sync instead of a Follow_Up")
    ap.add_argument("--correction-ns", type=int, default=0,
                    help="residence time to carry in correctionField; the "
                         "timestamps are shifted by the same amount, so a slave "
                         "that honours the field still measures --offset-ms")
    args = ap.parse_args()

    global CORRECTION_NS, TWO_STEP
    CORRECTION_NS = args.correction_ns
    TWO_STEP = not args.one_step
    offset_ns = int(args.offset_ms * 1_000_000)

    if raw_tools.open_raw() is None and os.access(raw_tools.HELPER, os.X_OK):
        raw_tools.relaunch_via_helper(__file__)   # does not return on success

    try:
        transport = RawTransport(args.interface, PTP_GROUP)
    except PermissionError as e:
        print(f"{e}", file=sys.stderr)
        return 2

    two_step = not args.one_step
    print(f"PTP master on {args.interface}, offset {args.offset_ms} ms, "
          f"{'two-step' if two_step else 'one-step'}, group {PTP_GROUP}")

    sequence = 0
    delay_reqs = 0
    deadline = time.monotonic() + args.seconds
    next_sync = 0.0

    while time.monotonic() < deadline:
        if time.monotonic() >= next_sync:
            next_sync = time.monotonic() + args.interval
            sequence = (sequence + 1) & 0xFFFF

            transport.send(make_announce(sequence), GENERAL_PORT, GENERAL_PORT)

            # t1 goes out early by the correction: a transparent clock's
            # residence time is exactly "the timestamp was taken earlier than
            # the frame arrived", and the field is how the slave learns it.
            t1 = now_ns(offset_ns) - CORRECTION_NS
            transport.send(make_sync(sequence, t1, two_step),
                           EVENT_PORT, EVENT_PORT)
            if two_step:
                # The real transmit time, as hardware would have captured it.
                transport.send(make_follow_up(sequence, t1),
                               GENERAL_PORT, GENERAL_PORT)

        # Answer any Delay_Req with the time it reached us.
        data, src = transport.recv_event()
        if data is None or len(data) < HEADER_SIZE:
            continue
        if (data[0] & 0x0F) != MSG_DELAY_REQ:
            continue
        t4 = now_ns(offset_ns)
        req_seq = struct.unpack_from("!H", data, 30)[0]
        req_identity = data[20:28]
        req_port = struct.unpack_from("!H", data, 28)[0]
        transport.send(make_delay_resp(req_seq, t4, req_identity, req_port),
                       GENERAL_PORT, GENERAL_PORT)
        delay_reqs += 1
        print(f"  Delay_Req seq {req_seq} from {src} -> Delay_Resp")

    print(
        f"done: {sequence} sync messages, {delay_reqs} delay requests answered")
    return 0


def _addr_of(interface):
    """The interface's first IPv4 address, without pulling in netifaces."""
    import fcntl
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = fcntl.ioctl(s.fileno(), 0x8915,  # SIOCGIFADDR
                             struct.pack("256s", interface.encode()[:15]))
        return socket.inet_ntoa(packed[20:24])
    finally:
        s.close()


if __name__ == "__main__":
    sys.exit(main())
