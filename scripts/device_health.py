#!/usr/bin/env python3
"""Is the device healthy, and if not, which way is it broken?

    ./scripts/device_health.py                 # the newest log, whole file
    ./scripts/device_health.py --since 30m     # only the last half hour
    ./scripts/device_health.py --boot          # only the current boot
    ./scripts/device_health.py --watch         # keep answering, every 30s
    ./scripts/device_health.py --host 10.43.0.67   # also probe the network side

WHY THIS EXISTS

On 2026-08-27 a T1S board failed three different ways in one morning, and each
one was diagnosed by hand with a fresh pile of `grep | awk | sort` that was
thrown away afterwards. The three look identical from the network - the device
stops answering - and they need completely different responses:

  * REBOOT. `Reset cause: por` eleven times, none while idle and one every
    seven to nine minutes under load. That is a power fault, not firmware, and
    no amount of reading the stack would have found it. The tell is a counter
    going DOWN (`drv.stage_drops` 37401 -> 1984) or `uc_time` going backwards.

  * WEDGE. Alive, logging, `uc_time` monotonic, `frames_received` still
    climbing - and nothing transmitted for twenty-six minutes. The tell is
    `tcp: SYN-ACK could not be sent` followed by silence, and RX counters that
    move while TX ones do not.

  * DEAD. Not logging at all.

Telling these apart took twenty minutes of ad-hoc shell each time. It is three
questions of the log, so it should be one command - and the answers should be
stated as verdicts, because "11 boot banners" is data and "the board is
power-cycling under load" is the thing you act on.

WHAT IT DOES NOT DO

Read counters off the network. `net_metrics.py --save` / `--diff` already does
that, properly, and this deliberately does not grow a second copy - pass
`--host` and it will tell you to use it. (Four separate hand-rolled versions of
that diff were written before anyone noticed it already existed. Look first.)
"""

import argparse
import contextlib
import datetime
import io
import pathlib
import re
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from device_log import newest_log, _parse_time   # noqa: E402

GREEN, RED, YELLOW, DIM, RESET = (
    "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m")

# The device prints its uptime in every line as `<n>ns`, and that number going
# backwards is the only proof of a restart that does not depend on catching the
# boot banner - a log that started mid-run has no banner to catch.
UC_TIME = re.compile(r',(\d+)ns,')
BOOT = re.compile(r'"Reset cause: ([a-z_]+)')
# The raw evidence, when the running build is new enough to log it.
RAW = re.compile(r'chip_reset (0x[0-9a-f]+), wd_reason (0x[0-9a-f]+)')
COUNTER = re.compile(
    r'"(net|driver health|board health): ([a-z_0-9]+) = (\d+)"')

# A hard fault, which is how UB manifests in the `sanitize` builds: those are
# built with `-fsanitize-minimal-runtime`, so a detected UB calls a handler that
# traps, the trap is an undefined instruction, and the fault handler logs
# COREFAULT with the PC. That signature is what separates "the firmware crashed"
# from "the supply failed": a crash leaves this line, a power event leaves a
# boot banner with had_por and nothing else.
FAULT = re.compile(r'COREFAULT type\((\w+)\).*?PC=(0x[0-9a-f]+)')

# Lines that mean the transmit path has stopped, whatever the cause.
TX_STOPPED = (
    "SYN-ACK could not be sent",
    "link backpressure",
    "stage_drops",
)

# Reports that say the device had something to send: a frame the link did not take, or a SYN, which is answered. Not
# frames_received - a frame may be for somebody else, or ask for nothing - and not udp_send_refused or
# tcp_segments_refused, which also count what had no route or no packet: a device that lost its address is no wedge.
# A counter is reported when it moved (NetMetrics::ChangeReporter, twice a second), so a report of one of these is an
# event of the last half second.
TX_ASKED = ("stage_drops", "tx_drops", "icmp_echo_replies_unsent",
            "icmpv6_echo_replies_unsent", "tcp_syns_received")

# The lines of one counter report follow each other within milliseconds and the next report comes half a second later.
SAME_REPORT = datetime.timedelta(milliseconds=250)

# How long the device must have had something to send, over and over, with not one frame leaving, before that is
# called the wedge: four of the counter reports. A log that ends right after a refusal shows nothing of the kind.
WEDGE_AFTER = datetime.timedelta(seconds=2)


def read(path, since_seconds=None, this_boot=False):
    rows = []
    with open(path, errors="replace") as fh:
        for line in fh:
            m = UC_TIME.search(line)
            rows.append((int(m.group(1)) if m else None, line.rstrip("\n")))
    if this_boot:
        # Walk back to the last point uptime restarted.
        last = 0
        start = 0
        for i, (uc, _) in enumerate(rows):
            if uc is None:
                continue
            if uc < last:
                start = i
            last = uc
        rows = rows[start:]
    elif since_seconds:
        cutoff = time.time() - since_seconds
        kept = []
        for uc, line in rows:
            when = _parse_time(line.split(",", 1)[0])
            if when is None or when.timestamp() >= cutoff:
                kept.append((uc, line))
        rows = kept
    return rows


def analyse(rows):
    boots = [m.group(1) for _, line in rows for m in [BOOT.search(line)] if m]
    raw = {f"chip_reset {m.group(1)} wd {m.group(2)}"
           for _, line in rows for m in [RAW.search(line)] if m}

    # Uptime restarts, counted independently of the banner.
    restarts = 0
    last = 0
    for uc, _ in rows:
        if uc is None:
            continue
        if uc < last:
            restarts += 1
        last = uc

    # Last value of every counter the device reported.
    counters = {}
    for _, line in rows:
        m = COUNTER.search(line)
        if m:
            counters[m.group(2)] = int(m.group(3))

    faults = [(m.group(1), m.group(2))
              for _, line in rows for m in [FAULT.search(line)] if m]
    trouble_at = [i for i, (_, line) in enumerate(rows)
                  if any(s in line for s in TX_STOPPED)]
    tx_trouble = len(trouble_at)
    sent_after, standing = (transmitted(boot_of(rows, trouble_at[-1]))
                            if trouble_at else (None, None))
    return {
        "lines": len(rows),
        "boots": boots,
        "restarts": restarts,
        "uptime_ns": last,
        "counters": counters,
        "tx_trouble": tx_trouble,
        "frames_received": counters.get("frames_received"),
        "frames_sent_after": sent_after,
        "tx_standing": standing,
        "raw": raw,
        "faults": faults,
    }


def boot_of(rows, at):
    """The rows of the boot that row `at` is in: what another boot sent says nothing about this one."""
    first, last = 0, 0
    for i, (uc, _) in enumerate(rows):
        if uc is None:
            continue
        if uc < last:
            if i > at:
                return rows[first:i]
            first = i
        last = uc
    return rows[first:]


def transmitted(rows):
    """What one boot's reports say about its transmit path, as (sent, standing).

    sent: where frames_sent stood when it last moved after the last refusal, None when it is not reported to have. A
    wedge that began inside the window has frames leaving before it and none after, so only "after" counts.

    standing: for how long the device had something to send with no frame leaving - from the first counter report that
    says so and has no frames_sent to the last. The report that has one says nothing of the kind (its frames left), nor
    does a refusal's own line: whether a frame left beside it is in the report after it, which a log may end before.
    Zero when nothing says that a frames_sent which moved would have been reported (no counter of the stack in that
    stretch: an image that logs only the driver's)."""
    value = sent = sent_at = None
    first = last = None
    stack_reports = False
    for uc, line in rows:
        m = COUNTER.search(line)
        name = m.group(2) if m else None
        if name == "frames_sent":
            if int(m.group(3)) != value:
                value = sent = int(m.group(3))
                sent_at = uc
                first = last = None
                stack_reports = False
            continue
        if any(s in line for s in TX_STOPPED):
            sent = None
        same_report = None not in (uc, sent_at) and datetime.timedelta(
            microseconds=(uc - sent_at) / 1000) < SAME_REPORT
        if name in TX_ASKED and uc is not None and not same_report:
            first = uc if first is None else first
            last = uc
        if first is not None and m and m.group(1) == "net":
            stack_reports = True
    if not stack_reports:
        return sent, datetime.timedelta()
    return sent, datetime.timedelta(microseconds=(last - first) / 1000)


def tx_state(a):
    """None (nothing refused), "backpressure" (frames left after the last refusal), "wedge" (the device had something
    to send for WEDGE_AFTER and none left) or "unknown" (refusals, and the log does not say which of the two)."""
    if not a["tx_trouble"]:
        return None
    if a["frames_sent_after"] is not None:
        return "backpressure"
    return "wedge" if a["tx_standing"] >= WEDGE_AFTER else "unknown"


def self_test():
    """The verdict on made-up windows: refusals while the device transmits are backpressure, refusals that go on with
    no frame leaving are the wedge, and refusals the window says no more about are unknown - and are called that."""
    def row(half_seconds, text):   # a report every half second, as the device's
        uptime = half_seconds * 500_000_000
        return (uptime, f'2026-01-01T00:00:00.000Z,0,"NetMetrics.hpp",151,"f",debug,{uptime}ns,"{text}","m"')

    refused = "tcp: SYN-ACK could not be sent (link backpressure)"
    sending = [row(1, "net: frames_sent = 100"), row(1, "driver health: stage_drops = 3"),
               row(1, "net: tcp_segments_refused = 3"), row(2, "net: frames_sent = 180")]
    # The wedge the script was written for, begun inside the window: frames left before the first refusal, none
    # after it, while receive goes on and every SYN is refused its answer.
    stopped = [row(1, "net: frames_sent = 100"),
               row(2, "net: frames_sent = 180")]
    for i in range(3, 9):
        stopped += [row(i, refused), row(i, f"net: frames_received = {i * 40}"),
                    row(i, f"driver health: stage_drops = {i}")]
    # Refused once, then silence on the wire while clients go on asking: SYNs arrive and none is answered.
    silent = [row(2, "net: frames_sent = 180"), row(3, refused)]
    silent += [row(i, f"net: tcp_syns_received = {i}") for i in range(3, 9)]
    # Backpressure that cleared, then the wedge: what counts is after the LAST refusal.
    relapsed = sending + [(uc + 2_000_000_000, line)
                          for uc, line in stopped[2:]]
    # Refusals beside frames that leave, for seconds, and the window ends with a report that carries one (its
    # frames_sent stands before its refusals): nothing after it to read.
    cut = []
    for i in range(1, 9):
        cut += [row(i, f"net: frames_sent = {i * 90}"), row(i, f"net: udp_send_refused = {i}"),
                row(i, f"driver health: stage_drops = {i}")]
    # A burst refused at its end, then an idle device: a frame a second arrives, for somebody else.
    idle = cut + [row(i, f"net: {name} = {90 + i}") for i in range(10, 30, 2)
                  for name in ("frames_received", "frames_dropped_not_for_us")]
    # ... which ends with the next burst: whether its frames left is in the report the log does not have any more.
    idle_then_refused = idle + \
        [row(28, "driver health: stage_drops = 9"), row(
            30, "net: frames_received = 120"), row(35, refused)]
    idle_then_syn = idle + [row(30, "net: tcp_syns_received = 9")]
    # A SYN whose answer is in the next report, and one refusal seconds later: frames left in between.
    answered = [row(1, "net: frames_sent = 90"), row(2, "net: tcp_syns_received = 1"), row(3, "net: frames_sent = 91"),
                row(9, "net: frames_received = 7"), row(9, "driver health: stage_drops = 1")]
    # The address is gone after a refusal: what the services go on sending has no route, and the link is not asked.
    no_route = cut + [row(i, f"net: {name} = {i}") for i in range(10, 30)
                      for name in ("tcp_segments_refused", "udp_send_refused")]
    never = [row(1, "net: frames_received = 50"), row(2, refused)]
    # Only the driver's counters are logged: a frames_sent that moved would not be seen either.
    driver_only = [
        row(i, f"driver health: stage_drops = {i}") for i in range(1, 9)]
    # The board restarted right after the refusal; what the next boot sends clears nothing.
    restarted = [row(8, "net: frames_sent = 500"), row(8, "driver health: stage_drops = 3"),
                 row(1, "net: frames_sent = 300"), row(2, "net: frames_sent = 400")]
    # ... and a wedge that a restart ended stays the finding.
    wedged_then_restarted = stopped + [row(1, "net: frames_sent = 10")]
    quiet = [row(1, "net: frames_sent = 100"),
             row(2, "net: frames_sent = 120")]
    cases = [("refusals while sending", sending, "backpressure"),
             ("sending, then refusals and none leaves", stopped, "wedge"),
             ("a refusal, then SYNs unanswered", silent, "wedge"),
             ("backpressure, then the wedge", relapsed, "wedge"),
             ("the wedge, then a restart", wedged_then_restarted, "wedge"),
             ("the log ends with the refusal", cut, "unknown"),
             ("a refusal, then an idle device", idle, "unknown"),
             ("... and the log ends with a refusal", idle_then_refused, "unknown"),
             ("... and the log ends with a SYN", idle_then_syn, "unknown"),
             ("a SYN answered, then a refusal", answered, "unknown"),
             ("a refusal, then no route", no_route, "unknown"),
             ("a refusal, frames_sent never reported", never, "unknown"),
             ("refusals, only the driver's counters", driver_only, "unknown"),
             ("a refusal, then a restart", restarted, "unknown"),
             ("no refusals", quiet, None)]
    # What a reader sees: the word belongs to the one state it is evidence for.
    says = {"backpressure": "TX BACKPRESSURE", "wedge": "is the WEDGE", "unknown": "TX STATE UNKNOWN",
            None: "no transmit faults logged"}
    failed = 0
    for name, rows, want in cases:
        a = analyse(rows)
        got = tx_state(a)
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            verdict("made up", a)
        said = [s for s, words in says.items() if words in printed.getvalue()]
        ok = got == want and said == [want]
        failed += not ok
        print(f"  {name:<40} {got!s:<14} {'ok' if ok else f'FAILED (want {want})'}")
        if not ok:
            print(printed.getvalue())
    print("device_health self-test:",
          "ok" if not failed else f"{failed} FAILED")
    return 1 if failed else 0


def verdict(path, a, host=None):
    """State what is wrong, not what was counted."""
    print(f"{DIM}{path}{RESET}")
    print(f"  {a['lines']} lines, uptime {a['uptime_ns'] / 1e9:.0f}s")

    raw = a["raw"]
    if a["boots"]:
        causes = {}
        for c in a["boots"]:
            causes[c] = causes.get(c, 0) + 1
        shown = ", ".join(f"{n}x {c}" for c, n in causes.items())
        # What `por` does and does NOT prove.
        #
        # SUGGESTIVE of power: chip_reset.hpp checks WATCHDOG::REASON first and
        # `had_bor` before `had_por`, so a watchdog reset or a sag below the
        # brown-out threshold would have reported itself instead.
        #
        # NOT proof. The CHIP_RESET bits are read-only, nothing clears them,
        # and several reset types are documented as not resetting POWMAN
        # ("powman no") - so a stale bit can sit beside a live one and the enum
        # cannot say which fired. That is why the boot line now carries the raw
        # words, and why this prints them instead of restating the summary.
        if causes.get("por", 0) > 1:
            print(f"  {RED}REBOOTING{RESET}: {shown}")
            if raw:
                print(f"    raw: {', '.join(sorted(raw))}")
                print("    had_por alone means the supply; any other bit beside"
                      " it names the real cause.")
            else:
                print(f"    {YELLOW}this build does not log the raw CHIP_RESET"
                      f" bits, so `por` is suggestive, not conclusive{RESET}")
                print("    reflash a build with PM::reset_detail() to settle it")
            print("    if it IS power: supply, connector, lead resistance, or"
                  " missing bulk capacitance")
            print("    near a part with bursty transmit current. Correlate with"
                  " load - zero reboots")
            print("    while idle and a steady rate under traffic is the"
                  " signature.")
        else:
            print(f"  boots: {shown} {DIM}(one per flash is normal){RESET}")
    if a["restarts"] > len(a["boots"]):
        print(f"  {YELLOW}note{RESET}: uptime restarted {a['restarts']}x but"
              f" only {len(a['boots'])} banners - log started mid-run")

    if a["faults"]:
        print(f"  {RED}CRASHED{RESET}: {len(a['faults'])} hard fault(s) -"
              f" this is firmware, not power")
        seen = {}
        for kind, pc in a["faults"]:
            seen[(kind, pc)] = seen.get((kind, pc), 0) + 1
        for (kind, pc), n in sorted(seen.items(), key=lambda kv: -kv[1]):
            print(f"    {n:>4}x {kind} at PC={pc}")
        print("    On a `sanitize` build a COREFAULT is very likely a UBSan"
              " trap: resolve the PC with")
        print("    llvm-addr2line -e build/<target>.elf <pc>")

    alive = a["lines"] > 0
    if not alive:
        print(f"  {RED}DEAD{RESET}: nothing logged at all")
    elif tx_state(a) == "backpressure":
        # A staging ring that said no while frames kept leaving: TCP sends a refused segment again in the next pass
        # (net.tcp_segments_refused), UDP drops the datagram (net.udp_send_refused). A burst larger than the ring -
        # a crowd of connections closing in one pass, a datagram flood echoed - not a transmitter that stopped.
        print(f"  {YELLOW}TX BACKPRESSURE{RESET}: {a['tx_trouble']} line(s) reporting"
              " backpressure or dropped SYN-ACKs, and transmitting after the last"
              f" (frames_sent went on to {a['frames_sent_after']}).")
        print("    The staging ring refused frames and the device went on sending:"
              " not the wedge; the weather list judges the counts.")
    elif tx_state(a) == "wedge":
        print(f"  {RED}TX STOPPED{RESET}: {a['tx_trouble']} line(s) reporting backpressure or dropped SYN-ACKs,"
              f" and for {a['tx_standing'].total_seconds():.1f}s")
        print("    the device had frames to send and frames_sent did not move"
              f" (frames_received={a['frames_received']}).")
        print("    Alive + asked to answer + not transmitting is the WEDGE.")
    elif tx_state(a) == "unknown":
        print(f"  {YELLOW}TX STATE UNKNOWN{RESET}: {a['tx_trouble']} line(s) reporting backpressure or dropped"
              " SYN-ACKs, and the log")
        print("    does not say what came after the last one: no frame reported as sent, and too little to send"
              " to call that a stop.")
        print("    Ask the device (`ping`, scripts/net_metrics.py twice: does net.frames_sent move?).")
    else:
        print(f"  {GREEN}no transmit faults logged{RESET}")

    interesting = {k: v for k, v in a["counters"].items()
                   if v and any(s in k for s in
                                ("drop", "err", "stall", "fail", "loss",
                                 "exhaust", "overflow", "data_path", "wedge",
                                 "syn_ack", "backpressure"))}
    if interesting:
        print("  non-zero fault counters last seen:")
        for k, v in sorted(interesting.items()):
            print(f"    {k:<28} {v}")

    if host:
        print(f"  {DIM}counters over the network: "
              f"scripts/net_metrics.py {host} --save before.json"
              f"  then --diff before.json{RESET}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--target", default=None,
                    help="build target (default: newest log)")
    ap.add_argument("--log", default=None, help="an explicit .rttlog")
    ap.add_argument("--since", default=None,
                    help="only the last N s/m/h, e.g. 30m")
    ap.add_argument("--boot", action="store_true",
                    help="only the current boot")
    ap.add_argument("--host", default=None,
                    help="device address, for the network-side hint")
    ap.add_argument("--watch", action="store_true",
                    help="re-answer every 30s until interrupted")
    ap.add_argument("--expect-uptime", type=float, default=None,
                    metavar="SECONDS", dest="expect_uptime",
                    help="fail if the device has been up for less than this - "
                         "i.e. it restarted during the window just measured")
    ap.add_argument("--self-test", action="store_true", dest="self_test",
                    help="check the transmit verdict on made-up windows, read no log")
    args = ap.parse_args()
    if args.self_test:
        return self_test()

    since = None
    if args.since:
        unit = args.since[-1]
        n = float(args.since[:-1] if unit in "smh" else args.since)
        since = n * {"s": 1, "m": 60, "h": 3600}.get(unit, 1)

    while True:
        path = pathlib.Path(args.log) if args.log else newest_log(args.target)
        if path is None:
            print(f"{RED}no .rttlog found - is uc_log_printer running?{RESET}")
            return 2
        a = analyse(read(path, since, args.boot))
        verdict(path, a, args.host)

        # "Was this one continuous boot?" - the question that decides whether
        # the numbers just measured describe anything at all.
        #
        # A suite that takes 90 seconds against a device whose uptime is 40 is
        # not a suite that failed; it is a suite that measured two different
        # boots and averaged them. That happened repeatedly on 2026-08-27 and
        # was caught by hand each time, which means it was also missed each
        # time it was not looked for.
        rc = 0
        if args.expect_uptime is not None:
            up = a["uptime_ns"] / 1e9
            if up < args.expect_uptime:
                print(f"  {RED}RESTARTED DURING THIS WINDOW{RESET}: up {up:.0f}s,"
                      f" but the window was {args.expect_uptime:.0f}s")
                print("    Results spanning a restart describe two different"
                      " boots. Re-run before believing them.")
                rc = 1
            else:
                print(f"  {GREEN}one continuous boot{RESET} across the"
                      f" {args.expect_uptime:.0f}s window")

        if not args.watch:
            return rc
        print()
        time.sleep(30)


if __name__ == "__main__":
    sys.exit(main())
