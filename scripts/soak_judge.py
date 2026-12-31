#!/usr/bin/env python3
"""Judge a soak: what happened to the BOARD, beside what the suites reported.

    soak_judge.py <soak directory> [--build DIR] [--target NAME] [--kernel-log FILE] [--json]
    soak_judge.py --self-test

soak.py counts suite runs. It cannot know that the board was reset from outside in the middle of one - the probe's
library pulls the reset pin when a read of it fails - or that the log printer lost the image because somebody
built the target under it. A run with either inside reads exactly like a firmware fault ("the device stopped
sending entirely", "Connection reset by peer", "the device restarted during the test"), and two soaks of twenty
hours were read that way before anybody looked. This puts the two records side by side.

What is read:

    <dir>/results.jsonl                        a line a suite run: t_start, duration, cycle, suite, ok, tests
    <build>/rtt_log/<target>/*.rttlog          the device's own log: boots and why, sanitizer reports, panics
    <build>/rtt_log/<target>/*.status.log      the printer's: a probe read that failed, an image it lost

    the same two of every soak beside it       a directory next to <dir> whose runs overlap: a parallel soak's others
    --kernel-log FILE                          `journalctl -k -o short-iso-precise > FILE` (soak_all.py)

<build> is two directories above the soak directory, <target> what follows the time stamp in its name
(build/soak/20261126_200049_dual_sanitize).

Everything counts by the time of its LINE, from the first run's start to the last run's end - never by the file
it is in: the printer session from before the flash goes on writing its file until the flash, and a count by
file took ten resets of the afternoon for the soak's.

A boot is one of:

    planned       the watchdog, announced by the firmware (a suite asked for the reboot)
    from outside  the reset pin (the probe's library, a person)
    its own       anything else: the firmware reset itself and nobody asked, a debugger did, the supply dipped. A
                  finding.

The verdict, and the exit status:

    0  PASS          no failed run stands, the device log reports nothing, the printer kept the image
    1  FAIL          a failed run with nothing from outside inside it, a boot of the firmware's own, a report in
                     the device log (sanitizer, assertion, panic, fault), or a malfunction counter that moved
                     outside the suite that injects faults (soak.py's list)
    2  INCONCLUSIVE  nothing against the firmware, but too little to go by: more void cycles than allowed (below), a
                     restart without its boot line, an image the printer lost (from then on the device log is no
                     witness), a line of results.jsonl that is no record, counters nobody read, a suite without a run
                     that counts

A failed run with a reset from outside inside it is VOID: not the firmware's, and not a pass either. Another cycle's
run of the suite makes up for it; without one the soak is INCONCLUSIVE. soak.py fails such a soak all the same: a line
here says when it holds nothing else against it (soak_all.py reads it).

Malfunction counters are soak.py's (failing_counters): what moved and neither the weather list nor, in the fault
suite, the injected fault explains. A fault run that left no counters per case leaves the soak INCONCLUSIVE, and so
does a suite whose counters went unread in more than one of ten runs.

A hole in the device log is ten seconds without a line (the board writes two a second), or lines the printer or the
device says are lost. It makes the CYCLE it falls into void, and both beside it when it lies across their border; so
does a reset from outside, in a run or between two. The verdict's line counts the void cycles; they prove nothing. The
soak passes with two of twenty-five (none in fewer than thirteen), never two in a row, and each suite needs a run in a
cycle that counts. Every reset from outside stands in the verdict's line with its time, whatever the verdict.

A board can be disturbed without being reset, and its own log shows nothing: the T1S chip lost its SPI frame in the
second the W5500 board beside it was reset (2026-12-23). So a reset from outside of ANOTHER board of a parallel soak
can disturb this one. A run that failed or moved a counter within DISTURBED_SECONDS of it is void, named with the board
and the time, and voids its cycle under the same limit; the same in a run that nothing disturbed is a finding. A run
that passed all the same is no weaker evidence for it: it is listed and counts. The mixed load says WHEN a connection
broke or an upload began to stand: what began more than DISTURBED_SECONDS before a reset, the board's own or another's,
did not come of it. The kernel log (USB disconnects, network links down, of every port) only informs: a link goes down
at each reset and flash of ours. All times are when the PC RECEIVED the line, seconds behind the event when a printer
connected again.

What speaks AGAINST the firmware in a void cycle counts all the same: a board that hangs makes a hole too. So does a
restart the hole swallowed: the board's own clock, in every line, begins again.

A hole is one whatever the printer does later. A Kvasir probe that lost its printer reads on for ten minutes and hands
its 64 KiB out afterwards, and those lines are stamped when they came, not when the board wrote them: they are read as
the later run's. What did not fit is gone.

Two findings are no single run's, and fail the soak: a cycle that ran nothing because the board did not answer (every
run before it may have passed), and a throughput whose second half is well below its first (soak.py fallen()).

A run that ended with exit status 3 could not run WHOLE on this image (a case skipped: the radio's build has no
DHCP server to switch). When every run of that suite says so, it is the image's and costs coverage, not the
verdict. When the same suite ran whole in another cycle, something changed while the soak ran: those runs stand
as failures.
"""
import argparse
import bisect
import datetime
import json
import re
import sys
import tempfile
from pathlib import Path

import find_board
import soak

UTC = datetime.timezone.utc
STAMP = re.compile(r'^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?)Z[ ,]')
RESET_CAUSE = re.compile(r'Reset cause: (\w+)')
BOOT_GUARD = re.compile(r'boot guard: (\w+)')
REPORT = re.compile(r'UB:|libc/libc\+\+ assert\(|ended in a (?:panic|fault)')
# The one reset cause that is nobody's fault here: the RUN pin. A reset of the cores alone (`coreReset`) is a debugger's
# or the firmware's own, and nothing tells the two apart.
FROM_OUTSIDE = ('runLow',)
PRINTER_LOST = ('runs something else', 'through its reset line')
# The board logs twice a second, and the longest pause of a healthy soak, its reboots among them, was 2.2 s (42 soaks).
HOLE_SECONDS = 10.0
# So many cycles in a hundred may be void, by a hole or a reset from outside: two of the closing soak's twenty-five.
VOID_PERCENT = 8
# How far from the boot line of another board a disturbance may lie. The recorded ones (2026-12-22 22:24:42 and
# 22:31:40, 2026-12-23 00:23:36 and 10:45:31): the line came up to 4.2 s behind the event as the kernel saw it, and the
# T1S chip was hit a second time 4.5 s behind the line.
DISTURBED_SECONDS = 5.0
# What the mixed load says of a connection that broke or an upload that stood: the second of its load (net_soak.py).
SAID_AT = re.compile(r'\bt=(\d+)s\b')
# A printer that resets its board through the reset line says so 0.15 to 0.2 s ahead of the boot line (nine recorded).
# That reset is this bench's own: it disturbs nobody.
RESET_LINE = 'resetting target through its reset line'
RESET_LINE_SECONDS = 2.0
USB_GONE = re.compile(r'\busb (\S+): USB disconnect')
LINK_DOWN = re.compile(r'(\w+):? (?:NIC )?Link is Down')
# The PC's port a USB path (1-5.1.3.1) or a USB network link's (1-5.2:1.0) begins at. All behind it is one group: one
# cable, and with a hub that has no supply of its own (chains 2 and 4, the J-Link `receiver`, both T1S sticks) one feed.
PC_PORT = re.compile(r' (\d+-\d+)(?:\.\d+)*:')
# What the kernel says of one event comes within 0.8 s (a hub of thirteen devices).
SAME_MOMENT = 1.0
# The line for soak_all.py.
EXCUSED = 'soak.py: nothing against the soak but what the resets from outside did'
# channel, ..., the board's own clock, "message": the second column and the only one in ns. 65535 is the printer's own.
BOARD_CLOCK = re.compile(r'^[^,]*,(?!65535,)(\d+),.*?,(\d+)ns,"')
# The printer's words (uc_log host/uc_log/printer, probe) and the device's (`N log records lost on this channel`) for
# lines that are not in the log. Not PRINTER_LOST's: nothing happened to the board, a failed run stays one.
LINES_LOST = re.compile(r"\bis lost\b|\bdata lost\b|\brows? lost\b|of the log lost at the probe|did not keep them|"
                        r"the target dropped \d+ log|log records? lost on this|corrupted data removed|"
                        r"the target does NOT run|not decoding: the target")
# A read through the probe that failed, as the printer says it: a J-Link's call (`caught JLINK_...`), a Kvasir debug
# probe's failure of the debug link (uc_log host/uc_log/probe/Client.hpp describe()), or either one's silent target.
PRINTER_READ_FAILED = ('caught JLINK_', 'no answer from the target', "nothing answers on the target's debug port",
                       "the target's debug domain does not power up", 'the target kept the access waiting',
                       'data damaged on the debug wires', 'the target broke the debug protocol',
                       'the probe has lost the target')


def line_time(line):
    """The time a log line carries, or None."""
    match = STAMP.match(line)
    return datetime.datetime.fromisoformat(match.group(1) + '+00:00').timestamp() if match else None


def read_records(directory):
    """(suite runs, the records of the cycles' ends, lines that are no record)."""
    runs = []
    ends = []
    torn = 0
    results = Path(directory) / 'results.jsonl'
    if not results.is_file():
        return runs, ends, torn
    for line in results.read_text(errors='replace').splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            torn += 1
            continue
        if record.get('kind') == 'run' and 't_start' in record:
            runs.append(record)
        elif record.get('kind') == 'cycle':
            ends.append(record)
    return runs, ends, torn


def read_device_log(files, start, end):
    """(boots, reports, holes, restarts without a boot line, lines seen in the window). A boot: (time, reset cause, boot
    guard word or None); a hole: (since, until, text)."""
    causes = []
    guards = []
    reports = []
    lost = []
    seen = []
    began = []
    for path in files:
        clocks = {}
        for line in Path(path).read_text(errors='replace').splitlines():
            when = line_time(line)
            if when is None or not start <= when <= end:
                continue
            seen.append(when)
            clock = BOARD_CLOCK.match(line)
            if clock:
                channel, now = clock.group(1), int(clock.group(2)) / 1e9
                if now < clocks.get(channel, 0.0) - 1.0:
                    began.append(when)
                clocks[channel] = now
            cause = RESET_CAUSE.search(line)
            if cause:
                causes.append((when, cause.group(1)))
            guard = BOOT_GUARD.search(line)
            if guard:
                guards.append((when, guard.group(1)))
            if REPORT.search(line):
                reports.append((when, line.strip()[-160:]))
            if LINES_LOST.search(line):
                lost.append(
                    (when, when, f'{stamp(when)} {line.strip()[-120:]}'))
    boots = []
    for when, cause in sorted(causes):
        # The boot guard's line is logged with the reset cause's, in the same instant.
        near = [word for at, word in guards if abs(at - when) <= 0.5]
        boots.append((when, cause, near[0] if near else None))
    times = [start, *sorted(seen), end]
    silent = [(since, until, f'{stamp(since)} {until - since:.0f} s without a line: what the board logged then is '
               'lost, or stamped when it came')
              for since, until in zip(times, times[1:]) if until - since > HOLE_SECONDS]
    unsaid = [(when, "the board's clock begins again") for when in began
              if not any(abs(at - when) <= 2.0 for at, _ in causes)]
    return boots, reports, silent + lost, unsaid, len(seen)


def read_printer_log(files, start, end):
    """(lines that say the image was lost, that a probe read failed), each (time, text), and those that say that log
    lines are lost, as holes: (since, until, text)."""
    lost = []
    failed = []
    holes = []
    for path in files:
        for line in Path(path).read_text(errors='replace').splitlines():
            when = line_time(line)
            if when is None or not start <= when <= end:
                continue
            if any(mark in line for mark in PRINTER_LOST):
                lost.append((when, line.strip()[-120:]))
            elif any(mark in line for mark in PRINTER_READ_FAILED):
                failed.append((when, line.strip()[-120:]))
            elif LINES_LOST.search(line):
                holes.append(
                    (when, when, f'{stamp(when)} {line.strip()[-120:]}'))
    return lost, failed, holes


def read_beside(directory, build, start, end):
    """(the boards that soaked beside this one: {board: its log has a line of this soak's time}, their resets from
    outside as (time, board))."""
    def lines(target, pattern):
        for path in sorted((build / 'rtt_log' / target).glob(pattern)):
            if path.stat().st_mtime >= start - DISTURBED_SECONDS:
                with path.open(errors='replace') as file:
                    yield from file

    boards = {}
    resets = []
    for results in sorted(directory.parent.glob('*/results.jsonl')):
        other = results.parent
        if other.name == directory.name or results.stat().st_mtime < start:
            continue
        runs = read_records(other)[0]
        if not runs or min(run['t_start'] for run in runs) > end or max(read_until(run) for run in runs) < start:
            continue
        target = other.name.split('_', 2)[-1]
        board = find_board.board_of(target) or target
        ours = [line_time(line) or 0.0 for line in lines(
            target, '*.status.log') if RESET_LINE in line]
        for line in lines(target, '*.rttlog'):
            if not boards.get(board):
                boards[board] = start <= (line_time(line) or 0.0) <= end
            cause = RESET_CAUSE.search(line)
            when = line_time(line) if cause and cause.group(
                1) in FROM_OUTSIDE else None
            if when is not None and start - DISTURBED_SECONDS <= when <= end + DISTURBED_SECONDS and not any(
                    0 <= when - at <= RESET_LINE_SECONDS for at in ours):
                resets.append((when, board))
        boards.setdefault(board, False)
    return boards, sorted(resets)


def read_kernel_log(path):
    """(the time of its first and of its last line, its USB disconnects and links down as (time, group, text))."""
    times = []
    events = []
    try:
        lines = Path(path).read_text(errors='replace').splitlines()
    except OSError as error:
        raise argparse.ArgumentTypeError(str(error)) from error
    for line in lines:
        try:
            when = datetime.datetime.fromisoformat(line.split(' ', 1)[0])
        except ValueError:
            continue
        if when.tzinfo is None:
            continue
        times.append(when.timestamp())
        gone, down = USB_GONE.search(line), LINK_DOWN.search(line)
        if gone or down:
            port = PC_PORT.search(line)
            what = f'USB {gone.group(1)} gone' if gone else f'{down.group(1)} link down'
            events.append(
                (when.timestamp(), f'PC port {port.group(1)}' if port else what, what))
    if not times:
        raise argparse.ArgumentTypeError(
            f'{path}: no line with a time and its zone (journalctl -k -o short-iso-precise)')
    return min(times), max(times), events


def kind_of(cause, guard):
    if cause in FROM_OUTSIDE:
        return 'from outside'
    if cause == 'watchdogTimer' and guard == 'planned':
        return 'planned'
    return 'its own'


def read_until(run):
    """When its counters were read for the second time, behind the suite's end."""
    return run['t_start'] + max(run['duration'], run.get('seconds', 0.0)) + 1.0


def void_cycles(runs, holes):
    """(every cycle in the order they ran, {a void one: what fell into it}). A cycle lasts until the next one begins."""
    begins = {}
    for run in runs:
        begins[run['cycle']] = min(
            run['t_start'], begins.get(run['cycle'], run['t_start']))
    cycles = sorted(begins, key=begins.get)
    times = [begins[cycle] for cycle in cycles]
    void = {}
    for since, until, text in sorted(holes):
        for index in range(max(0, bisect.bisect_right(times, since) - 1), bisect.bisect_right(times, until)):
            void.setdefault(cycles[index], []).append(text)
    return cycles, void


def judge(runs, ends, boots, reports, holes, unsaid, torn, device_lines, printer_lost, printer_read_failed,
          boards_beside=(), resets_beside=(), kernel=None):
    """The verdict as a dictionary; see the module's text for what it means."""
    def inside(run, when, until=None):
        return run['t_start'] <= when <= (until or run['t_start'] + run['duration'] + 1.0)

    outside = [(when, cause) for when, cause,
               guard in boots if kind_of(cause, guard) == 'from outside']
    own = [(when, cause, guard)
           for when, cause, guard in boots if kind_of(cause, guard) == 'its own']
    planned = sum(1 for _, cause, guard in boots if kind_of(
        cause, guard) == 'planned')
    whole = {run['suite'] for run in runs if run.get('ok')}
    # Incomplete in every run of its suite: the image's. Incomplete here and whole elsewhere: a failure.
    of_the_image = [run for run in runs if soak.is_incomplete(
        run) and run['suite'] not in whole]
    failed = [run for run in runs if not run.get(
        'ok') and not any(run is other for other in of_the_image)]
    void = []
    stands = []

    def events_inside(run, until=None):
        events = [f'reset ({cause})' for when,
                  cause in outside if inside(run, when, until)]
        return events + ['the printer lost the image' for when, _ in printer_lost if inside(run, when, until)]

    def beside(run, lasted):
        return [f'disturbed from outside: {board} was reset at {stamp(when)}' for when, board in resets_beside
                if run['t_start'] - DISTURBED_SECONDS <= when <= run['t_start'] + lasted + DISTURBED_SECONDS]

    def counted(run):
        return max(run['duration'], run.get('seconds', 0.0))

    def first_wrong(run):
        """Seconds into the run until what failed in it began: what came first is not a later reset's."""
        return min([run['duration'], *(float(at) for test in run.get('tests') or [] if test.get('verdict') == 'FAIL'
                                       for at in SAID_AT.findall(str(test.get('detail'))) if run['suite'] == 'mixed')])

    def moves(run):
        return [f"cycle {run['cycle']} {run['suite']} at {stamp(run['t_start'])}: {soak.movement(run, name, delta)}"
                for name, delta in soak.failing_counters(run).items()]

    for run in failed:
        events = events_inside(run, run['t_start'] + min(
            run['duration'] + 1.0, first_wrong(run) + DISTURBED_SECONDS)) + beside(run, first_wrong(run))
        (void if events else stands).append((run, events))
    # A counter that moved in a run with a reset from outside inside it says nothing: the reset set it back. Inside is
    # until the counters are read: they are moments behind the suite's end, and a reset between the two counts anew.
    counts = [run for run in runs if moves(
        run) and not events_inside(run, read_until(run))]
    moved = [move for run in counts if not beside(
        run, counted(run)) for move in moves(run)]
    # Another board's reset set nothing back: what moved is said, with what it is put down to.
    disturbed = [f'{move} [{", ".join(beside(run, counted(run)))}]' for run in counts if beside(run, counted(run))
                 for move in moves(run)]
    # The runs another board's reset did harm to. Each voids its cycle; one that passed all the same voids nothing.
    harmed = [run for run in runs if any(run is other for other, _ in void) and beside(run, run['duration'])
              or any(run is other for other in counts) and beside(run, counted(run))]
    resets = [(when, when, f'{stamp(when)} reset from outside ({cause})') for when, cause in outside] + [
        (run['t_start'], run['t_start'],
         f"{stamp(run['t_start'])} {run['suite']}: {beside(run, counted(run))[0]}")
        for run in harmed]
    cycles, spoilt = void_cycles(runs, holes + resets)
    too_few = len(spoilt) * 100 > VOID_PERCENT * len(cycles) or any(
        one in spoilt and other in spoilt for one, other in zip(cycles, cycles[1:]))
    hit = {run['cycle'] for run in runs if any(
        inside(run, when) for when, _ in outside)}
    bad = {run['cycle'] for run, _ in stands}
    between = sum(1 for when, _ in outside if not any(
        inside(run, when) for run in runs))
    # A fault run without its cases' counters: what moved in it beside the injected faults is unknown, not clean.
    unjudged = [run for run in runs if soak.faults_unjudged(
        run) and not events_inside(run) and run not in harmed]
    unread = [run for run in runs if not run.get('counters_read', True)]
    # A radio board on its way to another access point misses one now and then.
    too_many = {suite for suite in {run['suite'] for run in unread}
                if sum(run['suite'] == suite for run in unread) > sum(run['suite'] == suite for run in runs) // 10}
    # Every run of the suite had a reset from outside inside it, or lies in a void cycle: nothing here proves the suite.
    unproven = sorted({run['suite'] for run in runs} - {
        run['suite'] for run in runs if run['cycle'] not in spoilt and not events_inside(run, read_until(run))})
    # The counters say that the board restarted between their two readings, the log does not.
    unsaid = unsaid + [(run['t_start'], f"cycle {run['cycle']} {run['suite']}") for run in runs if run.get('restarted')
                       and not any(run['t_start'] <= when <= read_until(run) for when, *_ in boots)]
    fell = soak.fallen(soak.compute_stats(
        [run for run in runs if not events_inside(run) and run not in harmed]))
    unanswered = [end for end in ends if soak.unanswered(end)]
    # soak.py knows no reset: what it says of the runs that had none inside, and of the cycles that had none.
    apart = [run for run in runs if not events_inside(
        run, read_until(run)) and run not in harmed]
    excused = bool(resets) and not soak.why_it_fails(soak.compute_stats(apart + ends)) and all(
        end.get('ok') or end['cycle'] in void_cycles(runs, resets)[1] for end in ends)
    if stands or own or reports or moved or unanswered or fell:
        verdict = 'FAIL'
    elif not device_lines or too_few or unsaid or torn or printer_lost or unjudged or too_many or unproven:
        verdict = 'INCONCLUSIVE'
    else:
        verdict = 'PASS'
    return {
        'verdict': verdict,
        'runs': len(runs),
        'failed runs': len(failed),
        'failed runs that stand': [describe(run, events) for run, events in stands],
        'failed runs that are void': [describe(run, events) for run, events in void],
        'runs this image cannot run whole': [describe(run, []) for run in of_the_image],
        'malfunction counters moved': moved,
        'fault runs whose counters were not judged': [describe(run, []) for run in unjudged],
        'runs whose counters were not read': [describe(run, []) for run in unread],
        'suites whose counters went unread too often': sorted(too_many),
        'suites without a run that counts': unproven,
        'throughput that fell over the soak': fell,
        'cycles the board did not answer': [f"cycle {cycle['cycle']}" for cycle in unanswered],
        'cycles': len(cycles),
        'cycles with a reset from outside inside a run': len(hit),
        'cycles with a failure that stands': len(bad),
        'void cycles': [f'cycle {cycle}: {why[0]}' + (f' (and {len(why) - 1} more)' if why[1:] else '')
                        for cycle, why in spoilt.items()],
        'void cycles are too many': too_few,
        'cycles clean': len([cycle for cycle in cycles if cycle not in hit and cycle not in bad and cycle not in spoilt
                             and not any(run['cycle'] == cycle for run, _ in void)]),
        'boots planned': planned,
        'resets from outside': [stamp(when) for when, _ in outside],
        'boards beside': [board + ('' if read else ': NO LOG') for board, read in sorted(dict(boards_beside).items())],
        'resets from outside beside': [f'{board} {stamp(when)}' for when, board in resets_beside],
        'malfunction counters moved in a disturbed run': disturbed,
        'disturbed runs that passed all the same': [
            describe(run, beside(run, counted(run))) for run in runs
            if beside(run, counted(run)) and run not in failed and not moves(run)],
        'the kernel log beside the runs above': beside_the_runs(
            kernel or [], [run for run in runs if run in failed or moves(run) or events_inside(run, read_until(run))
                           or beside(run, counted(run))]),
        'soak.py holds nothing else against it': excused,
        'resets from outside between runs': between,
        'boots of its own': [f'{stamp(when)} {cause} (boot guard: {guard})' for when, cause, guard in own],
        'device log lines': device_lines,
        'device log reports': [f'{stamp(when)} {text}' for when, text in reports],
        'holes in the device log': len(holes),
        'restarts without a boot line': [f'{stamp(when)} {text}' for when, text in sorted(unsaid)],
        'lines of results.jsonl that are no record': [f'{torn}: a run nobody judges'] if torn else [],
        'printer lost the image': [f'{stamp(when)} {text}' for when, text in printer_lost],
        'probe reads that failed': len(printer_read_failed),
    }


def beside_the_runs(kernel, runs):
    """For each of these runs what the kernel log says of its time: moment by moment, what belongs together as one."""
    lines = []
    for run in runs:
        moments = []
        for when, group, what in sorted(kernel):
            if run['t_start'] - DISTURBED_SECONDS <= when <= read_until(run) + DISTURBED_SECONDS:
                if not moments or when - moments[-1][0] > SAME_MOMENT:
                    moments.append((when, {}))
                moments[-1][1].setdefault(group, []).append(what)
        if moments:
            lines.append(describe(run, []).split(' - ')[0] + ': ' + ', '.join(f'{stamp(when)} ' + ' + '.join(
                f'{group}: {len(whats)} at once ({whats[0]} ...)' if whats[1:] else whats[0]
                for group, whats in groups.items()) for when, groups in moments))
    return lines


def stamp(when):
    return datetime.datetime.fromtimestamp(when, UTC).strftime('%H:%M:%SZ')


def describe(run, events):
    tests = run.get('tests') or []
    wrong = [f"{test.get('name')}: {' '.join(str(test.get('detail', '')).split())[:90]}" for test in tests
             if isinstance(test, dict) and test.get('verdict') not in ('PASS', None)]
    text = f"cycle {run['cycle']} {run['suite']} at {stamp(run['t_start'])}"
    if wrong:
        text += ' - ' + '; '.join(wrong)
    if events:
        text += ' [' + ', '.join(events) + ']'
    return text


def judge_directory(directory, build=None, target=None, kernel_log=None):
    directory = Path(directory)
    build = Path(build) if build else directory.parent.parent
    target = target or directory.name.split('_', 2)[-1]
    runs, ends, torn = read_records(directory)
    if not runs:
        return {'verdict': 'INCONCLUSIVE', 'runs': 0, 'note': f'no suite run in {directory}/results.jsonl'}
    start = min(run['t_start'] for run in runs)
    end = max(read_until(run) for run in runs)
    logs = build / 'rtt_log' / target
    boots, reports, holes, unsaid, device_lines = read_device_log(
        sorted(logs.glob('*.rttlog')), start, end)
    lost, failed, unwritten = read_printer_log(
        sorted(logs.glob('*.status.log')), start, end)
    result = judge(runs, ends, boots, reports, holes + unwritten, unsaid, torn,
                   device_lines, lost, failed, *
                   read_beside(directory, build, start, end),
                   kernel_log[2] if kernel_log else None)
    result['kernel log'] = (f'{len(kernel_log[2])} USB disconnects and links down, lines from {stamp(kernel_log[0])} '
                            f'to {stamp(kernel_log[1])}') if kernel_log else 'none given'
    result['target'] = target
    result['hours'] = round((end - start) / 3600, 2)
    return result


def render(result):
    void = f", {len(result['void cycles'])} of {result['cycles']} cycles VOID" if result.get(
        'void cycles') else ''
    if result['runs']:
        times = result['resets from outside']
        void += f", {len(times)} RUN reset(s) from outside{' at ' if times else ''}{' '.join(times)}"
        if result['boards beside']:
            others = result['resets from outside beside']
            void += (f", {len(others)} on the boards beside it ({', '.join(result['boards beside'])})"
                     f"{': ' if others else ''}{', '.join(others)}")
    lines = [f"VERDICT: {result['verdict']}  ({result.get('target', '?')}, {result.get('hours', 0)} h, "
             f"{result['runs']} suite runs{void})"]
    if result['runs'] == 0:
        return '\n'.join(lines + [f"  {result.get('note', '')}"])
    lines.append(f"  cycles: {result['cycles']}, clean {result['cycles clean']}, with a reset from outside inside a "
                 f"run {result['cycles with a reset from outside inside a run']}, with a failure that stands "
                 f"{result['cycles with a failure that stands']}, void {len(result['void cycles'])}"
                 f"{' (too many, or two in a row)' if result['void cycles are too many'] else ''}")
    lines.append(f"  boots: {result['boots planned']} planned, {len(result['resets from outside'])} from outside "
                 f"({result['resets from outside between runs']} of them between runs), "
                 f"{len(result['boots of its own'])} of its own")
    lines.append(f"  device log: {result['device log lines']} lines in the soak, "
                 f"{len(result['device log reports'])} report(s), {result['holes in the device log']} hole(s); "
                 f"the printer: "
                 f"{len(result['printer lost the image'])} line(s) that say it lost the image, "
                 f"{result['probe reads that failed']} probe read(s) that failed")
    lines.append('  times: UTC, when the PC received the line (up to 4.2 s behind the event in the recorded cases); a '
                 f'run within {DISTURBED_SECONDS:.0f} s of a reset of another board is disturbed')
    lines.append(f"  kernel log: {result['kernel log']}")
    if result['soak.py holds nothing else against it']:
        lines.append(f'  {EXCUSED}')
    for title in ('cycles the board did not answer', 'throughput that fell over the soak',
                  'failed runs that stand', 'failed runs that are void', 'malfunction counters moved',
                  'malfunction counters moved in a disturbed run', 'disturbed runs that passed all the same',
                  'the kernel log beside the runs above',
                  'fault runs whose counters were not judged', 'suites whose counters went unread too often',
                  'suites without a run that counts', 'runs whose counters were not read', 'void cycles',
                  'restarts without a boot line', 'lines of results.jsonl that are no record',
                  'runs this image cannot run whole', 'boots of its own', 'device log reports',
                  'printer lost the image'):
        # The first few say what kind of thing it is; a soak that lost its image has dozens of the same.
        for entry in result[title][:6]:
            lines.append(f'  {title}: {entry}')
        if len(result[title]) > 6:
            lines.append(f'  {title}: ... and {len(result[title]) - 6} more')
    return '\n'.join(lines)


EXIT = {'PASS': 0, 'FAIL': 1, 'INCONCLUSIVE': 2}


def said_by_the_mixed_load(**wrong):
    """The record soak.py makes of net_soak.py against a board that does this wrong."""
    import net_soak_self_test
    return soak.parse_output('mixed', '\n'.join(net_soak_self_test.run_against(**wrong)[2]))['tests']


def self_test():
    failures = []

    def expect(what, got, wanted):
        if got != wanted:
            failures.append(f'{what}: {got!r}, expected {wanted!r}')

    def at(seconds):
        """A log time stamp, `seconds` after the soak's start."""
        when = datetime.datetime(
            2026, 1, 2, 3, 0, 0, tzinfo=UTC) + datetime.timedelta(seconds=seconds)
        return when.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'

    base = datetime.datetime(2026, 1, 2, 3, 0, 0, tzinfo=UTC).timestamp()

    def soak(runs, device, printer, earlier_file='', beside=(), kernel=''):
        """A soak directory in a build tree of its own; returns the judgement. Beside it: (target, its run's start and
        duration, its device log, its printer's log)."""
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root) / 'build' / 'soak' / \
                '20260102_030000_some_target'
            logs = Path(root) / 'build' / 'rtt_log' / 'some_target'
            directory.mkdir(parents=True)
            logs.mkdir(parents=True)
            (directory / 'results.jsonl').write_text(''.join(
                (run if isinstance(run, str) else json.dumps(run)) + '\n' for run in runs))
            if device is not None:
                (logs / 'b.rttlog').write_text(device)
            if earlier_file:
                (logs / 'a.rttlog').write_text(earlier_file)
            (logs / 'b.status.log').write_text(printer)
            for target, begins, duration, board_said, printer_said in beside:
                other = directory.parent / f'20260102_030010_{target}'
                other.mkdir()
                (other / 'results.jsonl').write_text(json.dumps(run(0,
                                                                    'test', begins, duration, True)) + '\n')
                logs = Path(root) / 'build' / 'rtt_log' / target
                logs.mkdir()
                (logs / 'c.rttlog').write_text(board_said)
                (logs / 'c.status.log').write_text(printer_said)
            (Path(root) / 'kernel').write_text(kernel)
            return judge_directory(directory, kernel_log=read_kernel_log(Path(root) / 'kernel') if kernel else None)

    def run(cycle, suite, start, duration, ok, detail='', rc=None, counters=None, injects=False, cases=None):
        tests = [] if ok else [
            {'name': 'case', 'verdict': 'SKIP' if rc == 3 else 'FAIL', 'detail': detail}]
        return {'kind': 'run', 'cycle': cycle, 'suite': suite, 't_start': base + start, 'duration': duration,
                'ok': ok, 'rc': rc if rc is not None else (0 if ok else 1), 'tests': tests,
                'counters': counters or {}, 'counters_read': True, 'injects_faults': injects, 'fault_cases': cases}

    def boot(seconds, cause, guard):
        return (f'{at(seconds)},0,"B.hpp",1,"f",info,1ns,"boot guard: {guard} (boot 1, 0 failure(s) in all)","m"\n'
                f'{at(seconds)},0,"B.hpp",2,"f",info,1ns,"Reset cause: {cause}, sources: x","m"\n')

    def beats(*spans):
        """The board's heartbeat in the given spans of seconds (one line in five seconds is enough for the judge)."""
        return ''.join(f'{at(second)},0,"T.hpp",1,"f",info,1ns,"vbus: true","m"\n'
                       for since, until in spans for second in range(since, until, 5))

    quiet = beats((0, 700))
    three = [run(1, 'test', 0, 60, True), run(1, 'scenarios',
                                              60, 100, True), run(2, 'test', 200, 60, True)]

    clean = soak(three, quiet + boot(90, 'watchdogTimer', 'planned'), '')
    expect('a clean soak', clean['verdict'], 'PASS')
    expect('a clean soak: planned boots', clean['boots planned'], 1)
    expect('a clean soak: clean cycles', clean['cycles clean'], 2)

    # A failed run with the reset pin inside it is void; the same failure with nothing inside stands.
    failed = [run(1, 'test', 0, 60, True), run(1, 'scenarios', 60, 100, False, 'stopped sending'),
              run(2, 'test', 200, 60, True), run(2, 'scenarios', 260, 100, True)]
    void = soak(failed, quiet + boot(100, 'runLow', 'fresh'),
                f'{at(99)} [tool error] caught JLINK_ReadMemHW: 1\n')
    expect('a failed run with a reset from outside inside, one void cycle of two: verdict',
           void['verdict'], 'INCONCLUSIVE')
    alone = soak(failed[:3], quiet + boot(100, 'runLow', 'fresh'), '')
    expect('... and no other run of its suite', (alone['verdict'], alone['suites without a run that counts']),
           ('INCONCLUSIVE', ['scenarios']))
    expect('... is void', len(void['failed runs that are void']), 1)
    expect('... does not stand', len(void['failed runs that stand']), 0)
    expect('... its cycle is not clean', void['cycles clean'], 1)
    expect('... the probe read that failed is counted',
           void['probe reads that failed'], 1)
    stands = soak(failed, quiet + boot(170, 'runLow', 'fresh'), '')
    expect('a failed run with the reset AFTER it: verdict',
           stands['verdict'], 'FAIL')
    expect('... stands', len(stands['failed runs that stand']), 1)
    expect('... the reset is between runs',
           stands['resets from outside between runs'], 1)
    expect('a failed run and no reset at all', soak(
        failed, quiet, '')['verdict'], 'FAIL')

    # By the time of the line, not by the file: a reset before the soak, in a file the soak's printer session
    # did not write, and one after its last run.
    early = soak(failed, quiet + boot(-30, 'runLow', 'fresh') + boot(400, 'runLow', 'fresh'), '',
                 earlier_file=boot(-600, 'runLow', 'fresh'))
    expect('resets before the first run and after the last are not the soak\'s',
           early['resets from outside'], [])
    expect('... and void nothing', early['verdict'], 'FAIL')

    # A boot nobody asked for is the firmware's: a watchdog that was not announced, a fault's reset.
    own = soak(three, quiet + boot(90, 'watchdogTimer', 'neutral'), '')
    expect('a watchdog boot that was not planned', own['verdict'], 'FAIL')
    expect('... is a boot of its own', len(own['boots of its own']), 1)

    # A report in the device log fails a soak whose runs all passed.
    ub = soak(three, quiet +
              f'{at(70)},0,"X.hpp",1,"f",crit,1ns,"UB: signed overflow","m"\n', '')
    expect('a sanitizer report', ub['verdict'], 'FAIL')
    expect('... is listed', len(ub['device log reports']), 1)

    # Holes in the record.
    expect('a run whose record is half written', soak(
        [*three, json.dumps(failed[1])[:90]], quiet, '')['verdict'], 'INCONCLUSIVE')
    expect('no device log for the soak', soak(
        three, None, '')['verdict'], 'INCONCLUSIVE')
    waiting = '[status] waiting for the RTT control block: the target runs something else'
    lost = soak(three, quiet, f'{at(50)} {waiting}\n')
    expect('the printer lost the image', lost['verdict'], 'INCONCLUSIVE')
    lost_and_failed = soak(
        failed, quiet, f'{at(100)} [error] no answer: resetting it through its reset line\n')
    expect('a failed run with the printer\'s reset inside is void',
           len(lost_and_failed['failed runs that are void']), 1)
    expect('... and the soak inconclusive',
           lost_and_failed['verdict'], 'INCONCLUSIVE')
    expect('no run at all', soak([], quiet, '')['verdict'], 'INCONCLUSIVE')
    gap = soak(three, beats((0, 100), (170, 270)), '')
    expect('a quarter of a minute or more without a line of the device log',
           gap['verdict'], 'INCONCLUSIVE')
    expect('... is named', [text.split(':', 4)[3]
           for text in gap['void cycles']], ['35Z 75 s without a line'])
    expect('a log that ends in the middle of the soak', soak(
        three, beats((0, 190)), '')['verdict'], 'INCONCLUSIVE')
    expect('... or a quarter of a minute before its end', soak(
        three, beats((0, 250)), '')['verdict'], 'INCONCLUSIVE')
    expect('... or begins there', soak(three, beats(
        (70, 270)), '')['verdict'], 'INCONCLUSIVE')
    expect('two lines nine seconds apart are no hole', soak(
        three, beats((0, 101), (109, 270)), '')['verdict'], 'PASS')
    expect('... twenty are', soak(three, beats(
        (0, 101), (120, 270)), '')['verdict'], 'INCONCLUSIVE')
    for text in ('[error] the probe kept nothing for this printer over the lost connection: what it had read of the '
                 'log and this printer did not have yet is lost', '[error] RTT host overflow, log data lost (1 event)',
                 '[error] 12 bytes of the log lost at the probe: a memory access failed behind it',
                 '[error] writing b.rttlog again: 3 rows lost while it failed',
                 'channel 0: the target dropped 7 log records before 12.5 s (ring full)',
                 'channel 0 corrupted data removed 9 bytes', '[error] the target does NOT run some_target (build 1)'):
        said = soak(three, quiet, f'{at(50)} {text}\n')
        expect(f'the printer: {text[:40]}', (said['verdict'], len(
            said['void cycles'])), ('INCONCLUSIVE', 1))
        expect('... and a failed run stays one', soak(
            failed, quiet, f'{at(100)} {text}\n')['verdict'], 'FAIL')
    expect('a probe that lost its target for a moment', soak(
        three, quiet, f'{at(50)} the probe has lost the target\n')['verdict'], 'PASS')
    expect('the device: records lost', soak(three, quiet + f'{at(50)},0,"R.hpp",1,"f",warn,1ns,'
           '"4 log records lost on this channel","m"\n', '')['verdict'], 'INCONCLUSIVE')
    # A hole or a reset from outside voids its cycle, not the soak: two of twenty-five, never two in a row. A cycle here
    # is 100 s, from 100 x N.
    said = []
    shown = []

    def holed(*spans, count=25, **bad):
        fails = bad.get('fails', [bad.get('failed', (None, None))])
        unclean = {bad.get('unread'), *(cycle for cycle, _ in fails)}
        log = beats(*zip([0, *(until for _, until in spans)],
                    [*(since + 1 for since, _ in spans), 100 * count]))
        result = soak([run(cycle, suite, 100 * cycle + at, 40, (cycle, suite) not in fails)
                       for cycle in range(count) for at, suite in ((0, 'test'), (50, 'mixed'))
                       if suite == 'test' or cycle in bad.get('mixed', range(count))]
                      + [{'kind': 'cycle', 'cycle': cycle, 'ok': cycle not in unclean}
                          for cycle in range(count)],
                      log + bad.get('log', ''), '', beside=bad.get('beside', ()), kernel=bad.get('kernel', ''))
        shown[:] = render(result).splitlines()
        said[:] = [render(result).splitlines()[0].partition('suite runs, ')[2], result['cycles clean'],
                   EXCUSED in render(result)]
        return result['verdict'], [int(text.split(':')[0].split()[1]) for text in result['void cycles']]

    expect('a hole in one cycle of twenty-five',
           holed((120, 140)), ('PASS', [1]))
    expect('... in two', holed((120, 140), (1220, 1240)), ('PASS', [1, 12]))
    expect("... said in the verdict's line, which soak_all.py passes on, and not clean", said,
           ['2 of 25 cycles VOID, 0 RUN reset(s) from outside)', 23, False])
    expect('... twice in the same', holed(
        (105, 120), (150, 165), (1220, 1240)), ('PASS', [1, 12]))
    expect('... in three', holed((120, 140), (1220, 1240),
           (2020, 2040)), ('INCONCLUSIVE', [1, 12, 20]))
    expect('... in two in a row', holed(
        (120, 140), (220, 240)), ('INCONCLUSIVE', [1, 2]))
    expect('... across the border of two', holed(
        (190, 210)), ('INCONCLUSIVE', [1, 2]))
    expect('... between the last suite and the next cycle: the one before',
           holed((180, 195)), ('PASS', [1]))
    expect('one of thirteen', holed((120, 140), count=13), ('PASS', [1]))
    expect('... of twelve', holed((120, 140), count=12), ('INCONCLUSIVE', [1]))
    expect('a failed run in a void cycle', holed(
        (120, 140), failed=(1, 'mixed'))[0], 'FAIL')
    expect('a suite that ran in a void cycle only', holed(
        (120, 140), mixed=(1,))[0], 'INCONCLUSIVE')
    expect('... and in another', holed((120, 140), mixed=(1, 2))[0], 'PASS')

    def pin(*seconds, cause='runLow'):
        return ''.join(boot(second, cause, 'fresh') for second in seconds)

    expect('a RUN reset in one cycle of twenty-five',
           holed(log=pin(120)), ('PASS', [1]))
    expect("... its time in the verdict's line", said,
           ['1 of 25 cycles VOID, 1 RUN reset(s) from outside at 03:02:00Z)', 24, True])
    expect('... between two suites', holed(log=pin(145)), ('PASS', [1]))
    expect('... in two', holed(log=pin(120, 1220)), ('PASS', [1, 12]))
    expect('... three times in the same', holed(
        log=pin(110, 120, 160)), ('PASS', [1]))
    expect('... each with its time', said[0].count('Z'), 3)
    expect('... in three', holed(log=pin(120, 1220, 2020)),
           ('INCONCLUSIVE', [1, 12, 20]))
    expect('... named all the same', said[0].count('Z'), 3)
    expect('... in two in a row', holed(
        log=pin(120, 220)), ('INCONCLUSIVE', [1, 2]))
    expect('... in two, and a hole in a third', holed(
        (2020, 2040), log=pin(120, 1220)), ('INCONCLUSIVE', [1, 12, 20]))
    expect('... in one, and a hole in the next', holed(
        (220, 240), log=pin(120)), ('INCONCLUSIVE', [1, 2]))
    expect('a failed run with it inside', holed(
        failed=(1, 'mixed'), log=pin(160)), ('PASS', [1]))
    expect('... which is all that soak.py has', said[2], True)
    expect('... and another cycle that was not clean', (holed(
        failed=(1, 'mixed'), unread=5, log=pin(160))[0], said[2]), ('PASS', False))
    expect('a failed run beside it in the same cycle',
           holed(failed=(1, 'test'), log=pin(160))[0], 'FAIL')
    expect('... its time is said there too',
           '1 RUN reset(s) from outside at 03:02:40Z' in said[0], True)
    for cause in ('coreReset', 'por', 'bor', 'glitchDetect', 'watchdogForce', 'unknown'):
        expect(f'a reset for another cause: {cause}', holed(
            log=pin(120, cause=cause)), ('FAIL', []))

    # A board beside it that was reset from outside: this one's log says nothing.
    def others(*seconds, target='sanitize', cause='runLow', begins=0, duration=2500, printer='',
               alive=beats((0, 2500))):
        return [(target, begins, duration, alive + pin(*seconds, cause=cause), printer)]

    expect('a board beside it that nothing reset',
           holed(beside=others()), ('PASS', []))
    expect("... is in the verdict's line", said[0],
           '0 RUN reset(s) from outside, 0 on the boards beside it (w5500))')
    # Where nothing failed and nothing moved its reset voids nothing, however often: it is said.
    expect('a RUN reset of the board beside it, and all passed',
           holed(beside=others(120)), ('PASS', []))
    expect("... board and time in the verdict's line, every cycle clean", said,
           ['0 RUN reset(s) from outside, 1 on the boards beside it (w5500): w5500 03:02:00Z)', 25, False])
    expect('... and the run', [line for line in shown if 'passed all the same' in line],
           ['  disturbed runs that passed all the same: cycle 1 test at 03:01:40Z [disturbed from outside: w5500 was '
            'reset at 03:02:00Z]'])
    expect('... and the width, and whose times', [line for line in shown if line.startswith('  times: ')],
           ['  times: UTC, when the PC received the line (up to 4.2 s behind the event in the recorded cases); a run '
            'within 5 s of a reset of another board is disturbed'])
    expect('... in five cycles, two in a row', holed(
        beside=others(120, 220, 720, 1220, 2020)), ('PASS', []))
    expect('... in the only run of a suite', holed(
        beside=others(170), mixed=(1,)), ('PASS', []))
    expect('its own reset voids where all passed', holed(
        log=pin(120), beside=others(720)), ('PASS', [1]))
    expect('... of two boards at once', holed(beside=others(
        120) + others(121, target='wifi_sanitize')), ('PASS', []))
    expect('... both named', said[0].partition('beside it ')[
           2], '(w5500, wifi): w5500 03:02:00Z, wifi 03:02:01Z)')
    # What failed in a disturbed run is said and voids its cycle; the same without a disturbance fails the soak.
    bad = {'failed': (1, 'mixed')}
    expect('a failed run, the board beside it reset inside',
           holed(beside=others(170), **bad), ('PASS', [1]))
    expect("... in the verdict's line, and all that soak.py has", said,
           ['1 of 25 cycles VOID, 0 RUN reset(s) from outside, 1 on the boards beside it (w5500): w5500 03:02:50Z)',
            24, True])
    named = 'cycle 1 mixed at 03:02:30Z'
    why = 'disturbed from outside: w5500 was reset at 03:02:50Z'
    expect('... is named with board and time', [line for line in shown if 'void' in line.split(':')[0]],
           [f'  failed runs that are void: {named} - case:  [{why}]',
            f'  void cycles: cycle 1: 03:02:30Z mixed: {why}'])
    # 150 s to 190 s it ran.
    for second, verdict in ((143, 'FAIL'), (144, 'FAIL'), (145.5, 'PASS'), (194.5, 'PASS'), (196, 'FAIL'),
                            (197, 'FAIL')):
        expect(f'... reset at {second} s, 5 s count and 6 s do not', holed(
            beside=others(second), **bad)[0], verdict)
    expect('... at the end of the cycle before: its own cycle is void, not that one', holed(
        beside=others(196), failed=(2, 'test')), ('PASS', [2]))
    expect('a failed run in the next cycle', holed(
        beside=others(170), failed=(2, 'mixed'))[0], 'FAIL')
    expect('a second one that nothing disturbed', holed(
        beside=others(170), fails=[(1, 'mixed'), (9, 'mixed')])[0], 'FAIL')
    expect('... that something did', holed(
        beside=others(170, 970), fails=[(1, 'mixed'), (9, 'mixed')]), ('PASS', [1, 9]))
    expect('... and a third', holed(beside=others(170, 970, 1770), fails=[(1, 'mixed'), (9, 'mixed'), (17, 'mixed')]),
           ('INCONCLUSIVE', [1, 9, 17]))
    expect('... or two in a row', holed(
        beside=others(170, 270), fails=[(1, 'mixed'), (2, 'mixed')]), ('INCONCLUSIVE', [1, 2]))
    expect('... one, with a hole and a reset of its own', holed(
        (2020, 2040), log=pin(1220), beside=others(170), **bad), ('INCONCLUSIVE', [1, 12, 20]))
    expect('a failed run, disturbed, the only one of its suite', holed(
        beside=others(170), mixed=(1,), **bad)[0], 'INCONCLUSIVE')
    for cause in ('coreReset', 'por', 'watchdogTimer'):
        expect(f'the board beside it, reset for another cause: {cause}', holed(
            beside=others(170, cause=cause), **bad)[0], 'FAIL')
    through = f'{at(169.8)} [tool] {RESET_LINE}\n'
    expect("... by its printer's reset line", holed(
        beside=others(170, printer=through), **bad)[0], 'FAIL')
    expect('... and from outside later', holed(beside=others(
        170, 180, printer=through), **bad), ('PASS', [1]))
    expect('... and from outside just before', holed(
        beside=others(169, printer=through), **bad), ('PASS', [1]))
    expect('a board that soaked at another time', holed(
        beside=others(170, begins=-900, duration=600), **bad)[0], 'FAIL')
    expect('... is not beside it', said[0], '0 RUN reset(s) from outside)')
    expect('a board beside it without a log',
           holed(beside=others(alive=''))[0], 'PASS')
    expect('... is said', '(w5500: NO LOG)' in said[0], True)
    expect('a boot of its own in a disturbed run', holed(
        beside=others(120), log=pin(121, cause='watchdogTimer'))[0], 'FAIL')
    expect('a report in a disturbed run', holed(
        beside=others(120), log=f'{at(121)},0,"X.hpp",1,"f",crit,1ns,"UB: signed overflow","m"\n')[0], 'FAIL')
    # A counter that moved in a run that passed, 60 s long from 100 x N: read 3 s behind it in the second row.
    moving = [run(cycle, 'mixed', 100 * cycle, 60, True, counters={
        'drv.rx_pointer_resets': 2} if cycle in (1, 9) else {}) for cycle in range(25)]
    log = beats((0, 2500))
    for seconds, verdict, late in (((120,), 'FAIL', 0), ((120, 920), 'PASS', 0), ((120, 966), 'FAIL', 0),
                                   ((120, 894), 'FAIL', 0), ((120, 964), 'PASS', 0), ((120, 966), 'PASS', 3)):
        went = soak([{**one, 'seconds': 60.0 + late}
                    for one in moving], log, '', beside=others(*seconds))
        expect(f'a counter that moved in cycles 1 and 9, reset at {seconds}, read {late} s behind',
               (went['verdict'], len(went['void cycles'])), (verdict, 2 if verdict == 'PASS' else 1))
    expect('... is said with the disturbance', soak(moving, log, '', beside=others(120, 920))[
        'malfunction counters moved in a disturbed run'],
        [f'cycle {cycle} mixed at {when}Z: drv.rx_pointer_resets +2 [disturbed from outside: w5500 was reset at '
            f'{reset}Z]' for cycle, when, reset in ((1, '03:01:40', '03:02:00'), (9, '03:15:00', '03:15:20'))])

    # The mixed load judges each connection by itself: what a reset breaks is the reset's, and the same without one is
    # not. Its own words, 40 s from 100 x N; cycle 1 is the bad one.
    for what, wrong, line in (('a restart', {'restarts': 16}, 'reconnects: 2 connection(s) broke'),
                              ('an upload that broke', {'breaks': {
                               'upload': 16}}, 'reconnects: 1 connection(s) broke'),
                              ('one that stood', {'stands': {
                               2: (16, 20)}}, 'standstill: an upload stood for'),
                              ('datagrams lost', {'loses': 15}, 'udp-loss: loss 6.6')):
        tests = said_by_the_mixed_load(**wrong)
        timed = 'FAIL' if 'loses' not in wrong else 'PASS'
        mixed = [{**run(cycle, 'mixed', 100 * cycle, 40, cycle != 1), **({'tests': tests} if cycle == 1 else {})}
                 for cycle in range(25)]
        for when, verdict, extra in (
                ('no reset', 'FAIL', {}), ('a RUN reset inside',
                                           'PASS', {'log': pin(118)}),
                ('... 20 s before the run', 'FAIL', {'log': pin(80)}),
                ('... of the board beside it',
                 'PASS', {'beside': others(118)}),
                ('... 5 s before the run', 'PASS', {'beside': others(95.5)}),
                ('... 6 s', 'FAIL', {'beside': others(94)}),
                # Its boot line can come 5 s behind what it did, no more; what was lost of UDP has no time.
                ('a RUN reset 4 s behind it', 'PASS', {'log': pin(120)}),
                ('... 14 s', timed, {'log': pin(130)}),
                ('the board beside it, 4 s behind it',
                 'PASS', {'beside': others(120)}),
                ('... 14 s', timed, {'beside': others(130)}),
                ('a reset of its own', 'FAIL', {'log': pin(118, cause='watchdogTimer')})):
            result = soak(mixed, log + extra.get('log', ''),
                          '', beside=extra.get('beside', ()))
            stands, void = result['failed runs that stand'], result['failed runs that are void']
            named = void if verdict == 'PASS' else stands
            expect(f'the mixed load, {what}, {when}', (result['verdict'], len(stands) + len(void), [
                line in text for text in named]), (verdict, 1, [True]))

    # The kernel log, as recorded 2026-12-23 10:45:31 (its times moved into this soak): said, never judged.
    kernel = ('2026-01-02T04:02:51.395151+01:00 pc kernel: usb 1-1: USB disconnect, device number 77\n'
              '2026-01-02T04:02:51.449356+01:00 pc kernel: igb 0000:06:00.1 enp6s0f1: igb: enp6s0f1 NIC Link is Down\n'
              '2026-01-02T04:02:51.666097+01:00 pc kernel: usb 1-1: new full-speed USB device number 103\n'
              '2026-01-02T04:02:53.030084+01:00 pc kernel: igb 0000:06:00.1 enp6s0f1: igb: enp6s0f1 NIC Link is Up\n')
    ran = '  the kernel log beside the runs above: cycle 1 mixed at 03:02:30Z: '
    beside_run = f'{ran}03:02:51Z USB 1-1 gone + enp6s0f1 link down'
    expect('the kernel log behind a failed run',
           holed(kernel=kernel, **bad)[0], 'FAIL')
    expect('... is said beside it', [line for line in shown if 'kernel log' in line],
           ['  kernel log: 2 USB disconnects and links down, lines from 03:02:51Z to 03:02:53Z', beside_run])
    expect('... beside a disturbed one', (holed(kernel=kernel, beside=others(170), **bad)[0], beside_run in shown),
           ('PASS', True))
    expect('... and voids nothing', holed(kernel=kernel), ('PASS', []))
    expect('a soak without one passes and says so',
           (holed()[0], '  kernel log: none given' in shown), ('PASS', True))
    # As recorded 2026-12-22 22:13:13: the hub in front of two boards and both T1S sticks went as a whole. One event.
    hub = ''.join(f'2026-01-02T04:02:{second}+01:00 pc kernel: {text}\n' for second, text in (
        ('43.004059', 'usb 1-5.1.3.1: USB disconnect, device number 51'),
        ('50.892084', 'usb 1-5: USB disconnect, device number 2'),
        ('50.892392', 'usb 1-5.1: USB disconnect, device number 5'),
        ('50.894077', 'usb 1-5.1.2: USB disconnect, device number 36'),
        ('50.897055', 'usb 1-5.2: USB disconnect, device number 27'),
        ('50.899054', 'smsc95xx 1-5.2:1.0 enp0s20f0u5u2: Link is Down'),
        ('51.063066', 'usb 2-5: USB disconnect, device number 2'),
        ('56.179058', 'igb 0000:06:00.0 enp6s0f0: igb: enp6s0f0 NIC Link is Down')))
    holed(kernel=hub, **bad)
    expect('a hub that went with all behind it is one', [line for line in shown if line.startswith(ran)],
           [f'{ran}03:02:43Z USB 1-5.1.3.1 gone, 03:02:50Z PC port 1-5: 5 at once (USB 1-5 gone ...) + USB 2-5 gone, '
            '03:02:56Z enp6s0f0 link down'])
    for text in ('', 'Dec 23 10:45:31 pc kernel: usb 1-1: USB disconnect, device number 77\n',
                 '2026-01-02T04:02:51 pc kernel: usb 1-1: USB disconnect, device number 77\n'):
        try:
            soak(three, quiet, '', kernel=text or '\n')
            expect(
                f'a kernel log without times and their zone: {text!r}', 'read', 'refused')
        except argparse.ArgumentTypeError:
            pass

    def clocked(seconds, clock):
        return f'{at(seconds)},0,"T.hpp",1,"f",info,{clock}000000000ns,"vbus: true","m"\n'

    swallowed = clocked(110, 500) + clocked(150, 3)
    expect('a hole that swallowed a restart', holed(
        (120, 140), log=swallowed)[0], 'INCONCLUSIVE')
    expect('... and one whose boot line is there', holed(
        (120, 140), log=swallowed + boot(149, 'watchdogTimer', 'planned'))[0], 'PASS')
    expect('... and none', holed((120, 140), log=clocked(
        110, 500) + clocked(150, 540))[0], 'PASS')

    booted = [run(1, 'test', 0, 60, True), {
        **run(1, 'services', 60, 60, True), 'restarted': True, 'seconds': 64.0}]
    expect('a restart without its boot line', soak(
        booted, quiet, '')['verdict'], 'INCONCLUSIVE')
    expect('... and one with it, between the suite\'s end and the reading of the counters', soak(
        booted, quiet + boot(123, 'watchdogTimer', 'planned'), '')['verdict'], 'PASS')

    before = soak(three, quiet, f'{at(-300)} {waiting}\n')
    expect('a printer line from before the soak is not the soak\'s',
           before['verdict'], 'PASS')

    # A suite the image cannot run whole (exit status 3 in every run of it) costs coverage, not the verdict ...
    image = [run(1, 'test', 0, 60, True), run(1, 'dhcp', 60, 1, False, 'dhcpd not compiled in', rc=3),
             run(2, 'test', 200, 60, True), run(2, 'dhcp', 260, 1, False, 'dhcpd not compiled in', rc=3)]
    cannot = soak(image, quiet, '')
    expect('a suite incomplete in every run: verdict',
           cannot['verdict'], 'PASS')
    expect('... is listed as the image\'s', len(
        cannot['runs this image cannot run whole']), 2)
    expect('... and is no failed run', cannot['failed runs'], 0)
    # ... but one that ran whole in another cycle did not skip for the image's sake.
    flapping = [run(1, 'faults', 0, 60, False, 'device not answering', rc=3), run(
        2, 'faults', 200, 60, True)]
    changed = soak(flapping, quiet, '')
    expect('a suite incomplete in one cycle and whole in the next: verdict',
           changed['verdict'], 'FAIL')
    expect('... its incomplete run stands', len(
        changed['failed runs that stand']), 1)

    # A malfunction counter that moved is a finding; one a reset set back is not, nor one the injected fault moved.
    injected = {'case': 'rx_stall', 'arm': 'rx_stall 1',
                'counter': 'drv.rx_stalls', 'delta': {'drv.rx_stalls': 1}}
    counted = [run(1, 'mixed', 0, 60, True, counters={'drv.rx_pointer_resets': 2}),
               run(1, 'services', 60, 60, True, counters={
                   'drv.rx_pointer_resets': -2}),
               run(1, 'faults', 120, 60, True, injects=True, cases=[injected])]
    went = soak(counted, quiet, '')
    expect('a malfunction counter that moved: verdict',
           went['verdict'], 'FAIL')
    expect('... listed once (the one that went up, not the injected one)',
           len(went['malfunction counters moved']), 1)
    halted = soak([{**run(1, 'mixed', 0, 60, True, counters={'board.dma_bus_errors': 1}),
                    'bus_errors': {'board.dma_bus_errors': [2, 3]}}], quiet, '')
    expect('a DMA bus error, with what the counter read before and after',
           (halted['verdict'], [text.split(': ')[1]
            for text in halted['malfunction counters moved']]),
           ('FAIL', ['board.dma_bus_errors +1 (2 -> 3)']))
    reset_inside = soak(counted, quiet + boot(30, 'runLow', 'fresh'), '')
    expect('the same with a reset from outside inside that run says nothing',
           len(reset_inside['malfunction counters moved']), 0)
    late = [run(1, 'services', 0, 60, True), {
        **counted[0], 't_start': base + 60, 'seconds': 63.0, 'restarted': True}]
    expect('... nor with one behind the suite and before its counters were read', [
        len(soak(late, quiet + boot(second, 'runLow', 'fresh'), '')
            ['malfunction counters moved'])
        for second in (122.5, 125)], [0, 1])
    expect('a suite that passed with a reset from outside in its only run is not proven', soak(
        three, quiet + boot(100, 'runLow', 'fresh'), '')['suites without a run that counts'], ['scenarios'])
    faults = soak(
        [run(1, 'faults', 0, 60, True, injects=True, cases=[injected])], quiet, '')
    expect('a fault suite that moved what it injects',
           faults['verdict'], 'PASS')
    stray = {**injected, 'delta': {'drv.rx_stalls': 1,
                                   'net.frames_dropped_checksum': 2}}
    beside = soak(
        [run(1, 'faults', 0, 60, True, injects=True, cases=[stray])], quiet, '')
    expect('... and a counter the fault does not explain',
           beside['verdict'], 'FAIL')
    expect('... named with its case', [text.split(': ')[1] for text in beside['malfunction counters moved']],
           ['net.frames_dropped_checksum (fault rx_stall) +2'])
    for none in (None, []):
        blind = soak([run(1, 'faults', 0, 60, True,
                     injects=True, cases=none)], quiet, '')
        expect(f'a fault run whose cases left no counters ({none})',
               blind['verdict'], 'INCONCLUSIVE')

    # What no single run says: a board that stopped answering, a throughput that fell, counters nobody could read.
    gone = {'kind': 'cycle', 'cycle': 3, 'ok': False,
            'duration': 0.0, 'reason': 'device unreachable'}
    expect('a board that stopped answering',
           soak([*three, gone], quiet, '')['verdict'], 'FAIL')

    def speeds(*mbit):
        return [{**run(cycle, 'speed-upload', 20 * cycle, 10, True), 'metrics': {'speed-upload/upload.mbit': value}}
                for cycle, value in enumerate(mbit)]

    expect('a throughput that fell', soak(
        speeds(10, 10, 10, 3, 3, 3), quiet, '')['verdict'], 'FAIL')
    expect('... and one that holds', soak(
        speeds(10, 10, 10, 9.5, 9.5, 9.5), quiet, '')['verdict'], 'PASS')

    def missed(unread, count, suite='mixed'):
        """The verdict of `count` runs of a suite whose first `unread` left no counters, and how many it names."""
        result = soak([{**run(cycle, suite, 20 * cycle, 10, True), 'counters_read': cycle >= unread}
                       for cycle in range(count)], quiet, '')
        return result['verdict'], len(result['runs whose counters were not read'])

    expect('counters unread in every run', missed(3, 3), ('INCONCLUSIVE', 3))
    expect('... in one of two', missed(1, 2), ('INCONCLUSIVE', 1))
    expect('... in two of twenty-five', missed(2, 25), ('PASS', 2))
    expect('... in three of them', missed(3, 25), ('INCONCLUSIVE', 3))

    for line in failures:
        print(f'soak_judge: {line}')
    print(f'soak_judge: {"FAILED" if failures else "ok"} (self-test)')
    return 1 if failures else 0


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('directory', nargs='?',
                        help='the soak directory (build/soak/<stamp>_<target>)')
    parser.add_argument(
        '--build', help='the build tree (default: two directories above the soak directory)')
    parser.add_argument(
        '--target', help='the image (default: from the directory name)')
    parser.add_argument('--kernel-log', metavar='FILE', type=read_kernel_log,
                        help='journalctl -k -o short-iso-precise, saved: said beside the runs, never judged')
    parser.add_argument('--json', action='store_true',
                        help='the judgement as JSON')
    parser.add_argument('--self-test', action='store_true',
                        help='check this script against made-up soaks')
    options = parser.parse_args()
    if options.self_test:
        return self_test()
    if not options.directory:
        parser.error('a soak directory, or --self-test')
    result = judge_directory(
        options.directory, options.build, options.target, options.kernel_log)
    print(json.dumps(result, indent=2) if options.json else render(result))
    return EXIT[result['verdict']]


if __name__ == '__main__':
    sys.exit(main())
