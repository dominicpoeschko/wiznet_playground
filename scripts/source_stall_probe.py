#!/usr/bin/env python3
"""Hammer the device's TCP source port and count connections that source nothing.

Written 2026-08-18 for docs/TODO.md entry 00000a: twice in ~30 download runs the
device accepted a connection on the source port, held it open, answered pings
and sent not one byte. `net_test.py -m download` reports that as a failure, but
it runs one connection at a time, so it is a poor tool for putting a rate on a
rare event.

This opens the port many times in a row and prints one line per attempt, so the
failure gets a frequency and a pattern instead of an anecdote. It reports the
time to FIRST byte as well as the total, because a stall and a slow start look
the same in an aggregate throughput number and are not the same bug.

    ./scripts/source_stall_probe.py 10.42.0.65 8082 40 2.0

Exit status is 0 only if every attempt received data.
"""
import socket
import sys
import time


def main() -> int:
    host = sys.argv[1] if len(sys.argv) > 1 else "10.42.0.65"
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 8082
    attempts = int(sys.argv[3]) if len(sys.argv) > 3 else 40
    read_seconds = float(sys.argv[4]) if len(sys.argv) > 4 else 2.0

    stalls = []
    for attempt in range(1, attempts + 1):
        received = 0
        first_byte_after = None
        try:
            sock = socket.create_connection((host, port), timeout=5.0)
            sock.settimeout(read_seconds)
            connected_at = time.monotonic()
            while time.monotonic() - connected_at < read_seconds:
                try:
                    chunk = sock.recv(65536)
                except TimeoutError:
                    break
                if not chunk:
                    break
                if first_byte_after is None:
                    first_byte_after = time.monotonic() - connected_at
                received += len(chunk)
            sock.close()
        except OSError as e:
            print(f"attempt {attempt:3d}: connect/read error {e}", flush=True)
            stalls.append(attempt)
            continue

        if received == 0 or first_byte_after is None:
            stalls.append(attempt)
            print(
                f"attempt {attempt:3d}: STALLED - 0 bytes in {read_seconds}s", flush=True)
        else:
            print(f"attempt {attempt:3d}: {received / 1024:8.1f} KiB, "
                  f"first byte after {first_byte_after * 1000:.1f} ms", flush=True)

    print(f"\n{len(stalls)}/{attempts} stalled"
          + (f": attempts {stalls}" if stalls else ""))
    return 1 if stalls else 0


if __name__ == "__main__":
    sys.exit(main())
