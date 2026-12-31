#!/usr/bin/env python3
"""How long is a radio board unreachable around a roam?

    ./scripts/roam_probe.py 192.168.1.240 --minutes 15 --reboot-every 75 --flood-every 25
    ./scripts/roam_probe.py --self-test

A station on a network of several access points roams by itself (kvasir_devices docs/Net/Cyw43.md, "Roaming"). What
a roam must not do is leave the station unreachable: the network forwards to where it last HEARD the station, so a
station that says nothing after it moved gets nothing - 10 to 24 seconds were measured before the driver announced
itself. This asks the board once a second (`ping -D`; `--interval` down to 0.2 s needs no privilege) for as long
as it is told and reads the board's own log for the same span. Once a second on purpose: a board that is asked
all the time has a reply on its way when it roams, and that reply is the frame the network relearns it by - the
trouble is the board that had nothing to say.

  - every run of echo requests that went unanswered (an outage: when, how long),
  - every roam the board's log reports (`cyw43: roamed to ...`, or the chip events 32 / 9 of a firmware that does
    not handle them), and the longest outage that lies around it,
  - what the board says it did: `drv.roams` and `net.attachment_changes` (asked over the admin port before every
    reboot and at the end) have to move together.

Provoking a roam. When the chip roams is its own decision. On the bench's network of five access points it was
never seen from a station that had been up for more than ten minutes (twenty quiet ones; fifteen with a UDP flood
every 45 s), and it came 13 s to 9 min after a boot - with load and without - in most half hours, and after none
of eight boots in one. `--reboot-every` asks the board to reboot (admin port) that often; `--flood-every` runs
`net_test.py -m udp-echo` that long after a boot and again. Both are the probe's own disturbances and their
seconds are not the roam's: a flood starves the echo requests for its 6 to 10 seconds, a reboot for about as
long. Of an outage only the part OUTSIDE a flood and outside a reboot (from the command to the first answer after
it) is counted. A reboot somebody else asked for - a suite running beside the probe - is taken from its boot line
in the log; a flood somebody else ran is not known and counts. Beside a soak: `--no-counters`, and neither option
above.

Exit status
  0  PASS     at least one roam, no counted outage around one longer than `--limit` seconds (default 5), the link
              never lost, the two counters equal
  1  FAIL     one of those is not so
  2  NO ROAM  the span had no roam: nothing was tested
  3  VOID     the board was reset from outside inside the span (`reset cause: runLow`: the probe's library does
              that when one of its reads fails) - the span says nothing
"""
import argparse
import csv
import datetime
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import devlib
import net_metrics

UTC = datetime.timezone.utc
INTERVAL = 0.2
# A roam's own interruption (the reassociation, the keys) and what leads up to it belong to it: an outage counts
# for a roam when it overlaps this window around the board's report of it.
BEFORE = 15.0
AFTER = 30.0
# A commanded reboot's outage begins with the request that was on its way when the command went out, and at the
# latest when the board has said "rebooting" and gone.
REBOOT_LEAD = 2.0
REBOOT_LAG = 5.0
# A reboot somebody else asked for (a suite running beside the probe) is known by its boot line alone, which comes
# when the board is up again: its outage began up to this long before the line.
BOOT_LEAD = 4.0
BOOT_LAG = 1.0
# No flood is started this close to the next reboot: it would still run when the board goes.
FLOOD_ROOM = 15.0
# net_test.py's flood takes about ten seconds; one that hangs is ended here.
FLOOD_LIMIT = 40.0

ECHO = re.compile(r'^\[(\d+\.\d+)\] \d+ bytes from .*icmp_seq=(\d+) ')
ROAMED = re.compile(r'cyw43: roamed to ')
EVENT = re.compile(r'cyw43: event (\d+) status (\d+) ')
BOOT = re.compile(r'^boot: .* reset cause: (\w+)')
LOST = re.compile(
    r'cyw43: connection lost - rejoining|starting the access point')
COUNTERS = ('drv.roams', 'net.attachment_changes')


def parse_ping(text):
    """`ping -D` output -> {sequence number: time of its answer}."""
    answered = {}
    for line in text.splitlines():
        match = ECHO.match(line)
        if match:
            answered.setdefault(int(match.group(2)), float(match.group(1)))
    return answered


def outages(answered, last_sent, interval=INTERVAL):
    """Runs of unanswered requests as (time the first went out, seconds until an answer came again).

    A request's own time is not in ping's output; it is taken from the last answer before it and the interval.
    Sequence numbers run from 1 to `last_sent`. A run still open at the end is closed there.
    """
    found = []
    if not answered:
        return found
    first = min(answered)
    start_of_run = None
    previous_time = answered[first]
    previous_seq = first
    for seq in range(first + 1, last_sent + 1):
        if seq in answered:
            if start_of_run is not None:
                found.append((start_of_run, answered[seq] - start_of_run))
                start_of_run = None
            previous_time = answered[seq]
            previous_seq = seq
        elif start_of_run is None:
            start_of_run = previous_time + (seq - previous_seq) * interval
    if start_of_run is not None:
        end = previous_time + (last_sent - previous_seq + 1) * interval
        found.append((start_of_run, end - start_of_run))
    return found


def line_time(stamp):
    return datetime.datetime.strptime(stamp[:23], '%Y-%m-%dT%H:%M:%S.%f').replace(tzinfo=UTC).timestamp()


def read_log(lines, start, end):
    """The board's log between two times: its roams, the times it lost its link, its resets from outside."""
    seen = {'roams': [], 'lost': [], 'outside': [], 'asked': [], 'boots': 0}
    pending = None
    for row in csv.reader(lines):
        if len(row) < 8:
            continue
        try:
            when = line_time(row[0])
        except ValueError:
            continue
        if not start <= when <= end:
            continue
        text = row[7]
        if ROAMED.search(text):
            seen['roams'].append(when)
            continue
        if LOST.search(text):
            seen['lost'].append(when)
            continue
        boot = BOOT.match(text)
        if boot:
            seen['boots'] += 1
            pending = None
            # A reboot the board was asked for reports the watchdog, a flash a core reset; the reset wire is this.
            if boot.group(1) == 'runLow':
                seen['outside'].append(when)
            else:
                seen['asked'].append(when)
            continue
        event = EVENT.match(text)
        if event:
            # A firmware that does not handle the roam says only this: 32 begins one, 9 with status 0 ends it.
            if event.group(1) == '32':
                pending = when
            elif event.group(1) == '9' and event.group(2) == '0' and pending is not None:
                seen['roams'].append(when)
                pending = None
    return seen


def merged(windows):
    """Windows (start, stop) sorted, the overlapping ones joined."""
    joined = []
    for start, stop in sorted(windows):
        if joined and start <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(joined[-1][1], stop))
        else:
            joined.append((start, stop))
    return joined


def counted(begin, length, busy):
    """The seconds of an outage that lie outside the probe's own disturbances."""
    end = begin + length
    covered = sum(max(0.0, min(end, stop) - max(begin, start))
                  for start, stop in merged(busy))
    return length - covered


def reboot_windows(times, found, lead=REBOOT_LEAD, lag=REBOOT_LAG):
    """A reboot's own outage: from `lead` before its time (the command's, or its boot line's) to the first answer
    after it. An outage is the reboot's when it begins between `lead` before and `lag` after that time."""
    windows = []
    for time_of in times:
        mine = [begin + length for begin,
                length in found if time_of - lead <= begin <= time_of + lag]
        windows.append((time_of - lead, max(mine, default=time_of)))
    return windows


def around(roam, begin, length):
    return begin <= roam + AFTER and begin + length >= roam - BEFORE


def judge(found, seen, limit, busy=(), tally=None):
    """Each roam with the outage around it that counts longest; the verdict and its reasons.

    `seen` is read_log's; `busy` the probe's floods and reboots; `tally` what the board counted, {name: sum}, or
    None when it was not asked.
    """
    roams = seen['roams']
    rows = []
    for roam in roams:
        mine = [(begin, counted(begin, length, busy), length)
                for begin, length in found if around(roam, begin, length)]
        rows.append((roam, max(mine, key=lambda item: item[1], default=None)))
    worst = max((longest[1] for _, longest in rows if longest), default=0.0)
    elsewhere = [(begin, counted(begin, length, busy), length) for begin, length in found
                 if not any(around(roam, begin, length) for roam in roams)]
    reasons = []
    if seen['outside']:
        verdict = 'VOID'
        reasons.append(
            f"{len(seen['outside'])} reset(s) from outside in the span")
    elif not roams:
        verdict = 'NO ROAM'
    else:
        if worst > limit:
            reasons.append(f'unreachable for {worst:.1f} s around a roam')
        if seen['lost']:
            reasons.append(f"the link was lost {len(seen['lost'])} time(s)")
        if tally is not None and len(set(tally.values())) > 1:
            reasons.append('the board\'s counters disagree: ' +
                           ', '.join(f'{k} {v}' for k, v in sorted(tally.items())))
        verdict = 'FAIL' if reasons else 'PASS'
    return {'verdict': verdict, 'reasons': reasons, 'roams': rows, 'worst': worst, 'elsewhere': elsewhere}


def stamp(when):
    return datetime.datetime.fromtimestamp(when, UTC).strftime('%H:%M:%SZ')


def render(result, found, sent, answered, seen, tally, limit):
    lines = [f"VERDICT: {result['verdict']}  ({len(result['roams'])} roam(s), the longest counted outage around one "
             f"{result['worst']:.1f} s, limit {limit:g} s)"]
    lines += [f'  {reason}' for reason in result['reasons']]
    lines.append(f"  echo requests: {sent} sent, {answered} answered, {len(found)} outage(s) of one request or more; "
                 f"{seen['boots']} boot(s) in the span")
    for roam, longest in result['roams']:
        if longest:
            lines.append(f"  roam at {stamp(roam)}: unanswered for {longest[1]:.1f} s that count "
                         f"({longest[2]:.1f} s in all, from {stamp(longest[0])})")
        else:
            lines.append(f"  roam at {stamp(roam)}: every request answered")
    for begin, mine, length in [item for item in result['elsewhere'] if item[1] >= 1.0][:8]:
        lines.append(f"  with no roam near it: unanswered for {mine:.1f} s that count ({length:.1f} s in all, "
                     f"from {stamp(begin)})")
    for when in seen['lost'][:8]:
        lines.append(f"  link lost at {stamp(when)}")
    if tally is not None:
        lines.append('  the board counted: ' +
                     ', '.join(f'{name} {count}' for name, count in sorted(tally.items())))
    return '\n'.join(lines)


EXIT = {'PASS': 0, 'FAIL': 1, 'NO ROAM': 2, 'VOID': 3}


def self_test():
    failures = []

    def expect(what, got, wanted):
        if got != wanted:
            failures.append(f'{what}: {got!r}, expected {wanted!r}')

    def ping(seqs, base=1000.0):
        return ''.join(f'[{base + seq * INTERVAL:.6f}] 64 bytes from 192.0.2.7: icmp_seq={seq} ttl=64 time=3 ms\n'
                       for seq in seqs) + 'PING 192.0.2.7 ...\nrequest timeout\n'

    def log(roams=(), lost=(), outside=(), boots=0):
        return {'roams': list(roams), 'lost': list(lost), 'outside': list(outside), 'asked': [], 'boots': boots}

    everything = parse_ping(ping(range(1, 101)))
    expect('a hundred answers are read', len(everything), 100)
    expect('... with their times', round(everything[100], 3), 1020.0)
    expect('no outage when every request is answered',
           outages(everything, 100), [])
    expect('a line that reports no answer is none',
           parse_ping('[1000.5] From 192.0.2.1 icmp_seq=7 Destination Host Unreachable\n'), {})

    # Requests 41 .. 90 go unanswered: ten seconds.
    holed = parse_ping(
        ping([seq for seq in range(1, 101) if not 41 <= seq <= 90]))
    found = outages(holed, 100)
    expect('one outage', len(found), 1)
    expect('... beginning when the first unanswered request went out',
           round(found[0][0], 3), 1008.2)
    expect('... lasting until the next answer', round(found[0][1], 3), 10.0)
    expect('an outage still open at the end is closed there',
           [(round(b, 3), round(length, 3))
            for b, length in outages(parse_ping(ping(range(1, 51))), 60)],
           [(1010.2, 2.0)])
    expect('nothing answered at all', outages({}, 60), [])

    def at(seconds):
        when = datetime.datetime.fromtimestamp(seconds, UTC)
        return when.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'

    def line(seconds, text, module='cyw43raw'):
        return f'{at(seconds)},0,"C.hpp",1,"f<a, b>",debug,1ns,"{text}","{module}"\n'

    handled = (line(1009, 'cyw43: roam begins') + line(1009.5, 'cyw43: roamed to [2, 1, 2, 3, 4, 5] - announcing')
               + line(1012, 'boot: image(0.1.0 wifi_sanitize) reset cause: watchdogTimer')
               + line(1014, 'cyw43: connection lost - rejoining')
               + line(1016, 'provision: no network joined - starting the access point so the portal can be reached')
               + line(2000, 'cyw43: roamed to [2, 1, 2, 3, 4, 6] - announcing')
               + line(2001, 'boot: image(0.1.0 wifi_sanitize) reset cause: runLow'))
    seen = read_log(handled.splitlines(), 1000.0, 1020.0)
    expect('a roam the firmware reports', [
           round(r, 1) for r in seen['roams']], [1009.5])
    expect('a reboot the board was asked for is a boot and no reset from outside',
           (seen['boots'], seen['outside'], [round(when) for when in seen['asked']]), (1, [], [1012]))
    expect('a lost connection and the fall back to an access point are both a lost link',
           [round(when) for when in seen['lost']], [1014, 1016])
    late = read_log(handled.splitlines(), 1990.0, 2010.0)
    expect('a boot by the reset wire is a reset from outside, and nobody asked for it',
           ([round(when) for when in late['outside']], late['asked']), ([2001], []))
    unhandled = (line(1009, 'cyw43: event 32 status 0 reason 0') + line(1009.2, 'cyw43: event 9 status 0 reason 0')
                 + line(1012, 'cyw43: event 9 status 0 reason 0') +
                 line(1015, 'cyw43: event 32 status 0 reason 0')
                 + line(1015.1, 'cyw43: event 9 status 1 reason 0'))
    expect('a firmware that only traces the chip events: 32 then 9 with status 0 is one roam',
           [round(r, 1) for r in read_log(unhandled.splitlines(), 1000.0, 1020.0)['roams']], [1009.2])
    across_boot = (line(1009, 'cyw43: event 32 status 0 reason 0')
                   + line(1010, 'boot: image(0.1.0 wifi_sanitize) reset cause: watchdogTimer')
                   + line(1012, 'cyw43: event 9 status 0 reason 0'))
    expect('a roam that began before a boot does not end after it',
           read_log(across_boot.splitlines(), 1000.0, 1020.0)['roams'], [])

    long_gap = judge(found, log([1009.5]), 5.0)
    expect('ten seconds unanswered around a roam: verdict',
           long_gap['verdict'], 'FAIL')
    expect('... the outage is the roam\'s', round(
        long_gap['roams'][0][1][1], 1), 10.0)
    expect('... and the reason is given', long_gap['reasons'], [
           'unreachable for 10.0 s around a roam'])
    expect('the same outage with a higher limit', judge(
        found, log([1009.5]), 15.0)['verdict'], 'PASS')
    expect('an outage far from the roam is not the roam\'s',
           judge(found, log([1100.0]), 5.0)['verdict'], 'PASS')
    expect('... and is listed apart', len(
        judge(found, log([1100.0]), 5.0)['elsewhere']), 1)
    expect('an outage that ends just before the roam\'s window',
           judge([(900.0, 80.0)], log([1000.0]), 5.0)['verdict'], 'PASS')
    expect('... and one that reaches into it', judge(
        [(900.0, 86.0)], log([1000.0]), 5.0)['verdict'], 'FAIL')
    expect('an outage that begins in the half minute after the roam is the roam\'s',
           judge([(1030.0, 10.0)], log([1009.5]), 5.0)['verdict'], 'FAIL')
    expect('... one that begins later is not', judge(
        [(1040.0, 10.0)], log([1009.5]), 5.0)['verdict'], 'PASS')
    expect('no roam in the span tests nothing', judge(
        found, log(), 5.0)['verdict'], 'NO ROAM')
    expect('a roam with every request answered', judge(
        [], log([1009.5]), 5.0)['verdict'], 'PASS')

    # The probe's own disturbances are not the roam's.
    expect('an outage inside a flood counts nothing',
           counted(1008.0, 9.0, [(1007.0, 1018.0)]), 0.0)
    expect('... the part after the flood counts',
           counted(1008.0, 34.0, [(1007.0, 1017.0)]), 25.0)
    expect('... the part before it too', counted(
        1000.0, 10.0, [(1004.0, 1020.0)]), 4.0)
    expect('an outage with no disturbance counts whole',
           counted(1008.0, 9.0, [(900.0, 910.0)]), 9.0)
    expect('two disturbances that overlap are subtracted once',
           counted(1000.0, 20.0, [(1002.0, 1010.0), (1006.0, 1012.0)]), 10.0)
    expect('windows are joined in order of time', merged([(5.0, 7.0), (1.0, 3.0), (2.0, 4.0)]),
           [(1.0, 4.0), (5.0, 7.0)])
    expect('a flood that hides most of an outage: the rest is under the limit',
           judge([(1008.0, 9.5)], log([1012.0]), 5.0, busy=[(1008.0, 1017.0)])['verdict'], 'PASS')
    expect('... an outage that outlasts the flood by 25 s is the roam\'s',
           judge([(1008.0, 34.0)], log([1012.0]), 5.0, busy=[(1007.0, 1017.0)])['worst'], 25.0)
    expect('of two outages around a roam the one that COUNTS longest is its, not the longest',
           judge([(1000.0, 12.0), (1020.0, 4.0)], log([1012.0]), 5.0, busy=[(999.0, 1013.0)])['worst'], 4.0)
    expect('a reboot\'s outage runs from the command to the first answer after it',
           reboot_windows([1000.0], [(999.5, 8.0), (1030.0, 4.0)]), [(998.0, 1007.5)])
    expect('... an outage that begins later is not the reboot\'s',
           reboot_windows([1000.0], [(1005.5, 8.0)]), [(998.0, 1000.0)])
    expect('... one that began before the command neither',
           reboot_windows([1000.0], [(997.5, 8.0)]), [(998.0, 1000.0)])
    expect('a reboot known by its boot line: the outage began before the line',
           reboot_windows([1000.0], [(996.5, 6.0)], BOOT_LEAD, BOOT_LAG), [(996.0, 1002.5)])
    expect('... and an outage that begins after the board is up is not the reboot\'s',
           reboot_windows([1000.0], [(1001.5, 6.0)], BOOT_LEAD, BOOT_LAG), [(996.0, 1000.0)])

    # What else fails a span, and what voids it.
    expect('a lost link fails a span whose roams were answered',
           judge([], log([1009.5], lost=[1015.0]), 5.0)['verdict'], 'FAIL')
    expect('a reset from outside voids it, whatever else happened',
           judge(found, log([1009.5], outside=[1003.0]), 5.0)['verdict'], 'VOID')
    expect('... also a span with no roam', judge(
        [], log(outside=[1003.0]), 5.0)['verdict'], 'VOID')
    equal = {'drv.roams': 3, 'net.attachment_changes': 3}
    expect('counters that moved together', judge(
        [], log([1009.5]), 5.0, tally=equal)['verdict'], 'PASS')
    apart = {'drv.roams': 3, 'net.attachment_changes': 0}
    expect('a roam the network was not told of', judge(
        [], log([1009.5]), 5.0, tally=apart)['verdict'], 'FAIL')
    expect('the verdicts have their exit status', (EXIT['PASS'], EXIT['FAIL'], EXIT['NO ROAM'], EXIT['VOID']),
           (0, 1, 2, 3))
    first, zero = {'drv.roams': 4, 'net.attachment_changes': 4}, {
        'drv.roams': 0, 'net.attachment_changes': 0}
    whole = Tally(first)
    whole.read({'drv.roams': 5, 'net.attachment_changes': 5}, rebooting=True)
    whole.read({'drv.roams': 1, 'net.attachment_changes': 0}, rebooting=True)
    whole.read(zero, rebooting=False)
    expect('what the board had counted before the span is not the span\'s; after a reboot a reading counts whole',
           whole.result(), {'drv.roams': 2, 'net.attachment_changes': 1})
    quiet = Tally(first)
    quiet.read({'drv.roams': 6, 'net.attachment_changes': 6}, rebooting=False)
    quiet.read({'drv.roams': 7, 'net.attachment_changes': 7}, rebooting=False)
    expect('with no reboot each reading adds what came since the last', quiet.result(),
           {'drv.roams': 3, 'net.attachment_changes': 3})
    holed = Tally(first)
    holed.read(None, rebooting=True)
    holed.read(zero, rebooting=False)
    expect('a reading the board did not answer: the sum says nothing',
           (holed.result(), holed.unread), (None, 1))
    expect('... and one missing at the start too', Tally(None).result(), None)
    shown = render(judge([(1008.0, 34.0)], log([1012.0], boots=1), 5.0, busy=[(1007.0, 1017.0)], tally=apart),
                   [(1008.0, 34.0)], 100, 66, log([1012.0], boots=1), apart, 5.0)
    expect('the report names the counted seconds and the whole outage',
           'unanswered for 25.0 s that count (34.0 s in all' in shown, True)

    for failure in failures:
        print(f'roam_probe: {failure}')
    print(f'roam_probe: {"FAILED" if failures else "ok"} (self-test)')
    return 1 if failures else 0


def board_counters(host):
    """What the board has counted since its boot, or None when it does not answer."""
    try:
        metrics = net_metrics.fetch(host)
    except OSError:
        return None
    return {name: metrics.get(name, 0) for name in COUNTERS}


class Tally:
    """What the board counted INSIDE the span, across its reboots.

    The counters start at zero with every boot. So: what they showed when the span began is subtracted from the
    first reading, every reading before a reboot is added, and after a reboot the next reading counts whole.
    """

    def __init__(self, at_start):
        self.since = at_start
        self.total = {name: 0 for name in COUNTERS}
        self.unread = 0 if at_start is not None else 1

    def read(self, counters, rebooting):
        """A reading; `rebooting` when the board is asked to reboot right after it."""
        if counters is None or self.since is None:
            self.unread += 1
        else:
            for name in COUNTERS:
                self.total[name] += counters[name] - self.since[name]
        if rebooting:
            self.since = {name: 0 for name in COUNTERS}
        elif counters is not None:
            self.since = counters

    def result(self):
        """{name: count}, or None when a reading is missing: then the sum says nothing."""
        return None if self.unread else dict(self.total)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('host', nargs='?', help='the board\'s address')
    parser.add_argument('--minutes', type=float, default=15.0,
                        help='how long to ask (default 15)')
    parser.add_argument('--target', default='wifi_sanitize',
                        help='the image, for its log (default wifi_sanitize)')
    parser.add_argument(
        '--build', help='the build tree (default: build beside scripts)')
    parser.add_argument('--limit', type=float, default=5.0,
                        help='counted seconds unanswered around a roam that fail')
    parser.add_argument('--interval', type=float, default=1.0,
                        help='seconds between two requests (default 1)')
    parser.add_argument('--reboot-every', type=float, default=0.0, metavar='SECONDS',
                        help='ask the board to reboot that often: a boot is what a roam follows (default: not)')
    parser.add_argument('--flood-every', type=float, default=0.0, metavar='SECONDS',
                        help='stress the link with net_test.py -m udp-echo that long after a boot and again')
    parser.add_argument('--no-counters', action='store_true',
                        help='do not ask the board for its counters: beside a soak, whose suites reboot the board '
                        'and use the admin port themselves')
    parser.add_argument('--self-test', action='store_true',
                        help='check this script against made-up runs')
    options = parser.parse_args()
    if options.self_test:
        return self_test()
    if not options.host:
        parser.error('a host, or --self-test')
    count = int(options.minutes * 60 / options.interval)
    flood = [sys.executable, '-B', str(Path(__file__).resolve().parent / 'net_test.py'), options.host, '-m',
             'udp-echo']
    floods, reboots = [], []
    tally = None if options.no_counters else Tally(
        board_counters(options.host))
    began = time.time()
    # ping writes into a file: a pipe nobody reads while the floods run fills after a thousand lines and stops it.
    # `-w` ends it whatever happens.
    with tempfile.TemporaryFile('w+') as record:
        with subprocess.Popen(['ping', '-D', '-n', '-i', str(options.interval), '-W', '1', '-c', str(count), '-w',
                               str(int(options.minutes * 60) + 5), options.host], stdout=record,
                              stderr=subprocess.DEVNULL) as asking:
            next_reboot = time.monotonic() + 3.0 if options.reboot_every > 0 else None
            next_flood = time.monotonic() + options.flood_every if options.flood_every > 0 else None
            while asking.poll() is None:
                now = time.monotonic()
                if next_reboot is not None and now >= next_reboot:
                    next_reboot = now + options.reboot_every
                    if tally is not None:
                        tally.read(board_counters(
                            options.host), rebooting=True)
                    reboots.append(time.time())
                    devlib.admin(options.host, 'reboot')
                    if next_flood is not None:
                        next_flood = time.monotonic() + options.flood_every
                elif next_flood is not None and now >= next_flood:
                    next_flood = now + options.flood_every
                    if next_reboot is None or next_reboot - now > FLOOD_ROOM:
                        started = time.time()
                        try:
                            subprocess.run(flood, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                                           timeout=FLOOD_LIMIT)
                        except subprocess.TimeoutExpired:
                            pass
                        floods.append((started, time.time()))
                time.sleep(0.2)
        record.seek(0)
        output = record.read()
    ended = time.time()
    if tally is not None:
        tally.read(board_counters(options.host), rebooting=False)
    counted_by_board = tally.result() if tally is not None else None
    unread = tally.unread if tally is not None else 0
    answered = parse_ping(output)
    found = outages(answered, count, options.interval)
    build = Path(options.build) if options.build else Path(
        __file__).resolve().parent.parent / 'build'
    lines = []
    for log in sorted((build / 'rtt_log' / options.target).glob('*.rttlog')):
        lines += log.read_text(errors='replace').splitlines()
    seen = read_log(lines, began, ended)
    # The probe's own reboots by their commands; any other the log shows (a suite beside it) by its boot line.
    busy = floods + reboot_windows(reboots, found) + \
        reboot_windows(seen['asked'], found, BOOT_LEAD, BOOT_LAG)
    result = judge(found, seen, options.limit, busy, counted_by_board)
    print(render(result, found, count, len(answered),
          seen, counted_by_board, options.limit))
    print(f'  the probe itself: {len(reboots)} reboot(s) asked for, {len(floods)} flood(s)'
          + (f'; the board\'s counters could not be read {unread} time(s) and are not judged' if unread else '')
          + ('; the board\'s counters were not asked for' if tally is None else ''))
    return EXIT[result['verdict']]


if __name__ == '__main__':
    sys.exit(main())
