#!/usr/bin/env python3
"""Tiny DNS and SNTP servers, so a test can serve an answer it CHOSE.

Watching the device query a public resolver proves nothing that a stopped clock
could not fake: the answer comes from somewhere we do not control, and on a
switched LAN the host cannot even see the exchange. These serve the device
directly, with values picked by the test, so the check becomes "did the device
report exactly what we served?" - the same shape as ptp_master.py, which is why
the PTP test is the strongest one in the suite.

Neither binds a privileged port. The device is pointed at them over the admin
port (`services dns <ip> <port>`, `services sntp <ip> <port>`), which exists for
exactly this reason.

Importable:

    with DnsServer(("0.0.0.0", 0), answer="10.11.12.13") as dns:
        ...                          # dns.port, dns.queries

    with SntpServer(("0.0.0.0", 0), offset_s=1234) as ntp:
        ...                          # ntp.port, ntp.requests
"""

import socket
import struct
import threading
import time

# 1900-01-01 to 1970-01-01, the NTP epoch offset.
NTP_EPOCH = 2208988800


class _Server(threading.Thread):
    def __init__(self, bind):
        super().__init__(daemon=True)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(bind)
        self.sock.settimeout(0.5)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self.requests = 0

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self.join(timeout=3)
        self.sock.close()
        return False

    def run(self):
        while not self._stop.is_set():
            try:
                data, peer = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return
            reply = self.handle(data, peer)
            if reply:
                self.requests += 1
                try:
                    self.sock.sendto(reply, peer)
                except OSError:
                    pass


class DnsServer(_Server):
    """Answers every A question with one address, and records what was asked."""

    def __init__(self, bind=("0.0.0.0", 0), answer="10.11.12.13", ttl=30):
        super().__init__(bind)
        self.answer = answer
        self.ttl = ttl
        self.queries = []

    def handle(self, data, peer):
        if len(data) < 12:
            return None
        ident, flags, qdcount = struct.unpack_from("!HHH", data, 0)
        if qdcount != 1 or (flags & 0x8000):
            return None

        # Walk the question's labels; no compression pointer is legal here.
        i, labels = 12, []
        while i < len(data) and data[i] != 0:
            length = data[i]
            if length & 0xC0:
                return None
            labels.append(data[i + 1:i + 1 + length].decode(errors="replace"))
            i += 1 + length
        i += 1
        if i + 4 > len(data):
            return None
        qtype, qclass = struct.unpack_from("!HH", data, i)
        i += 4
        name = ".".join(labels)
        self.queries.append((name, qtype))
        if qtype != 1 or qclass != 1:          # A / IN only
            return None

        question = data[12:i]
        header = struct.pack("!HHHHHH", ident, 0x8180, 1, 1, 0, 0)
        rdata = socket.inet_aton(self.answer)
        # 0xC00C: the answer's name is a pointer back to the question's.
        record = struct.pack("!HHHIH", 0xC00C, 1, 1,
                             self.ttl, len(rdata)) + rdata
        return header + question + record


class SntpServer(_Server):
    """Answers with this host's clock plus a deliberate offset.

    `offset_s` is the whole point: the device must report the time we served,
    not the time that happens to be correct, so a client that ignores the reply
    and reports its own clock fails.
    """

    def __init__(self, bind=("0.0.0.0", 0), offset_s=0, stratum=1):
        super().__init__(bind)
        self.offset_s = offset_s
        self.stratum = stratum
        self.served_unix = None

    def handle(self, data, peer):
        if len(data) < 48:
            return None

        def stamp(unix):
            seconds = int(unix) + NTP_EPOCH
            fraction = int((unix - int(unix)) * (1 << 32))
            return struct.pack("!II", seconds & 0xFFFFFFFF, fraction & 0xFFFFFFFF)

        now = time.time() + self.offset_s
        self.served_unix = now

        reply = bytearray(48)
        # LI 0, version 4, mode 4 (server)
        reply[0] = (0 << 6) | (4 << 3) | 4
        reply[1] = self.stratum
        reply[2] = data[2] or 4                 # echo the poll interval
        reply[3] = 0xEC                         # precision ~ 2^-20 s
        reply[12:16] = b"TEST"                  # reference identifier
        reply[16:24] = stamp(now - 1)           # reference timestamp
        # The client matches the reply by its own transmit timestamp coming back
        # in Originate - copy it verbatim or the device correctly ignores us.
        reply[24:32] = data[40:48]
        reply[32:40] = stamp(now)               # receive
        reply[40:48] = stamp(now)               # transmit
        return bytes(reply)


if __name__ == "__main__":
    import sys
    which = sys.argv[1] if len(sys.argv) > 1 else "dns"
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    server = DnsServer(("0.0.0.0", port)) if which == "dns" else SntpServer(
        ("0.0.0.0", port))
    with server:
        print(f"{which} server on port {server.port}; ctrl-c to stop")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
