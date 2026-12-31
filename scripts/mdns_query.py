#!/usr/bin/env python3
"""Query an mDNS responder and check its answer, both ways it can reply.

Needs no privileges: 5353 is above 1024, and the unicast path does not even
need that.

Importable: `mdns_query.query(name)` returns the parsed answer dict or None.
A bare hostname gets ".local" appended - the responder matches the full
name, and querying without the suffix looks exactly like a dead responder
(cost one debugging session on 2026-08-04).
"""
import contextlib
import socket
import struct
import subprocess
import sys
import threading
import time

GROUP, PORT = "224.0.0.251", 5353


def _default_iface_ip():
    out = subprocess.run(["ip", "-4", "route", "get", GROUP],
                         capture_output=True, text=True).stdout.split()
    for prev, tok in zip(out, out[1:]):
        if prev == "src":
            return tok
    return "192.168.1.110"


def qualify(name):
    return name if name.endswith(".local") or name.endswith(".local.") \
        else name + ".local"


def encode(name):
    out = b""
    for label in name.rstrip(".").split("."):
        out += bytes([len(label)]) + label.encode()
    return out + b"\x00"


def build(name, unicast, txid=0):
    qclass = 1 | (0x8000 if unicast else 0)
    return (struct.pack("!HHHHHH", txid, 0, 1, 0, 0, 0)
            + encode(name) + struct.pack("!HH", 1, qclass))


def parse_a(msg, want, txid=None):
    """The A record in an mDNS response, or None.

    `txid` is what a legacy (RFC 6762 section 6.7) querier expects echoed: a
    query sent from a port other than 5353 is answered unicast with the
    query's ID, a TTL of at most 10 and NO cache-flush bit. A stock resolver
    drops an answer whose ID does not match. This parser used to ignore the
    ID entirely, which is why the device's id-0 answers looked fine from
    here while they were unusable by anything else (audit 2026-08-21, M16).
    Pass None for a multicast query, where the ID is 0 by definition.
    """
    if len(msg) < 12:
        return None
    got_id, flags, qd, an = struct.unpack_from("!HHHH", msg, 0)
    if not (flags & 0x8000) or an < 1:
        return None
    if txid is not None and got_id != txid:
        return None
    i = 12
    for _ in range(qd):
        while i < len(msg) and msg[i]:
            i += 1 + msg[i]
        i += 5
    for _ in range(an):
        if i >= len(msg):
            return None
        if msg[i] & 0xC0 == 0xC0:
            i += 2
        else:
            while i < len(msg) and msg[i]:
                i += 1 + msg[i]
            i += 1
        if i + 10 > len(msg):
            return None
        rtype, rclass, ttl, rdlen = struct.unpack_from("!HHIH", msg, i)
        i += 10
        if rtype == 1 and rdlen == 4:
            return {"addr": ".".join(str(b) for b in msg[i:i+4]),
                    "ttl": ttl, "cache_flush": bool(rclass & 0x8000)}
        i += rdlen
    return None


def answers(name, unicast=True, iface_ip=None, timeout=3):
    """Every answer with an address heard within `timeout`, parsed. A multicast answer is anybody's, to any question."""
    name = qualify(name)
    iface_ip = iface_ip or _default_iface_ip()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                 socket.inet_aton(iface_ip))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
    if not unicast:
        s.bind(("", PORT))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                     socket.inet_aton(GROUP) + socket.inet_aton(iface_ip))
    s.settimeout(timeout)
    # A legacy query (ephemeral source port) carries a real transaction id so
    # that the echo can be checked; a 5353-sourced query uses 0 as the RFC
    # says.
    txid = (int(time.time() * 1000) & 0x7fff) | 1 if unicast else 0
    s.sendto(build(name, unicast, txid), (GROUP, PORT))
    end = time.time() + timeout
    try:
        while time.time() < end:
            data, frm = s.recvfrom(2048)
            r = parse_a(data, name, txid if unicast else None)
            if r:
                r["from"] = frm[0]
                r["legacy_ok"] = (not unicast) or (
                    r["ttl"] <= 10 and not r["cache_flush"])
                yield r
    except socket.timeout:
        pass
    finally:
        s.close()


def query(name, unicast=True, iface_ip=None, timeout=3):
    """The first of `answers`, or None."""
    with contextlib.closing(answers(name, unicast, iface_ip, timeout)) as heard:
        return next(heard, None)


class Responder:
    """Answers one-shot queries for a few names of its own: a stand-in for a host on the link that holds them.

    `names` maps a name ("peer.local") to its address text, IPv4 for an A record, IPv6 for an AAAA one. A query
    from a port other than 5353 - RFC 6762 section 5.1's one-shot querier - is answered as section 6.7 asks of a
    legacy unicast response: to the querier's address and port, the query's ID and question repeated, a TTL of
    at most ten seconds and no cache-flush bit. A query from 5353 (a full mDNS querier, which wants a multicast
    answer) and every name or type it does not hold are left unanswered.

        with Responder({"peer.local": "192.0.2.77"}, iface_ip):
            ...
    """

    TTL = 10

    def __init__(self, names, iface_ip):
        self.names = {qualify(name).rstrip(".").lower(): address
                      for name, address in names.items()}
        self.iface_ip = iface_ip
        self._stop = threading.Event()

    def __enter__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("", PORT))
        self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                             socket.inet_aton(GROUP) + socket.inet_aton(self.iface_ip))
        self.sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=2)
        self.sock.close()
        return False

    def _run(self):
        while not self._stop.is_set():
            try:
                data, source = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return
            answer = self.answer(data, source)
            if answer:
                try:
                    self.sock.sendto(answer, source)
                except OSError:
                    pass

    def answer(self, msg, source):
        """The response to `msg` from `source` (address, port), or None."""
        if len(msg) < 12:
            return None
        txid, flags, qd = struct.unpack_from("!HHH", msg, 0)
        # RFC 1035 section 4.1.1: QR set is a response; one question is all a one-shot query asks.
        if flags & 0x8000 or qd != 1:
            return None
        labels, i = [], 12
        while i < len(msg) and msg[i]:
            if msg[i] & 0xC0:          # a compressed name: no first question has one
                return None
            labels.append(msg[i + 1:i + 1 + msg[i]].decode(errors="replace"))
            i += 1 + msg[i]
        if i + 5 > len(msg):
            return None
        question = msg[12:i + 5]
        qtype, qclass = struct.unpack_from("!HH", msg, i + 1)
        name = ".".join(labels).lower()
        address = self.names.get(name)
        if source[1] == PORT or address is None or (qclass & 0x7FFF) != 1:
            return None
        packed = (socket.inet_pton(socket.AF_INET6, address) if ":" in address
                  else socket.inet_aton(address))
        rtype = 28 if len(packed) == 16 else 1
        if qtype != rtype:
            return None
        # Header: the query's ID, QR and AA (section 18.4), one question, one answer.
        header = struct.pack("!HHHHHH", txid, 0x8400, 1, 1, 0, 0)
        record = struct.pack("!HHHIH", 0xC00C, rtype, 1, self.TTL,
                             len(packed)) + packed
        return header + question + record


def device_status(host, timeout=5.0):
    """What the device says of itself (`status` on the admin port), or None. Asked without the admin token: `status`
    needs none, and find_board.py asks whoever answered."""
    try:
        with socket.create_connection((host, 8083), timeout=timeout) as s:
            s.sendall(b"status\n")
            buf = b""
            while b"end\n" not in buf and len(buf) < 4096:
                chunk = s.recv(512)
                if not chunk:
                    break
                buf += chunk
        return buf.decode(errors="replace")
    except OSError:
        return None


def device_hostname(host, timeout=5.0):
    """The device's own mDNS hostname, from its status.

    It differs per board (rp2350-wiznet vs rp2350-cyw43), and querying the
    wrong name is indistinguishable from a dead responder - which is exactly
    how it was misread once."""
    for line in (device_status(host, timeout) or "").splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0] == "hostname":
            return parts[1].strip()
    return None


def main():
    name = sys.argv[1] if len(sys.argv) > 1 else None
    iface_ip = sys.argv[2] if len(sys.argv) > 2 else None
    if name is None:
        name = (device_hostname(iface_ip)
                if iface_ip else None) or "rp2350-wiznet"
    ok = True
    for mode in ("unicast-requested", "multicast"):
        r = query(name, unicast=(mode == "unicast-requested"),
                  iface_ip=iface_ip)
        ok = ok and r is not None
        print(f"  {mode:<20} {r if r else 'no answer'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
