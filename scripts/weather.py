#!/usr/bin/env python3
"""Counters that may move on a clean run, and by how much: the board's weather, written down with a date.

    ./scripts/weather.py judge --backend ch390 --suite robustness --before a.json --after b.json
    ./scripts/weather.py record build/soak/<run> [<run> ...] [--margin 1.5]   # entries measured from soaks
    ./scripts/weather.py self-test                                          # the reading, against made-up records

A counter whose name says that something was dropped or repaired (`watched`: drop, timeout, stall, reset, overflow,
retransmit, refused, evicted, ...) stays 0 on a clean suite run - unless the weather list, `known/weather.txt`, names
it for that board and suite with a bound measured on clean runs. The list is a debt like known/<backend>.txt
(expect.sh): every entry has the day it was measured, a day it expires (at most 90 days after the day of the check)
and a reason; past its day, without a reason or past the horizon it excuses nothing. A line is

    <backend> <suite> <counter> <bound>  measured=YYYY-MM-DD expires=YYYY-MM-DD  # the reason

`backend` is the image's prefix (wired for the W5500 images without one, dual, t1s, wifi, ch390), `suite` a suite of
run_all.sh / soak.py; either may be `*`. The bound is per suite run: a counter that moved by more, or that no entry
names, is a malfunction of that run. A bound is
    N/s    other hosts' frames, which come all the time: N for each second between the two readings of the counters (at
           least ten: they come in bursts), however short the suite
or a sum (`2*half_open+8`) of
    N                                 so many a run
    N*half_open, N*beyond_backlog     N a pass for each connection the robustness suite's half-open case leaves waiting
                                      in that board's listen backlog, or opens beyond it: from the application's traits
                                      (held), as they are. A pass: a soak's run of a suite has two, one an API, that of
                                      run_all.sh one unless it says `--api both` (judge --passes)
    <counter>                         what that counter moved in the same run
Counters are compared within one boot: where a suite reboots the board, what counted since is judged (moved), and in a
soak what `services` wrote down before it.
A fault-injecting suite (faults) is not judged by its whole run: moving counters
is its job. soak.py has net_faults.py write each case's differences and judges those (`judge_faults`): what the
injected fault does not explain (fault_excuses.py) is held to the entries for the suite `faults`, those for
`faults/<case>` in that case alone, and, the cases'
traffic being an echo stream, to the board's own weather under one. There, and in the suites that only read the board's
status (`limits`, soak.py's `stack-load` and `stack-end`), the network's own frames have the mixed load's entries.

soak.py judges every suite run with it (failing_counters), run_all.sh every suite when devcheck.sh gives it
`--weather <backend>`. `record` prints entries from soak records - the largest delta of each watched counter per
backend and suite over the clean runs (not failed, no fault injected, counters read), times the margin - to review
and paste; it measures, it does not decide. With `--changes` only what the list does not have yet or bounds lower.

The exit status of `judge` is 1 when a counter moved that the weather does not cover, 0 otherwise; 2 for bad input.
"""
import argparse
import contextlib
import datetime
import io
import json
import math
import os
import pathlib
import re
import sys
import tempfile

import fault_excuses
from net_robustness import HELD

HERE = pathlib.Path(__file__).resolve().parent
LIST = HERE / 'known' / 'weather.txt'
SOURCES = HERE.parent / 'src'
# Which traits a backend's image is built with, and where they are.
TRAITS = {'wired': ('NetTraitsWired.hpp', 'WiredNetTraits'), 'dual': ('NetTraitsWired.hpp', 'WiredNetTraits'),
          't1s': ('ApplicationConfig.hpp', 'T1sNetTraits'), 'wifi': ('ApplicationConfig.hpp', 'WifiNetTraits'),
          'ch390': ('ApplicationConfig.hpp', 'Ch390NetTraits')}
RECEIVED = 'net.frames_received'    # only ever grows: a fall is a restart
# the shortest time a rate (`N/s`) is held to
RATE_SECONDS = 10.0
HORIZON_DAYS = 90
PASSES = 2                          # of a suite in a soak's run: one with each API
# A counter of `net.` (the stack, Counters.hpp) or `drv.` (the driver's health block) whose name says a drop or a
# repair, and those of the drivers that say a malfunction in other words. What a healthy run moves by design (frames
# sent, segments checked, chunks) does not match, nor do two of the drivers' that also move without a fault: data_path
# (LAN8651, frames its buffer of 2.4 ms had no room for: hundreds in a cycle of the sanitize image, which reads slower
# than the line fills it under a flood; the release image lost one in 81,000) and rx_ready_stale (CH390: once in a clean
# spi_wedge case).
WATCHED = re.compile(
    r'^(net|drv)\.\w*(drop|timeout|stall|reset|reopen|overflow|lost|error|corrupt|refus|retransmit|restart|repeat'
    r'|wedge|invalid|evict|exhaust|discard|fail|reneg|spurious|reject|unanswer|bad|unreach|giveup|abort|challenge'
    r'|dup_ack|duplicate|out_of_order|paws|short|no_chunk|rate_limited|repair|flush|sync_loss)'
    r'|^drv\.(spi_overruns|xcol|link_losses|footer_parity|control_echo|oversize|truncated|malformed|ioctl_id_stale'
    r'|join_retries|fw_download_retries|dhcp_silence_rejoins)$')
# Suites that inject faults on purpose (soak.py: injects_faults).
INJECTING = {'faults'}
# The suites that ask the board for its status and nothing else, and the counters other hosts' frames move meanwhile:
# in every pause between two suites of the radio's soaks, once in 30 s on the T1S and CH390 links. The mixed load's two
# minutes on the same network have their bounds; whatever else moves in such a suite is a malfunction. A fault case
# waits seconds for the board, and has them too; its own traffic is an echo stream, whose weather it has beside them.
READING = {'limits', 'stack-load', 'stack-end'}
OTHER_HOSTS = {'net.frames_dropped_ethertype',
               'net.frames_dropped_not_for_us', 'net.udp_dropped_no_socket'}
LINE = re.compile(
    r'^(\S+)\s+(\S+)\s+(\S+)\s+(\d+(?:\*half_open|\*beyond_backlog)?'
    r'(?:\+(?:\d+(?:\*half_open|\*beyond_backlog)?|\w+\.\w+))*|[\d.]+/s)'
    r'\s+measured=(\S+)\s+expires=(\S+)\s*(?:#\s*(.*))?$')


# The board's own malfunctions (src/services/BoardHealth.hpp): on no healthy board does one move, in no suite, under no
# injected fault. No entry of the list excuses one.
NEVER = re.compile(r'^board\.\w+$')


def counters_of(devices):
    """The names of all counters in a kvasir_devices checkout: the stack's, and those of any driver."""
    net = pathlib.Path(devices) / 'src' / 'kvasir' / 'Net'
    return {('net.' if source.name == 'Counters.hpp' else 'drv.') + name for source in net.rglob('*.hpp')
            for name in re.findall(r'F\{\s*"(\w+)"', source.read_text(errors='replace'))}


def watched(name):
    return bool(WATCHED.match(name))


def bus_errors(deltas):
    """{counter: why} for each counter that never moves (NEVER) and went up."""
    return {name: f'{delta:+d}, and it never moves: nothing excuses it' for name, delta in sorted(deltas.items())
            if delta > 0 and NEVER.match(name)}


def old_and_new(before, after):
    """{counter: [old value, new value]} of the counters that never move (NEVER), where one of the two is not 0."""
    return {name: [before.get(name, 0), count] for name, count in after.items()
            if NEVER.match(name) and (count or before.get(name, 0))} if before and after else {}


def moved(before, after):
    """What the board counted between two snapshots of its counters, those that did not move left out, and whether it
    restarted in between: ({counter: count}, restarted).

    A restart sets every counter back, and the difference of two boots is no count: a suite that reboots the board
    (services) was charged +4 of a counter that stood at 2 before the reboot and at 6 after it. What counted since the
    last boot is, and that is what the second snapshot says; what the suite moved before it rebooted the board is lost.
    A restart shows as a fall of the frames received or of any counter of drops, repairs or bus errors. One where all
    of them have passed their old values already does not show; the difference then says too little."""
    if not before or not after:
        return {}, False
    restarted = any(after.get(name, 0) < count for name, count in before.items()
                    if name == RECEIVED or watched(name) or NEVER.match(name))
    since = {} if restarted else before
    return {name: count - since.get(name, 0) for name, count in after.items() if count != since.get(name, 0)}, restarted


def held(backend, sources=SOURCES):
    """What of the HELD connections of the robustness suite's half-open case finds no place among a board's connections:
    those its listen backlog keeps, `half_open`, and those beyond that, `beyond_backlog`. None where the traits do not
    say.

    The place kept for a client of the service class (kvasir_devices Tcp::alloc) is none for them: there is one where
    the arena promises blocks to connections, the admin port being of that class on every board."""
    file, traits = TRAITS.get(backend, ('', ''))
    try:
        text = (sources / file).read_text() if file else ''
    except OSError:
        return None
    body = re.search(rf'^struct {traits}\b.*?^}};',
                     text, re.M | re.S) if traits else None
    sizes = [re.search(rf'\.{name}\s*=\s*(\d+)', body.group(0))
             for name in ('connections', 'backlog')] if body else []
    if not body or None in sizes:
        return None
    connections, backlog = (int(size.group(1)) for size in sizes)
    kept = 1 if re.search(
        r'\.arenaReservedBlocksPerConn\s*=\s*[1-9]', body.group(0)) else 0
    waiting = max(0, HELD - (connections - kept))
    return {'half_open': min(waiting, backlog), 'beyond_backlog': max(0, waiting - backlog)}


def bound_of(entry, backend, sources=SOURCES, seconds=None, deltas=(), passes=PASSES):
    """An entry's bound on a board, a number, for a run of `passes` passes with `seconds` between the readings, beside
    the `deltas` of the other counters; None where it follows a constant this board's traits do not say, or is a rate
    and nobody knows the time."""
    bound = entry['bound']
    if isinstance(bound, int):
        return bound
    if bound.endswith('/s'):
        return None if seconds is None else int(float(bound[:-2]) * max(seconds, RATE_SECONDS))
    most = 0
    for term in bound.split('+'):
        count, times, constant = term.partition('*')
        if times:
            sizes = held(backend, sources)
            if sizes is None:
                return None
            most += int(count) * sizes[constant] * passes
        else:
            most += int(term) if term.isdigit() else max(0,
                                                         dict(deltas).get(term, 0))
    return most


def day(text):
    try:
        return datetime.date.fromisoformat(text)
    except ValueError:
        return None


def load(path=LIST):
    """The entries of a weather list: dicts with backend, suite, counter, bound, measured, expires, reason, line."""
    entries = []
    for number, raw in enumerate(pathlib.Path(path).read_text().splitlines(), 1):
        text = raw.strip()
        if not text or text.startswith('#'):
            continue
        match = LINE.match(text)
        if not match:
            entries.append({'line': number, 'malformed': text})
            continue
        backend, suite, counter, bound, measured, expires, reason = match.groups()
        entries.append({'line': number, 'backend': backend, 'suite': suite, 'counter': counter,
                        'bound': int(bound) if bound.isdigit() else bound,
                        'measured': day(measured), 'expires': day(expires), 'reason': (reason or '').strip()})
    return entries


def excuses(entry, today):
    """Why an entry excuses nothing, or None when it holds."""
    if 'malformed' in entry:
        return 'not an entry'
    if entry['measured'] is None or entry['expires'] is None:
        return 'NOT A DATE'
    if not entry['reason']:
        return 'NO REASON'
    if entry['expires'] < today:
        return f'EXPIRED {entry["expires"]}'
    if entry['expires'] > today + datetime.timedelta(days=HORIZON_DAYS):
        return f'TOO FAR (expires more than {HORIZON_DAYS} days after {today})'
    return None


def judge(entries, backend, suite, deltas, today=None, sources=SOURCES, seconds=None, passes=PASSES):
    """{counter: why} for each watched counter that went up in one suite run and the weather does not cover;
    `seconds`: between the two readings of the counters, `passes`: how often the suite ran its cases between them."""
    bad = bus_errors(deltas)
    if suite in INJECTING:
        return bad
    return bad | _uncovered(entries, backend, suite, deltas, today, sources, seconds, passes)


def judge_faults(entries, backend, cases, today=None):
    """{(case, counter): why} for a fault suite's cases, each {'case', 'arm', 'counter', 'delta', 'seconds'}: what went
    up beyond what the injected fault explains and the weather does not cover."""
    out = {}
    for case in cases:
        out |= {(case['case'], name): why for name,
                why in bus_errors(case['delta']).items()}
        rest = fault_excuses.left_over(case['case'], case.get(
            'counter', ''), case.get('arm', ''), case['delta'])
        for name, why in _uncovered(entries, backend, f"faults/{case['case']}", rest, today,
                                    seconds=case.get('seconds')).items():
            out[(case['case'], name)
                ] = f'{why} (beyond what the fault explains)'
    return out


def held_to(suite, name):
    """The suites whose entries hold for a counter that moved in a run of `suite`: its own, then its stand-ins'. A
    case of the fault suite (`faults/<case>`, or the pause `faults/behind <case>`) has its own and the suite's."""
    whole = suite.partition('/')[0]
    lent = ('mixed',) if name in OTHER_HOSTS and whole in READING | INJECTING else ()
    return (*dict.fromkeys((suite, whole)), *(('speed-echo',) if whole in INJECTING else ()), *lent)


def _uncovered(entries, backend, suite, deltas, today, sources=SOURCES, seconds=None, passes=PASSES):
    today = today or datetime.date.today()
    out = {}
    for name, delta in sorted(deltas.items()):
        if delta <= 0 or not watched(name):
            continue
        covering = [e for e in entries if 'malformed' not in e and e['counter'] == name
                    and e['backend'] in ('*', backend) and e['suite'] in ('*', *held_to(suite, name))]
        if not covering:
            out[name] = f'{delta:+d}, on no weather list for {backend}/{suite}'
            continue
        valid = [e for e in covering if excuses(e, today) is None]
        if not valid:
            out[name] = f'{delta:+d}, its entry (line {covering[0]["line"]}) excuses nothing: ' \
                f'{excuses(covering[0], today)}'
            continue
        bounds = [bound for bound in (bound_of(e, backend, sources, seconds, deltas, passes) for e in valid)
                  if bound is not None]
        if not bounds:
            missing = 'NO TIME' if valid[0]['bound'].endswith(
                '/s') else f'NO CONSTANT in the traits of {backend}'
            out[name] = f'{delta:+d}, its entry (line {valid[0]["line"]}) excuses nothing: {missing} for ' \
                f'{valid[0]["bound"]}'
            continue
        bound = max(bounds)
        if delta > bound:
            out[name] = f'{delta:+d}, more than its bound {bound} (line {valid[0]["line"]})'
    return out


def backend_of(status_text):
    """The image's backend from a device's `status` (the `build ... <image>/<opt> ...` line), as expect.sh reads it:
    the image less its variant, `wired` for none; None when no such line."""
    named = re.search(
        r'^build .*\s([A-Za-z0-9_]+)/[A-Za-z0-9_]+\s', status_text or '', re.M)
    if not named:
        return None
    backend = re.sub(
        r'(^|_)(debug|release|release_log|sanitize)$', '', named.group(1))
    return backend or 'wired'


def record(soaks, margin, entries=None, today=None):
    """Entries measured from soak directories: the largest delta per backend, suite and watched counter; with
    `entries` of the runs these do not cover, each over its own time."""
    largest = {}
    newest = {}
    for soak in soaks:
        soak = pathlib.Path(soak)
        try:
            config = json.loads((soak / 'config.json').read_text())
            runs = [json.loads(line) for line in (
                soak / 'results.jsonl').read_text().splitlines() if line.strip()]
        except (OSError, ValueError) as error:
            print(f'weather: {soak}: {error}', file=sys.stderr)
            continue
        backend = backend_of(config.get('device', {}).get('status', ''))
        if backend is None:
            print(
                f'weather: {soak}: no build line in config.json', file=sys.stderr)
            continue
        started = day(config.get('started', '')[:10])
        if started:
            newest[backend] = max(newest.get(backend, started), started)
        for run in runs:
            if run.get('kind') != 'run':
                continue
            for suite, deltas in _movements(run):
                new = deltas if entries is None else _uncovered(entries, backend, suite, deltas, today,
                                                                seconds=run.get('seconds'))
                for name in new:
                    if deltas[name] > 0 and watched(name):
                        key = (backend, suite, name)
                        largest[key] = max(largest.get(key, 0), deltas[name])
    lines = []
    for (backend, suite, name), most in sorted(largest.items()):
        measured = newest.get(backend) or datetime.date.today()
        expires = measured + datetime.timedelta(days=HORIZON_DAYS)
        lines.append(f'{backend} {suite} {name} {math.ceil(most * margin)} measured={measured} expires={expires}'
                     f' # max {most}/run x{margin}')
    return lines


def _movements(run):
    """(suite, {counter: delta}) of a clean run; of a fault run what its cases do not explain, each as `faults/<case>`.
    A fault run that skipped a case the image has no such thing for (exit status 3) counts: the radio's never ends
    otherwise. What moved in the pause behind a case (`behind <case>`) is no weather: nobody proposes a bound for it."""
    if run.get('suite') in INJECTING:
        if run.get('ok') or run.get('rc') == 3:
            for case in run.get('fault_cases') or []:
                if ' ' not in case['case']:
                    yield f"{run['suite']}/{case['case']}", fault_excuses.left_over(
                        case['case'], case.get('counter', ''), case.get('arm', ''), case['delta'])
    elif run.get('ok') and run.get('counters_read', True):
        yield run['suite'], run.get('counters', {})


def changes(soaks, margin, entries, today=None):
    """`record`'s lines of what the list does not cover today, and why: no entry, one that excuses nothing, a lower
    bound."""
    out = []
    for line in record(soaks, margin, entries, today):
        backend, suite, counter = LINE.match(line).groups()[:3]
        had = [str(e['bound']) for e in entries if 'malformed' not in e and e['counter'] == counter
               and e['backend'] in ('*', backend) and e['suite'] in ('*', *held_to(suite, counter))]
        out.append(f'{line}  ({"was " + ", ".join(had) if had else "new"})')
    return out


def self_test(devices):
    failed = 0

    def expect(what, got, wanted):
        nonlocal failed
        ok = got == wanted
        failed += not ok
        print(f'  {"ok    " if ok else "FAILED"} {what}' +
              ('' if ok else f': {got!r}, wanted {wanted!r}'))

    today = datetime.date(2026, 12, 17)
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / 'weather.txt'
        path.write_text('\n'.join([
            '# a comment',
            'ch390 robustness net.frames_dropped_malformed 128  measured=2026-12-14 expires=2027-03-14  # measured',
            '* * net.tcp_retransmit_timeouts 3  measured=2026-12-14 expires=2027-03-14  # every board',
            'ch390 mixed drv.rx_overflow_frames 10  measured=2026-09-01 expires=2026-12-01  # old',
            't1s mixed net.tcp_dup_acks 5  measured=2026-12-14 expires=2027-03-14',
            'wifi mixed net.tcp_dup_acks 5  measured=2026-12-14 expires=2027-06-14  # too far',
            'this is no entry',
        ]))
        entries = load(path)
        expect('six entries, one of them malformed', (len(entries),
               sum('malformed' in e for e in entries)), (6, 1))
        expect('a counter within its bound', judge(entries, 'ch390', 'robustness',
                                                   {'net.frames_dropped_malformed': 128}, today), {})
        expect('one over it', list(judge(entries, 'ch390', 'robustness',
                                         {'net.frames_dropped_malformed': 129}, today)),
               ['net.frames_dropped_malformed'])
        expect('the same counter in a suite no entry names', list(judge(
            entries, 'ch390', 'test', {'net.frames_dropped_malformed': 1}, today)), ['net.frames_dropped_malformed'])
        expect('a wildcard entry covers every board and suite',
               judge(entries, 'dual', 'test', {'net.tcp_retransmit_timeouts': 2}, today), {})
        expect('an expired entry excuses nothing', 'EXPIRED' in judge(
            entries, 'ch390', 'mixed', {'drv.rx_overflow_frames': 1}, today).get('drv.rx_overflow_frames', ''), True)
        expect('an entry without a reason excuses nothing', 'NO REASON' in judge(
            entries, 't1s', 'mixed', {'net.tcp_dup_acks': 1}, today).get('net.tcp_dup_acks', ''), True)
        expect('nor one past the horizon', 'TOO FAR' in judge(
            entries, 'wifi', 'mixed', {'net.tcp_dup_acks': 1}, today).get('net.tcp_dup_acks', ''), True)
        expect('a counter that is no drop or repair is not judged',
               judge(entries, 'ch390', 'test', {'net.tcp_segments_sent': 9999, 'drv.chunks': 5}, today), {})
        expect('nor one that went down (a reboot set it back)',
               judge(entries, 'ch390', 'test', {'net.tcp_rx_no_chunk': -4}, today), {})
        expect('every counter soak.py judged before the list is watched (drv.forced_flushes: the RX ring stopped '
               'draining)', [name for name in ('cmd_q_stalls', 'rx_stalls', 'socket_reopens', 'forced_flushes',
                                               'link_timeouts', 'chain_stalls', 'tx_timeouts', 'tx_address_resets',
                                               'rx_pointer_resets', 'stage_lost') if not watched(f'drv.{name}')],
               [])
        expect('... and the drivers\' that name a malfunction in other words; three that move without a fault are not',
               [name for name in ('spi_overruns', 'xcol', 'link_losses', 'footer_parity', 'control_echo', 'oversize',
                                  'truncated', 'malformed', 'ioctl_id_stale', 'join_retries', 'fw_download_retries',
                                  'dhcp_silence_rejoins', 'data_path', 'rx_ready_stale', 'eventless_frames')
                if not watched(f'drv.{name}')], ['data_path', 'rx_ready_stale', 'eventless_frames'])
        expect('the list names no counter that is none', sorted(
            {name for e in load() if e.get('counter') for name in (
                e['counter'], *(term for term in str(e['bound']).split('+') if re.fullmatch(r'\w+\.\w+', term)))}
            - counters_of(devices)), [])
        expect('the fault suite is not judged here',
               judge(entries, 'ch390', 'faults', {'drv.rx_pointer_resets': 7}, today), {})
        dma = 'board.dma_bus_errors'
        allowed = entries + [{'line': 8, 'backend': '*', 'suite': '*', 'counter': dma, 'bound': 9, 'measured': today,
                              'expires': today, 'reason': 'x'}]
        expect('but for a bus error: in no suite, under no injected fault and by no entry is one excused', (
            [list(judge(allowed, 'wifi', suite, {dma: 1}, today)) for suite in (
                'mixed', 'faults')],
            list(judge_faults(allowed, 'wifi', [{'case': 'rx_stall', 'arm': 'rx_stall 1', 'counter': 'drv.rx_stalls',
                                                 'delta': {'drv.rx_stalls': 1, dma: 1}}], today)),
            judge(allowed, 'wifi', 'mixed', {dma: -2}, today)), ([[dma], [dma]], [('rx_stall', dma)], {}))
        expect('... with what it read before and after, 0 where the board had not counted', old_and_new(
            {RECEIVED: 1, dma: 2}, {RECEIVED: 2, dma: 5, 'board.adc_bus_errors': 1, 'net.tcp_dup_acks': 3}),
            {dma: [2, 5], 'board.adc_bus_errors': [0, 1]})
        weather = entries + [{'line': 9, 'backend': 'ch390', 'suite': 'speed-echo', 'counter': 'net.tcp_dup_acks',
                              'bound': 4, 'measured': today, 'expires': today, 'reason': 'x'},
                             {'line': 10, 'backend': 'ch390', 'suite': 'faults', 'counter': 'net.tcp_challenge_acks',
                              'bound': 1, 'measured': today, 'expires': today, 'reason': 'x'},
                             {'line': 11, 'backend': 'ch390', 'suite': 'mixed', 'counter': 'drv.rx_errors',
                              'bound': 9, 'measured': today, 'expires': today, 'reason': 'x'},
                             *({'line': 13, 'backend': 'ch390', 'suite': 'mixed', 'counter': counter, 'bound': 2684,
                                'measured': today, 'expires': today, 'reason': 'x'}
                               for counter in ('net.tcp_out_of_order_dropped', 'net.udp_dropped_no_socket'))]

        def one(delta, case='spi_wedge', counter='drv.spi_wedges', arm='spi_wedge 1'):
            return list(judge_faults(weather, 'ch390', [{'case': case, 'arm': arm, 'counter': counter,
                                                         'delta': delta}], today))
        expect('a fault case: what it injects is explained', one(
            {'drv.spi_wedges': 1, 'net.frames_sent': 9}), [])
        expect('... once', one({'drv.spi_wedges': 2}),
               [('spi_wedge', 'drv.spi_wedges')])
        expect('... another malfunction is not',
               one({'drv.spi_wedges': 1, 'drv.rx_pointer_resets': 1}), [('spi_wedge', 'drv.rx_pointer_resets')])
        expect('... the echo stream\'s weather holds',
               one({'net.tcp_dup_acks': 4}), [])
        expect('... to its bound', one({'net.tcp_dup_acks': 5}), [
               ('spi_wedge', 'net.tcp_dup_acks')])
        expect('... and of two minutes of mixed load other hosts\' frames only', one(
            {'net.tcp_out_of_order_dropped': 2600, 'net.udp_dropped_no_socket': 6}),
            [('spi_wedge', 'net.tcp_out_of_order_dropped')])
        expect('... an entry for the suite', one(
            {'net.tcp_challenge_acks': 1}), [])
        # A full ring refuses thousands of segments in one case: that bound is no other case's, and no pause's.
        weather.append({'line': 14, 'backend': 'ch390', 'suite': 'faults/send_ok_lost', 'counter': 'drv.stage_drops',
                        'bound': 2000, 'measured': today, 'expires': today, 'reason': 'x'})
        expect('... an entry for one case, there to its bound and nowhere else',
               [one({'drv.stage_drops': n}, case, '', arm) for n, case, arm in (
                   (2000, 'send_ok_lost', 'send_ok_lost 1'), (2001,
                                                              'send_ok_lost', 'send_ok_lost 1'),
                   (1, 'behind send_ok_lost', ''), (1, 'spi_wedge', 'spi_wedge 1'))],
               [[], [('send_ok_lost', 'drv.stage_drops')], [('behind send_ok_lost', 'drv.stage_drops')],
                [('spi_wedge', 'drv.stage_drops')]])
        expect('the pause behind a case: the fault explains nothing there',
               one({'drv.chain_stalls': 1, 'drv.stage_lost': 1},
                   'behind rx_stall', '', ''),
               [('behind rx_stall', 'drv.chain_stalls'), ('behind rx_stall', 'drv.stage_lost')])
        expect('... a driver counter has the echo stream\'s only', one({'drv.rx_errors': 1}),
               [('spi_wedge', 'drv.rx_errors')])
        frames = entries + [{'line': 12, 'backend': 'wifi', 'suite': 'mixed', 'counter': name, 'bound': 40,
                             'measured': today, 'expires': today, 'reason': 'x'}
                            for name in ('net.udp_dropped_no_socket', 'net.tcp_dup_acks')]
        expect('a suite that only reads: other hosts\' frames, to the mixed load\'s bound',
               [list(judge(frames, 'wifi', suite, {'net.udp_dropped_no_socket': moved}, today))
                for suite, moved in (('limits', 13), ('stack-end', 40), ('stack-load', 41), ('test', 13))],
               [[], [], ['net.udp_dropped_no_socket'], ['net.udp_dropped_no_socket']])
        expect('... and nothing else of that load', list(
            judge(frames, 'wifi', 'limits', {'net.tcp_dup_acks': 1}, today)), ['net.tcp_dup_acks'])
        # A suite that reboots the board (services): its two snapshots are of two boots.
        booted = {RECEIVED: 9000, 'net.tcp_dup_acks': 3,
                  'net.frames_dropped_not_for_us': 2, 'net.tcp_segments_sent': 7}
        again = {RECEIVED: 40, 'net.tcp_dup_acks': 0,
                 'net.frames_dropped_not_for_us': 6, 'net.tcp_segments_sent': 7}
        expect('what one boot counted is the difference', moved(
            booted, {**booted, RECEIVED: 9100, 'net.tcp_dup_acks': 5}), ({RECEIVED: 100, 'net.tcp_dup_acks': 2}, False))
        expect('across a restart: what the board counted since, not the difference of two boots',
               moved(booted, again),
               ({RECEIVED: 40, 'net.frames_dropped_not_for_us': 6, 'net.tcp_segments_sent': 7}, True))
        expect('... also where the new boot received more frames than the old one had',
               moved(booted, {**again, RECEIVED: 9500})[1], True)
        levels = [{'pool.small_peak': 9, 'drv.rssi': 60},
                  {'pool.small_peak': 2, 'drv.rssi': 40}]
        expect('... and not where only a level fell (pool.*, a queue)',
               moved(*({**booted, **level} for level in levels))[1], False)
        expect('... nothing from an unread snapshot', [
               moved({}, again), moved(booted, {})], [({}, False)] * 2)

        # A bound that follows a constant of the application (half_open).
        config = pathlib.Path(tmp) / 'src'
        config.mkdir()
        (config / 'ApplicationConfig.hpp').write_text(
            'struct WifiNetTraits : Base {\n  tcp{.connections = 16,\n .listeners = 6,\n // 88 B\n .backlog = 12,\n};\n'
            'struct Ch390NetTraits : Base {\n  tcp{\n .connections = 20,\n .backlog     = 20,\n'
            ' .arenaReservedBlocksPerConn = 1,\n};\n'
            'struct T1sNetTraits : Base {\n  tcp{\n .connections = 36,\n .backlog     = 20,\n};\n')
        (config / 'NetTraitsWired.hpp').write_text(
            'struct WiredNetTraits : Base {\n tcp{ .connections = 20,\n .backlog = 8,\n};\n')
        expect('the connections of the half-open case that wait on each board: beyond its places, less the one kept for '
               'the service class where the arena promises blocks, and no more than its backlog',
               [tuple((held(b, config) or {}).values())
                for b in ('ch390', 'wired', 'dual', 'wifi', 't1s', 'linux')],
               [(20, 1), (8, 12), (8, 12), (12, 12), (4, 0), ()])

        def over(line, backend, counter, counts, passes):
            path.write_text(
                f'{line}  measured=2026-12-14 expires=2027-03-14  # made up\n')
            return [n for n in counts if judge(load(path), backend, 'robustness', {counter: n}, today, config,
                                               passes=passes)]

        fins, repeats, refusals = (f'net.tcp_{name}' for name in (
            'rx_fin_out_of_order', 'retransmit_timeouts', 'connections_refused'))
        expect('a bound of two a waiting connection and pass',
               [over(f'* robustness {fins} 2*half_open', b, fins, counts, passes) for b, counts, passes in (
                   ('ch390', (80, 81), 2), ('ch390', (40, 41), 1), ('wired', (32, 33), 2), ('t1s', (16, 17), 2))],
               [[81], [41], [33], [17]])
        expect('... on a board whose constants nobody knows it excuses nothing', 'NO CONSTANT' in judge(
            load(path), 'linux', 'robustness', {fins: 1}, today, config).get(fins, ''), True)
        expect('a sum: so many a pass for each that waits and for each beyond the backlog, and so many a run',
               over(f'* robustness {refusals} 8*half_open+2*beyond_backlog+3', 'ch390', refusals, (327, 328), 2), [328])
        # New data the full ring refused goes out in a later pass, and a second counter says how much that was. What
        # was refused beyond it is a repair or a FIN, and nobody sends those again before a timeout.
        refused, held_back = 'net.tcp_segments_refused', 'net.tcp_send_backpressure'
        path.write_text(
            f'ch390 test {refused} 5+{held_back}  measured=2026-12-14 expires=2027-03-14  # new data')
        beside = load(path)
        expect('a bound beside another counter: that much and five more, whatever the load', [
            list(judge(beside, 'ch390', 'test', deltas, today)) for deltas in (
                {refused: 119, held_back: 119}, {refused: 124,
                                                 held_back: 119}, {refused: 125, held_back: 119},
                {refused: 5}, {refused: 6}, {refused: 6, held_back: -3})],
               [[], [], [refused], [], [refused], [refused]])

        # Other hosts' frames come by the second: a bound that is a rate, over the time the counters were read apart.
        foreign = 'net.frames_dropped_ethertype'
        path.write_text(
            f'wifi * {foreign} 1.6/s  measured=2026-12-14 expires=2027-03-14  # the home network')
        rate = load(path)
        expect('a rate, over the time between the two readings', [
            list(judge(rate, 'wifi', 'portal', {foreign: n}, today, seconds=t))
            for n, t in ((23, 22.3), (35, 22.3), (36, 22.3), (196, 122.8), (197, 122.8))],
            [[], [], [foreign], [], [foreign]])
        expect('... a short time counts as ten seconds: such frames come in bursts',
               [list(judge(rate, 'wifi', 'dhcp', {
                     foreign: n}, today, seconds=0.1)) for n in (16, 17)],
               [[], [foreign]])
        expect('... with no time it excuses nothing', 'NO TIME' in judge(
            rate, 'wifi', 'portal', {foreign: 1}, today).get(foreign, ''), True)
        expect('... of a fault case, over the time of that case', [list(judge_faults(rate, 'wifi', [
            {'case': 'tx_drop', 'arm': 'tx_drop 15', 'counter': 'drv.injected_drops', 'seconds': 20.0,
             'delta': {foreign: n}}], today)) for n in (32, 33)], [[], [('tx_drop', foreign)]])
        snapshots = [pathlib.Path(
            tmp) / name for name in ('before.json', 'after.json')]
        for snapshot, count, at in zip(snapshots, (5, 45), (1000, 1030)):
            snapshot.write_text(json.dumps({RECEIVED: count, foreign: count}))
            os.utime(snapshot, (at, at))
        command = ['judge', '--backend', 'wifi', '--suite', 'portal', '--before', str(snapshots[0]), '--after',
                   str(snapshots[1]), '--list', str(path), '--today', '2026-12-17']
        with contextlib.redirect_stdout(io.StringIO()):
            within = main(command)
            os.utime(snapshots[1], (1012, 1012))
            beyond = main(command)
        expect('... of two snapshots: the time between their files (40 frames in 30 s, in 12 s)', (within, beyond),
               (0, 1))
        expect('the backend of a build line',
               [backend_of('build Dec 14 2026 ch390_sanitize/Os x\n'), backend_of('build x sanitize/Os y\n'),
                backend_of('build x dual_release_log/O2 y\n'), backend_of('no build line')],
               ['ch390', 'wired', 'dual', None])
        soak = pathlib.Path(tmp) / 'soak'
        soak.mkdir()
        (soak / 'config.json').write_text(json.dumps(
            {'started': '2026-12-14T16:02:28+00:00', 'device': {'status': 'build x t1s_sanitize/Os y\n'}}))
        (soak / 'results.jsonl').write_text('\n'.join(json.dumps(r) for r in [
            {'kind': 'run', 'suite': 'mixed', 'ok': True, 'counters': {
                'net.tcp_dup_acks': 4, 'net.frames_sent': 9}},
            {'kind': 'run', 'suite': 'mixed', 'ok': True,
                'counters': {'net.tcp_dup_acks': 6}},
            {'kind': 'run', 'suite': 'mixed', 'ok': False,
                'counters': {'net.tcp_dup_acks': 600}},
            {'kind': 'run', 'suite': 'faults', 'ok': True, 'injects_faults': True,
             'counters': {'drv.rx_pointer_resets': 3}, 'fault_cases': [
                 {'case': 'rx_drop', 'arm': 'rx_drop 15', 'counter': 'net.tcp_retransmit_timeouts',
                  'delta': {'net.tcp_retransmit_timeouts': 17}}]},
        ]))
        expect('record: the largest of the clean runs, times the margin, dated by the soak',
               record([soak], 1.5),
               ['t1s faults/rx_drop net.tcp_retransmit_timeouts 3 measured=2026-12-14 expires=2027-03-14 '
                '# max 2/run x1.5',
                't1s mixed net.tcp_dup_acks 9 measured=2026-12-14 expires=2027-03-14 # max 6/run x1.5'])
        listed = [dict(e, reason='x')
                  for e in entries if e.get('backend') == 't1s']
        expect('changes: what the list has not, or bounds lower',
               [line.split()[1] + ' ' + line[line.rindex('('):]
                for line in changes([soak], 1.5, listed, today)],
               ['faults/rx_drop (new)', 'mixed (was 5)'])
        expect('... and nothing it covers',
               changes([soak], 1.5, [dict(e, bound=6) for e in listed], today)[1:], [])
        (soak / 'config.json').write_text(json.dumps(
            {'started': '2026-12-14T16:02:28+00:00', 'device': {'status': 'build x wifi_sanitize/Os y\n'}}))
        (soak / 'results.jsonl').write_text('\n'.join(json.dumps(
            {'kind': 'run', 'suite': suite, 'ok': True, 'seconds': seconds, 'counters': {foreign: count}})
            for suite, seconds, count in (('mixed', 122.8, 130), ('portal', 12.0, 40), ('portal', 40.0, 60))))
        expect('... each run by its own time', [line.split()[1:4] for line in changes([soak], 1.5, rate, today)],
               [['portal', foreign, '60']])
        (soak / 'config.json').write_text(json.dumps(
            {'started': '2026-12-14T16:02:28+00:00', 'device': {'status': 'build x ch390_sanitize/Os y\n'}}))
        (soak / 'results.jsonl').write_text('\n'.join(json.dumps(
            {'kind': 'run', 'suite': 'test', 'ok': True, 'counters': {refused: count, held_back: 119}})
            for count in (119, 124)))
        expect('... and beside the other counters of its run',
               changes([soak], 1.5, beside, today), [])
    # The list in the tree reads whole, and the constants it names are in the sources.
    if LIST.exists():
        named = [e['bound'] for e in load(LIST) if '*' in str(e.get('bound'))]
        expect(f'{LIST.name}: every board has the connections its bounds name',
               [b for b in TRAITS if named and not (held(b) or {}).get('half_open')], [])
        # The half-open case as captures show it, a pass: a peer that waits for a place sends seven segments until the
        # case ends, one beyond the backlog two, and a waiting handshake's SYN-ACK goes again after 1 s and, but for
        # those that gave way or got their place by then, after 3 s. What that explains passes, twice as much does not,
        # in one pass and in two.
        for counter, waits, beyond in (('net.tcp_retransmit_timeouts', 2, 0), ('net.tcp_connections_refused', 7, 2)):
            entries = [e for e in load(LIST) if e.get('counter') == counter]
            got = {}
            for board in TRAITS:
                sizes = held(board) or {'half_open': 0, 'beyond_backlog': 0}
                once = waits * sizes['half_open'] + \
                    beyond * sizes['beyond_backlog']
                got[board] = [bool(judge(entries, board, 'robustness', {counter: times * passes * once},
                                         max(e['measured'] for e in entries), passes=passes))
                              for passes in (1, 2) for times in (1, 2)]
            expect(f'{LIST.name}: {counter}: what the waiting connections explain, and twice that',
                   got, dict.fromkeys(TRAITS, [False, True] * 2))
        bad = [e['line'] for e in load(LIST)
               if 'malformed' in e or e['measured'] is None or excuses(e, e['measured']) is not None]
        expect(
            f'{LIST.name}: every entry is one, with its dates and a reason', bad, [])
    print('weather self-test: ' + ('ok' if not failed else f'{failed} FAILED'))
    return 1 if failed else 0


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    j = sub.add_parser('judge')
    j.add_argument('--backend', required=True)
    j.add_argument('--suite', required=True)
    j.add_argument('--before', required=True,
                   help='net_metrics.py --save of before the suite')
    j.add_argument('--after', required=True, help='and of after it')
    j.add_argument('--passes', type=int, default=PASSES,
                   help='how often the suite ran its cases')
    j.add_argument('--list', default=str(LIST))
    j.add_argument('--today', type=datetime.date.fromisoformat)
    r = sub.add_parser('record')
    r.add_argument('soaks', nargs='+')
    r.add_argument('--margin', type=float, default=1.5)
    r.add_argument('--changes', action='store_true',
                   help='only what the list does not have, or bounds lower')
    s = sub.add_parser('self-test')
    s.add_argument('--kvasir-devices', metavar='DIR', default=HERE.parents[1] / 'kvasir_devices',
                   help='the checkout whose counters the list names')
    options = parser.parse_args(arguments)
    if options.mode == 'self-test':
        return self_test(options.kvasir_devices)
    if options.mode == 'record':
        print('\n'.join((changes if options.changes else record)(
            options.soaks, options.margin, *([load()] if options.changes else []))))
        return 0
    try:
        before = json.loads(pathlib.Path(options.before).read_text())
        after = json.loads(pathlib.Path(options.after).read_text())
        seconds = os.stat(options.after).st_mtime - \
            os.stat(options.before).st_mtime
        entries = load(options.list)
    except (OSError, ValueError) as error:
        print(f'weather: {error}', file=sys.stderr)
        return 2
    if not before or not after:
        print(
            f'weather: {options.suite}: a counter snapshot is empty - the counters of this run were not judged')
        return 1
    counted, restarted = moved(before, after)
    if restarted:
        print(
            f'weather: {options.suite} restarted the board - judged is what counted since')
    malfunctions = judge(entries, options.backend, options.suite, counted, options.today, seconds=seconds,
                         passes=options.passes)
    values = old_and_new(before, after)
    for name, why in malfunctions.items():
        was = '{} -> {}: '.format(*values[name]) if name in values else ''
        print(
            f'  malfunction counter moved during {options.suite}: {name} {was}{why}')
    return 1 if malfunctions else 0


if __name__ == '__main__':
    sys.exit(main())
