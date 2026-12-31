#!/usr/bin/env python3
"""Resource high-water marks, against ceilings.

    ./scripts/net_limits.py 192.168.1.186
    ./scripts/net_limits.py 192.168.1.186 --stack-ceiling 40000
    ./scripts/net_limits.py 192.168.1.186 --show          # just print, judge nothing
    ./scripts/net_limits.py 192.168.1.186 --stack-only    # after suites that use the pools up on purpose

Everything here was already reported and nothing asserted on any of it. Stack
usage in particular: the device has printed `stack: N of M bytes ever used` at
every boot since it was written, and on 2026-08-20 that number went from 16,824
to 27,232 - a 62 % jump, because the provisioning portal's request and response
buffers are locals in main() and every service in this application is - and no
test said a word. A ceiling is the difference between "we would have noticed"
and "we did not".

RUN IT LAST. A peak measured on an idle device measures nothing; these numbers
only mean something after the suites that actually load the thing. run_all.sh
places it accordingly.

The ceilings are deliberately generous - this is a tripwire for a step change,
not a budget. When one trips, the question is "what did we just add, and did we
mean to", and the answer might well be to raise it. Raise it in the same commit
as the growth, never on its own.
"""

from devlib import ADMIN_PORT, admin
import argparse
import os
import socket
import sys

import weather

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

GREEN, RED, YELLOW, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[0m"
# The admin port lives in devlib: this file used to carry its own copy of
# `admin()`, and the eight copies had drifted apart in ways that mattered.
# See devlib.py.

results = []

# What the packet pool may have refused since the boot. The radio's has two large packets, and once in a thousand pings
# of 2000 octets neither is free for the reply: as known/weather.txt has it for `wifi test`, which runs before this.
REFUSALS_ALLOWED = {"wifi": 2}


def refusals_allowed(status_text):
    return REFUSALS_ALLOWED.get(weather.backend_of(status_text), 0)


# Bytes of stack ever used on a sanitize image after a whole battery, plus a tenth: 43760 on the radio, 33096 on the
# wired boards (W5500, dual core, CH390, T1S). One ceiling for all is either red by chance on the radio or blind on the
# others. A release image stays far below; raise a value only with the change that needs it named here.
STACK_CEILINGS = {"wifi": 48000}
WIRED_STACK_CEILING = 36000


def stack_ceiling(status_text):
    """The image's ceiling; None for what is no image: the application as a Linux process, on a thread's stack."""
    backend = weather.backend_of(status_text)
    return None if backend is None else STACK_CEILINGS.get(backend, WIRED_STACK_CEILING)


def record(name, ok, detail=""):
    results.append((name, ok, detail))
    tag = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
    print(f"    [{tag}] {name:<22} {detail}")
    return ok


def parse_kv(text):
    out = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line == "end":
            continue
        parts = line.split(None, 1)
        out[parts[0]] = parts[1] if len(parts) > 1 else ""
    return out


def number(mapping, key):
    try:
        return int(mapping.get(key, ""))
    except ValueError:
        return None


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host")
    ap.add_argument("--stack-ceiling", type=int,
                    help=f"bytes of stack ever used (default {STACK_CEILINGS['wifi']} on the radio, else "
                    f"{WIRED_STACK_CEILING})")
    ap.add_argument("--stack-headroom", type=float, default=0.25,
                    help="fraction of the stack region that must remain unused "
                         "(default 0.25)")
    ap.add_argument("--allow-exhausted", type=int,
                    help="how many packet-pool refusals to tolerate; the faults "
                         "suite drives these deliberately (default 2 on the radio, else 0)")
    ap.add_argument("--stack-only", action="store_true",
                    help="the stack's two checks alone: the peaks are since the boot, and robustness, faults and raw "
                         "drain the pool and the arena because that is what they test")
    ap.add_argument("--show", action="store_true",
                    help="print, assert nothing")
    args = ap.parse_args()

    print(f"\n  resource limits on {args.host}")

    said = admin(args.host, "status")
    status = parse_kv(said)
    allowed = refusals_allowed(
        said) if args.allow_exhausted is None else args.allow_exhausted
    ceiling = stack_ceiling(
        said) if args.stack_ceiling is None else args.stack_ceiling
    metrics = parse_kv(admin(args.host, "metrics"))
    if not status:
        print(f"    [{RED}FAIL{RESET}] the admin port did not answer")
        return 1

    used = number(status, "stack_used")
    capacity = number(status, "stack_capacity")
    if used is None or capacity is None or capacity == 0:
        print(f"    [{YELLOW}SKIP{RESET}] this build does not report stack usage "
              f"on the admin port")
        if args.stack_only:
            return 3   # nothing was judged: a skip, not a pass
    else:
        percent = 100.0 * used / capacity
        detail = f"{used} of {capacity} bytes ({percent:.1f}%)"
        if args.show:
            print(f"    stack {detail}")
        else:
            if ceiling is None:
                print(
                    f"    [NOTE] stack {detail}, no board's image: no ceiling")
            else:
                record("stack-under-ceiling", used <= ceiling,
                       f"{detail}, ceiling {ceiling}")
            # Separately from the absolute ceiling: whatever the region is
            # sized at, a slice of it has to stay unused. The two catch
            # different things - the ceiling catches growth, this catches a
            # region that was shrunk out from under the growth.
            record("stack-headroom", used <= capacity * (1.0 - args.stack_headroom),
                   f"{100.0 - percent:.1f}% free, need {args.stack_headroom * 100:.0f}%")

    if args.stack_only:
        metrics = {}

    # The pool and arena peaks. These are the numbers the sizing comments in
    # ApplicationConfig.hpp were argued from, so a peak that reaches its
    # configured size means those arguments no longer hold.
    # Headroom is only a meaningful assertion where there is room for headroom
    # to exist. `large_slots` is TWO, deliberately - only they are sized for a
    # reassembled datagram, and sizing every slot for that case cost 32 KiB - so
    # a peak of 2 of 2 is the class doing its job during the IPv6 fragment
    # tests, not a device running out. Asserting `peak < size` on it just fails
    # every run and teaches everyone to ignore this suite.
    #
    # So: classes big enough for the question assert headroom; small ones are
    # reported. The actual failure - an allocation that was refused - is
    # `packet_pool_exhausted`, and that IS asserted.
    HeadroomNeedsAtLeast = 8
    for peak_key, size_key, name in (("pool.small_peak", "pool.small_slots", "pool-small"),
                                     ("pool.large_peak",
                                      "pool.large_slots", "pool-large"),
                                     ("arena.peak", "arena.blocks", "arena")):
        peak = number(metrics, peak_key)
        size = number(metrics, size_key)
        if peak is None or size is None or size == 0:
            continue
        if args.show:
            print(f"    {name} {peak}/{size}")
            continue
        # What a socket holds unread and the answers staged to be sent (txStagingFrames) may together be more than the
        # pool. A board sends as fast as they come; a program that a busy PC gives no time to does not, and fills it.
        if name == "pool-small" and peak == size and stack_ceiling(said) is None:
            print(
                f"    [NOTE] {name} peak {peak} of {size}, no board's image: only a refusal counts")
        elif size >= HeadroomNeedsAtLeast:
            record(f"{name}-has-headroom", peak <
                   size, f"peak {peak} of {size}")
        else:
            print(f"    [{YELLOW}NOTE{RESET}] {name} peak {peak} of {size} "
                  f"(too small a class to assert headroom on)")

    exhausted = number(metrics, "net.packet_pool_exhausted")
    if exhausted is not None and not args.show:
        # THE assertion this file is really making about the pool: not "was it
        # nearly full" but "did anything ever fail to get a buffer". The faults
        # suite drives this deliberately, so --allow-exhausted exists for a run
        # ordered after it.
        record("no-allocation-refused", exhausted <= allowed,
               f"net.packet_pool_exhausted = {exhausted}" + (f", allowing {allowed}" if allowed else ""))

    if args.show:
        return 0
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n  --> {passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
