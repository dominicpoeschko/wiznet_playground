#!/usr/bin/env python3
"""Exercise the usb_tty image (src/usb_tty_main.cpp) over its CDC-ACM port.

    ./scripts/usb_tty_test.py                       # find the port by VID:PID, run everything
    ./scripts/usb_tty_test.py --expect GCC-16       # and require that string in the build identity
    ./scripts/usb_tty_test.py --port /dev/ttyACM0 --quick

Why this exists: the network suites never touch the USB device stack, and the
one other firmware that uses it lives in another repo with its own host tool.
This is the smallest host-side speaker that can say, per property, whether
the stack works - and, through `id`, WHICH build is saying so. The identity
check is the same idea as devcheck.sh's step 6: a green run against the wrong
image is worth nothing, so the build identity is read off the wire and
compared, never assumed from the flash step.

Every check is a real bulk transfer or a framing edge:

    identity      `id` answers with the build string (and --expect is in it)
    ping          the smallest round trip
    echo          a 200-byte line comes back verbatim
    echo-burst    eight lines written back-to-back come back in order - the
                  device's line assembly across packet boundaries
    blast-<n>     n bytes device->host are the checked stream (checked_stream.py)
                  and end with "done"; n sits on the 64-byte packet and 4 KiB
                  send-buffer edges, so the zero-length-packet rule is hit
    sink-<n>      n bytes host->device, device answers the Adler-32 we computed;
                  the bytes are the checked stream (checked_stream.py), so that
                  packets lost and others sent twice change the sum
    throughput    1 MiB each way, reported, floor-checked loosely (full-speed
                  USB tops out around 1 MB/s; anything under 100 KB/s means a
                  stall, not a slow bus)
    reopen        close and reopen the port; the device must notice the DTR
                  drop and still answer - the connected/not-connected edge

Exit status 0 only if every check passed.

    ./scripts/usb_tty_test.py --self-test       # no device: the sink payloads and the blast check against
                                                # packets lost, doubled and exchanged
"""

from __future__ import annotations

import argparse
import sys
import time
import types
import zlib

import checked_stream

try:
    import serial
    import serial.tools.list_ports
except ImportError:     # the self-test needs no port
    serial = None

VID = 0x2E8A
PID = 0x000A


def find_port(timeout_s: float) -> str | None:
    deadline = time.monotonic() + timeout_s
    while True:
        for p in serial.tools.list_ports.comports():
            if p.vid == VID and p.pid == PID:
                return p.device
        if time.monotonic() > deadline:
            return None
        time.sleep(0.5)


class Tty:
    def __init__(self, port: str):
        self.port = port
        self.ser = serial.Serial(port, 115200, timeout=3)
        # Whatever the device queued before we opened - a previous run's tail,
        # a boot banner - is not an answer to anything we asked.
        time.sleep(0.2)
        self.ser.reset_input_buffer()

    def close(self):
        self.ser.close()

    def cmd(self, line: str) -> str:
        self.ser.write((line + "\n").encode())
        self.ser.flush()
        reply = self.ser.readline()
        return reply.decode(errors="replace").rstrip("\r\n")

    def read_exact(self, n: int, timeout_s: float) -> bytes:
        deadline = time.monotonic() + timeout_s
        out = bytearray()
        while len(out) < n and time.monotonic() < deadline:
            chunk = self.ser.read(min(65536, n - len(out)))
            if chunk:
                out += chunk
        return bytes(out)


def sink_payload(n: int) -> bytes:
    """`n` bytes for `sink`: the first `n` of the checked stream. The device sums what arrives, and a payload that repeats
    every 256 bytes - `(i * 7 + 3) & 0xFF` and `(i * 13 + 1) & 0xFF`, what these were - is the same bytes after
    four packets went missing and four others came twice, and so is its sum."""
    return checked_stream.cut(checked_stream.slab(n), 0, n)


def blast_verdict(data: bytes, tail: str, n: int) -> tuple[bool, str]:
    """`blast n`'s answer: n bytes of the checked stream from its first byte, then "done"."""
    wrong = checked_stream.first_wrong(data, 0)
    if len(data) != n:
        return False, f"got {len(data)} of {n} bytes, tail={tail!r}"
    if wrong >= 0:
        want = checked_stream.cut(checked_stream.slab(n), 0, n)[wrong]
        return False, f"first bad byte at {wrong}: {data[wrong]:#04x} != {want:#04x}, tail={tail!r}"
    if tail != "done":
        return False, f"{n} bytes intact, but the tail is {tail!r}"
    return True, f"{n} bytes, stream intact, done"


def sink(tty, n: int, clock=time.monotonic) -> tuple[bool, str, str, float]:
    """`sink n` with sink_payload(n): (the device's sum is ours, its reply, ours, the seconds from the command to
    the reply by `clock`)."""
    payload = sink_payload(n)
    t0 = clock()
    tty.ser.write(f"sink {n}\n".encode())
    tty.ser.write(payload)
    tty.ser.flush()
    reply = tty.ser.readline().decode(errors="replace").rstrip("\r\n")
    seconds = clock() - t0
    want = f"sum {zlib.adler32(payload)}"
    return reply == want, reply, want, seconds


def moved(data: bytes, lost: int, doubled: int, run: int) -> bytes:
    """`data` as a link that lost the `run` bytes at `lost` and sent the `run` at `doubled` (a later offset) twice
    delivers it: the length is right."""
    return data[:lost] + data[lost + run:doubled + run] + data[doubled:doubled + run] + data[doubled + run:]


class FakeSink:
    """The device's `sink` behind a port that is not there: the Adler-32 of what arrives - with `run` bytes lost
    after the first packet and the last `run` sent twice, where the transfer is long enough for both."""

    def __init__(self, run=0):
        self.run = run
        self.sent = bytearray()

    def write(self, data):
        self.sent += data

    def flush(self):
        pass

    def readline(self):
        command, _, rest = bytes(self.sent).partition(b"\n")
        n = int(command.split()[1])
        got, self.sent = rest[:n], bytearray(rest[n:])
        if self.run and 2 * self.run + 64 <= n:
            got = moved(got, 64, n - self.run, self.run)
        return f"sum {zlib.adler32(got)}\r\n".encode()


def self_test() -> int:
    """Every sink transfer against FakeSink: a right one passes, and one that lost a block of packets and sent
    another twice - one packet, four (the period the old payloads had), sixteen, a 4 KiB buffer's worth - fails.
    Exit status 0, or 1 with a line a failure."""
    failures = []
    for n in SINK_SIZES + [THROUGHPUT_SIZE]:
        for run in (0, 64, 256, 1024, 4096):
            if run and 2 * run + 64 > n:
                continue
            matched, reply, want, _ = sink(
                types.SimpleNamespace(ser=FakeSink(run)), n, clock=lambda: 0.0)
            if matched != (run == 0):
                failures.append(f"sink-{n}, {run} bytes lost and {run} others twice: the sums "
                                f"{'agree' if matched else 'differ'} ({reply} against {want})")
    # blast: the stream as sent passes; what the old offset-mod-251 pattern could not see - two runs of 251 bytes
    # exchanged - and a packet lost with another sent twice (the length unchanged) fail.
    n = 65536
    stream = checked_stream.cut(checked_stream.slab(n), 0, n)
    exchanged = stream[:1004] + stream[1255:1506] + \
        stream[1004:1255] + stream[1506:]
    slipped = stream[:4096] + stream[4160:8192] + \
        stream[8128:8192] + stream[8192:]
    for what, data, tail, wanted in (("as sent", stream, "done", True),
                                     ("two 251-byte runs exchanged",
                                      exchanged, "done", False),
                                     ("a packet lost, another twice",
                                      slipped, "done", False),
                                     ("no done", stream, "", False)):
        good, detail = blast_verdict(data, tail, n)
        if good != wanted:
            failures.append(
                f"blast-{n}, {what}: {'passes' if good else 'fails'} ({detail})")
    for line in failures:
        print(f"usb_tty_test: {line}")
    print(f"usb_tty_test: {'FAILED' if failures else 'ok'} (the sink payloads against packets lost and doubled, the "
          "blast stream against runs exchanged and slipped)")
    return 1 if failures else 0


# The sink transfers (the last only without --quick), and the throughput one.
SINK_SIZES = [1, 64, 4096, 4097, 8192, 65536]
THROUGHPUT_SIZE = 1 << 20


class Report:
    def __init__(self):
        self.rows: list[tuple[str, bool, str]] = []

    def record(self, name: str, ok: bool, detail: str):
        self.rows.append((name, ok, detail))
        tag = "\033[32mPASS\033[0m" if ok else "\033[31mFAIL\033[0m"
        print(f"  [{tag}] {name:<16} {detail}", flush=True)

    @property
    def failed(self) -> int:
        return sum(1 for _, ok, _ in self.rows if not ok)


def run(tty: Tty, rep: Report, expect: str | None, quick: bool):
    ident = tty.cmd("id")
    ok = ident.startswith("id ") and "+" in ident
    if ok and expect:
        ok = expect in ident
    rep.record("identity", ok, ident if ident else "no answer" +
               (f" (expected {expect!r})" if expect and not ok else ""))
    if not ok:
        return  # everything below would be describing the wrong image

    rep.record("ping", tty.cmd("ping") == "pong", "pong")

    text = "".join(chr(ord("a") + (i % 26)) for i in range(200))
    got = tty.cmd("echo " + text)
    rep.record("echo", got == text, f"{len(text)} bytes back verbatim" if got ==
               text else f"got {len(got)} bytes: {got[:40]!r}")

    lines = [f"echo line-{i:02d}-{'x' * (i * 7)}" for i in range(8)]
    tty.ser.write(("\n".join(lines) + "\n").encode())
    tty.ser.flush()
    back = [tty.ser.readline().decode(errors="replace").rstrip("\r\n")
            for _ in lines]
    want = [l[len("echo "):] for l in lines]
    rep.record("echo-burst", back == want, "8 lines back-to-back, in order" if back ==
               want else f"mismatch at {next((i for i, (a, b) in enumerate(zip(back, want)) if a != b), '?')}")

    sizes = [1, 63, 64, 65, 127, 128, 4095, 4096, 4097, 8192]
    if not quick:
        sizes += [65536]
    for n in sizes:
        tty.ser.write(f"blast {n}\n".encode())
        tty.ser.flush()
        data = tty.read_exact(n, 10)
        tail = tty.ser.readline().decode(errors="replace").rstrip("\r\n")
        good, detail = blast_verdict(data, tail, n)
        rep.record(f"blast-{n}", good, detail)

    for n in SINK_SIZES:
        if quick and n > 8192:
            continue
        matched, reply, want, _ = sink(tty, n)
        rep.record(f"sink-{n}", matched, f"{n} bytes, adler32 matches" if matched
                   else f"got {reply!r}, wanted {want!r}")

    if not quick:
        n = THROUGHPUT_SIZE
        t0 = time.monotonic()
        tty.ser.write(f"blast {n}\n".encode())
        tty.ser.flush()
        data = tty.read_exact(n, 30)
        tail = tty.ser.readline().decode(errors="replace").rstrip("\r\n")
        dt = time.monotonic() - t0
        rate = len(data) / dt / 1024
        good = (len(data) == n and checked_stream.first_wrong(data, 0) < 0 and tail == "done"
                and rate > 100)
        rep.record("throughput-d2h", good,
                   f"{len(data)} bytes in {dt:.2f}s = {rate:.0f} KiB/s")

        matched, reply, _, dt = sink(tty, n)
        rate = n / dt / 1024
        good = matched and rate > 100
        rep.record("throughput-h2d", good, f"{n} bytes in {dt:.2f}s = {rate:.0f} KiB/s" + (
            "" if matched else f", got {reply!r}"))

    stats = tty.cmd("stats")
    rep.record("stats", stats.startswith("rx ") and " tx " in stats, stats)

    # The connected/not-connected edge: DTR drops on close, the device must
    # see it, and the next open must work without a reset.
    port = tty.port
    tty.close()
    time.sleep(0.5)
    try:
        again = Tty(port)
        pong = again.cmd("ping") == "pong"
        ident2 = again.cmd("id")
        again.close()
        rep.record("reopen", pong and ident2 == ident,
                   "closed, reopened, same image answers" if pong and ident2 == ident else f"pong={pong} id={ident2!r}")
    except serial.SerialException as e:
        rep.record("reopen", False, str(e))


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument(
        "--port", help="serial device; default: first %04x:%04x" % (VID, PID))
    ap.add_argument(
        "--expect", help="substring the build identity must contain (e.g. GCC-16 or Clang-22)")
    ap.add_argument("--quick", action="store_true",
                    help="skip the 64 KiB and 1 MiB transfers")
    ap.add_argument("--wait", type=float, default=30,
                    help="seconds to wait for the port to enumerate")
    ap.add_argument("--self-test", action="store_true",
                    help="no device: the sink payloads against packets lost and doubled")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    if serial is None:
        print("usb_tty_test: pyserial is not installed (python-pyserial)",
              file=sys.stderr)
        return 2

    port = args.port or find_port(args.wait)
    if not port:
        print(
            f"no CDC-ACM device {VID:04x}:{PID:04x} appeared within {args.wait}s", file=sys.stderr)
        return 2
    print(f"usb tty test @ {port}")
    rep = Report()
    try:
        tty = Tty(port)
    except serial.SerialException as e:
        print(f"cannot open {port}: {e}", file=sys.stderr)
        return 2
    run(tty, rep, args.expect, args.quick)
    total = len(rep.rows)
    print(f"  --> {total - rep.failed}/{total} passed")
    return 1 if rep.failed else 0


if __name__ == "__main__":
    sys.exit(main())
