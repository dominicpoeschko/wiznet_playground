#!/usr/bin/env python3
"""The network loop under long interrupts and XIP cache pressure: no data lost, every counter explained, recovered.

    ./scripts/net_irqload.py 192.168.1.237                       # the ladder below, ~1 minute
    ./scripts/net_irqload.py 192.168.1.237 --load "hold 1s 2s"   # this load instead (repeatable; no <for>)
    ./scripts/net_irqload.py 192.168.1.237 --json out.json       # and every cell's record
    ./scripts/net_irqload.py --self-test                         # the judge and the transfers, against a made-up device

It needs an image built with -DWIZNET_IRQ_LOAD=ON (docs/IRQ_LOAD.md), whose admin command `irqload` spends time in an
interrupt or evicts the XIP cache. An image without it: exit 3, nothing was tested.

A cell is one load for --seconds, with three connections open under it: an echo of 1400-byte blocks, one at a time
(its longest round trip is what a user of the device feels), an upload into the sink, whose digest of what arrived is
compared with what was sent, and a download of the checked stream (checked_stream.py). The first and the last cell
have no load. Judged in every cell:

  data       every byte of the three, and that none of them stopped
  the load   it ran: as many interrupts as asked for, as long as asked for, and (xip) the cache was empty after them;
             and it ended by itself
  counters   each counter that names a drop or a repair (weather.py's `watched`, and FAULTS_TOO, which it passes over)
             and moved is explained, or fails:
               - frames lost while the loop stood, and what TCP did about them (LOSSES): reported, not judged
               - a driver's watchdog (WATCHDOGS) only when the loop's worst turn was as long as its bound: one that
                 fired under a shorter turn blamed the chip for the loop's pause
               - what a driver throws away when it starts its chip again (AFTERMATH) only beside such a watchdog
               - what this image's ordinary traffic moves without a load (known/weather.txt, the suites of TRAFFIC),
                 up to the bound there: reported
               - any other counter: unexplained, a failure
  recovery   after the load an echo on a new connection within RECOVERY, no reboot (`irqload` still knows the job:
             a device that restarted says `idle`; the loads after it still run), and in the last cell at least
             --recovered of what the first one moved, and half of that share for each of the three (a board's only:
             the Linux process shares the PC with whatever else runs)

The loop's worst turn of each cell - with the part of it that was the interrupts' - is the table at the end.
"""
import argparse
import contextlib
import datetime
import io
import json
import re
import socket
import sys
import threading
import time

import checked_stream
import devlib
import net_metrics
import weather

ECHO, SINK, SOURCE, ADMIN = 8080, 8081, 8082, 8083
BLOCK = 1400
# The upload is paced to this over a cell: its digest is computed here byte by byte, and echo and download want their
# share of a 10 Mbit/s segment.
UPLOAD_BYTES = 4 * 1024 * 1024
# a connection that moves nothing for this long has stopped (the longest load holds 1 s)
SILENCE = 15.0
RECOVERY = 3.0          # from the end of a load to the answer on a new connection
# from the end of the transfers to `irqload` saying that the load is over: it ends by itself
END = 5.0

# The loads, mild to hard; `watch` measures the loop with none. Priorities (RP2350: 0 the most urgent of 16): 2 is
# above the DMA completions the bus masters wait for, 0 above everything, 15 below every interrupt - only the loop
# itself waits.
LADDER = [
    'hold 50us 500us 2',
    'hold 500us 2ms 2',
    'hold 5ms 20ms 2',
    'hold 5ms 10ms 15',
    'hold 50ms 200ms 0',
    'hold 300ms 1s 2',
    'xip 10ms 15',
    'xip 1ms 15',
    'xip 200us 15',
]

# What a loop that stands costs: frames the chip had no room for, frames the full ring refused, and TCP's repairs.
# Of the drivers' (kvasir_devices src/kvasir/Net/drivers): the CH390 resets its ring's addresses after an overflow
# (rx_reset_repeats, rx_ready_stale), the LAN8651 reports a full receive buffer as data_path and a frame taken without
# a packet slot as pool_exhausted, the radio's full staging ring is tx_drops, the wired ones' stage_drops. A challenge
# ACK answers a segment that came too late (RFC 5961).
LOSSES = re.compile(
    r'^(drv\.(rx_overflows|rx_overflow_frames|rx_errors|rx_reset_repeats|rx_ready_stale|rx_drops|data_path'
    r'|pool_exhausted|stage_drops|tx_drops|tx_refused)'
    r'|net\.(packet_pool_exhausted|udp_dropped_\w+|udp_send_refused|link_send_refused'
    r'|frames_dropped_(not_for_us|ethertype|martian)|icmp_errors_\w+|icmpv6_errors_\w+|neighbor_parked_dropped'
    r'|syn_ack_dropped|tcp_(syn_ack_dropped|syn_acks_repeated|duplicate_syns|dup_acks|duplicates_\w+'
    r'|rx_duplicate_segments|rx_fin_out_of_order|rx_no_chunk|rx_short_accept|out_of_order_(parked|dropped|evicted)'
    r'|segments_refused|\w*retransmit\w*|timeout_repairs|spurious_\w+|cwnd_restarts|dropped_no_connection'
    r'|resets_sent|challenge_acks|time_wait_syn_dropped)))$')
# A driver's bound on its chip, by its counter, in seconds (kvasir_devices src/kvasir/Net/drivers): a loop that stood
# that long may have run it out itself. A failed SPI request is one too: the queued master gives a request twice its
# time on the wire and 2 ms (Devices/SPI/QueueCore.hpp timeoutMargin), and the driver's resync after it counts as a
# wedge; the radio's polled bus gives a transfer 20 ms (bus_failures, Cyw43PioSpi.hpp).
WATCHDOGS = {
    'drv.spi_overruns': 0.002, 'drv.spi_errors': 0.002, 'drv.spi_wedges': 0.002, 'drv.send_timeouts': 0.020,
    'drv.bus_failures': 0.020, 'drv.cmd_q_stalls': 0.250, 'drv.rx_stalls': 0.250, 'drv.txn_stalls': 0.250,
    'drv.chain_stalls': 0.300, 'drv.tx_timeouts': 0.500, 'drv.ioctl_timeouts': 0.500, 'drv.tx_credit_stalls': 2.0,
    'drv.tx_stalls': 5.0,
}
# What such a watchdog's answer leaves behind: frames thrown away, a transfer cut inside a byte, a chip started again.
AFTERMATH = {'drv.stage_lost', 'drv.rx_pointer_resets', 'drv.tx_address_resets', 'drv.spi_align_errors',
             'drv.rx_aborts', 'drv.tx_aborts', 'drv.socket_reopens', 'drv.forced_flushes', 'drv.chip_restarts'}
# Two weather.py passes over because a soak's load moves them without a fault. Judged here like the watched ones: those
# that no list above explains fail.
FAULTS_TOO = re.compile(r'^drv\.(data_path|rx_ready_stale)$')
# The suites of run_all.sh and soak.py that only move data: what the weather list grants an image in them, it grants
# it here.
TRAFFIC = {'*', 'mixed', 'speed-echo', 'speed-upload', 'speed-download'}

UNITS = {'us': 1e-6, 'ms': 1e-3, 's': 1.0}


def seconds_of(text):
    """`250us`, `20ms`, `3s` in seconds; None for anything else."""
    match = re.fullmatch(r'(\d+)(us|ms|s)', text or '')
    return round(int(match.group(1)) * UNITS[match.group(2)], 6) if match else None


def span(seconds):
    if seconds is None:
        return '-'
    return f'{seconds * 1e6:.0f} us' if seconds < 1e-3 else f'{seconds * 1e3:.1f} ms'


# ---- the judge -----------------------------------------------------------------------------------------------------

def known_weather(backend, entries, today, seconds):
    """{counter: bound} of what an image's ordinary traffic moves in a load of `seconds`, by the weather list."""
    known = {}
    for entry in entries:
        if weather.excuses(entry, today) is None and entry['backend'] in ('*', backend) and entry['suite'] in TRAFFIC:
            known[entry['counter']] = max(
                weather.bound_of(entry, backend, seconds=seconds) or 0, known.get(entry['counter'], 0))
    return known


def judge_counters(before, after, worst_turn, known=None):
    """(failures, losses): the counters that moved and nothing explains; those the pause or the weather explains."""
    moved = {name: value - before.get(name, 0) for name, value in after.items()
             if (weather.watched(name) or FAULTS_TOO.match(name)) and value > before.get(name, 0)}
    failures, losses, restarted = [], {}, False
    for name, delta in sorted(moved.items()):
        if LOSSES.match(name) or delta <= (known or {}).get(name, 0):
            losses[name] = delta
        elif name in WATCHDOGS:
            if worst_turn is not None and worst_turn >= WATCHDOGS[name]:
                losses[name] = delta
                restarted = True
            else:
                failures.append(f'{name} {delta:+d}: its bound is {span(WATCHDOGS[name])}, the loop\'s worst turn '
                                f'{span(worst_turn)}')
        elif name not in AFTERMATH:
            failures.append(
                f'{name} {delta:+d}: nothing in a load explains it')
    for name in sorted(AFTERMATH & moved.keys() - losses.keys()):
        if restarted:
            losses[name] = moved[name]
        else:
            failures.append(
                f'{name} {moved[name]:+d}: the chip was started again and no watchdog says why')
    return failures, losses


def judge_load(load, seconds, report):
    """What says that the load was not the one asked for, or did not end: a list of failures."""
    words = load.split()
    kind = words[0]
    if report.get('irqload') == 'idle':
        return ['the device restarted: its `irqload` has forgotten the job']
    if report.get('irqload') != 'done':
        return [f'the load did not end by itself: irqload says {report.get("irqload", "nothing")}']
    turn = seconds_of(report.get('worst_turn'))
    if not turn:
        return ['no worst turn in the report']
    if kind == 'watch':
        return []
    failures = []
    try:
        fired = int(report.get('fired', ''))
    except ValueError:
        return ['no count of interrupts in the report']
    hold = seconds_of(words[1]) if kind == 'hold' else 0.0
    period = seconds_of(words[2] if kind == 'hold' else words[1])
    longest = seconds_of(report.get('worst_interrupt')) or 0.0
    # An interrupt that took longer than its period leaves room for fewer: a ninth of its time, 50 us at least
    # (src/services/IrqLoad.hpp gapAfter).
    due = seconds / max(period, longest + max(50e-6, longest / 9))
    if fired < 0.9 * due - 1:
        failures.append(f'{fired} interrupts, {due:.0f} were due')
    if longest < hold:
        failures.append(
            f'its longest interrupt was {span(longest)}, not {span(hold)}')
    if turn < hold:
        failures.append(
            f'the loop\'s worst turn, {span(turn)}, is shorter than the interrupt in it')
    # Not the misses: a loop that runs from flash has millions of its own. `evicted` counts the evictions after which a
    # word that was in the cache missed; it says nothing once the counter it reads stands at its end.
    if kind == 'xip' and report.get('xip_accesses') != str(0xFFFFFFFF):
        evicted = int(report.get('evicted', 0))
        if evicted < 0.9 * fired:
            failures.append(
                f'{fired} evictions, {evicted} of them worked: the cache was not evicted')
    return failures


def judge_recovery(first, last, share):
    """The last cell without a load against the first one: the three together at least `share` of what they moved, each
    of them half of that (how three connections divide a slow link between them is not the same twice)."""
    names = ('echo', 'upload', 'download')
    moved = [(name, first[name]['bytes'], last[name]['bytes'], share / 2)
             for name in names]
    moved.append(('all three', sum(first[name]['bytes'] for name in names),
                  sum(last[name]['bytes'] for name in names), share))
    return [f'{name}: {after} bytes after the loads, {before} before them (at least {least:.0%})'
            for name, before, after, least in moved if after < least * before]


def judge_cell(cell, known):
    """Every failure of one cell's record; `known`: the image's weather (known_weather)."""
    failures = []
    for name in ('echo', 'upload', 'download'):
        if cell[name].get('error'):
            failures.append(f'{name}: {cell[name]["error"]}')
        elif not cell[name]['bytes']:
            failures.append(f'{name}: moved nothing')
    failures += judge_load(cell['load'], cell['seconds'], cell['report'])
    if not cell['before'] or not cell['after']:
        failures.append('no counters')
    else:
        moved, cell['losses'] = judge_counters(cell['before'], cell['after'],
                                               seconds_of(cell['report'].get('worst_turn')), known)
        failures += moved
    if cell['recovery'] is None:
        failures.append(f'no echo within {RECOVERY:.0f} s after the load')
    return failures


# ---- the transfers -------------------------------------------------------------------------------------------------

class Digest:
    """FNV-1a (64 bits) of the first `count` bytes of the checked stream; what was computed once is kept."""
    OFFSET, PRIME, MASK = 0xCBF29CE484222325, 0x100000001B3, (1 << 64) - 1
    STEP = 65536

    def __init__(self):
        self.marks = [self.OFFSET]
        self.slab = checked_stream.slab(self.STEP)

    def _on(self, state, offset, count):
        for byte in checked_stream.cut(self.slab, offset, count):
            state = ((state ^ byte) * self.PRIME) & self.MASK
        return state

    def of(self, count):
        whole, rest = divmod(count, self.STEP)
        while len(self.marks) <= whole:
            self.marks.append(
                self._on(self.marks[-1], (len(self.marks) - 1) * self.STEP, self.STEP))
        return self._on(self.marks[whole], whole * self.STEP, rest)


class Device:
    def __init__(self, host, echo=ECHO, sink=SINK, source=SOURCE, admin=ADMIN):
        self.host, self.echo, self.sink, self.source, self.admin_port = host, echo, sink, source, admin
        self.digest = Digest()

    def ask(self, command):
        """An admin command's reply; raises OSError when there is none."""
        return devlib.admin_strict(self.host, command, SILENCE, self.admin_port)

    def values(self, command):
        return devlib.parse(self.ask(command))

    def counters(self):
        return net_metrics.fetch(self.host, self.admin_port, SILENCE)

    def connect(self, port):
        connection = socket.create_connection(
            (self.host, port), timeout=SILENCE)
        connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        return connection


def received(connection, count):
    data = bytearray()
    while len(data) < count:
        more = connection.recv(count - len(data))
        if not more:
            raise OSError('the device closed the connection')
        data += more
    return bytes(data)


def echo(connection, until, out):
    """Blocks of the checked stream, one round trip after the other; the longest of them."""
    slab = checked_stream.slab(BLOCK)
    while time.monotonic() < until:
        began = time.monotonic()
        block = checked_stream.cut(slab, out['bytes'], BLOCK)
        connection.sendall(block)
        if received(connection, BLOCK) != block:
            raise ValueError(
                f'other bytes back in the block at {out["bytes"]}')
        out['bytes'] += BLOCK
        out['longest'] = max(out['longest'], time.monotonic() - began)


def upload(connection, until, out):
    # what is counted has left, or nearly: not the megabytes the host's own buffer would take
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
    slab = checked_stream.slab(BLOCK)
    began = time.monotonic()
    pace = UPLOAD_BYTES / max(until - began, 0.001)
    while (now := time.monotonic()) < until:
        ahead = out['bytes'] / pace - (now - began)
        if ahead > 0.002:
            time.sleep(ahead)
            continue
        connection.sendall(checked_stream.cut(slab, out['bytes'], BLOCK))
        out['bytes'] += BLOCK


def download(connection, until, out):
    while time.monotonic() < until:
        chunk = connection.recv(65536)
        if not chunk:
            raise OSError('the device closed the connection')
        wrong = checked_stream.first_wrong(chunk, out['bytes'])
        if wrong >= 0:
            raise ValueError(f'a wrong byte at {out["bytes"] + wrong}')
        out['bytes'] += len(chunk)


def transfer(work, connection, until, out):
    """One transfer's thread: what went wrong goes into its record."""
    try:
        work(connection, until, out)
    except TimeoutError:
        out['error'] = f'nothing moved for {SILENCE:.0f} s at byte {out["bytes"]}'
    except (OSError, ValueError) as error:
        out['error'] = f'{error} at byte {out["bytes"]}'


def check_upload(device, out):
    """The sink's count and digest of the upload, once everything sent has arrived."""
    give_up = time.monotonic() + SILENCE
    while True:
        sink = device.values('sink')
        count = int(sink['sink_bytes']) + (int(sink['sink_bytes_hi']) << 32)
        if count >= out['bytes']:
            break
        if time.monotonic() > give_up:
            out['error'] = f'{out["bytes"]} bytes sent, {count} arrived'
            return
        time.sleep(0.05)
    if count > out['bytes']:
        out['error'] = f'{out["bytes"]} bytes sent, {count} arrived'
    elif int(sink['sink_digest_lo']) + (int(sink['sink_digest_hi']) << 32) != device.digest.of(count):
        out['error'] = f'the digest of the {count} bytes that arrived is not that of those sent'


def recovery(device):
    """How long an echo on a new connection takes, trying until RECOVERY is over; None when none came back."""
    began = time.monotonic()
    while (left := began + RECOVERY - time.monotonic()) > 0:
        try:
            with device.connect(device.echo) as connection:
                connection.settimeout(left)
                block = checked_stream.TABLE[:BLOCK]
                connection.sendall(block)
                if received(connection, BLOCK) == block:
                    return time.monotonic() - began
        except OSError:
            pass
    return None


def started(load, seconds):
    """The admin line of a load: `for` goes in front of the priority."""
    words = load.split()
    fixed = {'watch': 1, 'hold': 3, 'xip': 2}[words[0]]
    return ' '.join(['irqload', *words[:fixed], f'{round(seconds * 1000)}ms', *words[fixed:]])


def run_cell(device, load, seconds):
    """One load and the three transfers under it: the cell's record, or the device's refusal as a string."""
    cell = {'load': load, 'seconds': seconds, 'recovery': None,
            'report': {}, 'before': {}, 'after': {}}
    for name in ('echo', 'upload', 'download'):
        cell[name] = {'bytes': 0, 'longest': 0.0, 'error': ''}
    cell['before'] = device.counters()
    device.ask('sink on')
    works = (('echo', echo, device.echo), ('upload', upload,
             device.sink), ('download', download, device.source))
    with contextlib.ExitStack() as connections:
        opened = [connections.enter_context(
            device.connect(port)) for _, _, port in works]
        answer = device.ask(started(load, seconds)).splitlines()[0]
        if not answer.startswith('irqload started'):
            return answer
        until = time.monotonic() + seconds
        threads = [threading.Thread(target=transfer, args=(work, connection, until, cell[name]), daemon=True)
                   for (name, work, _), connection in zip(works, opened)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    # The load's own end: 50 ms start delay, one more interrupt at the most; no `stop` from here.
    give_up = time.monotonic() + END
    while (report := device.values('irqload')).get('irqload') == 'running' and time.monotonic() < give_up:
        time.sleep(0.05)
    cell['report'] = report
    # judged as a failure; the next cell gets a loop of its own
    if report.get('irqload') == 'running':
        device.ask('irqload stop')
    cell['recovery'] = recovery(device)
    if not cell['upload']['error']:
        check_upload(device, cell['upload'])
    device.ask('sink off')
    cell['after'] = device.counters()
    return cell


def check_bounds(device):
    """The command refuses what it must, one job at a time, and stops when told to."""
    failures = []
    for wrong in ('hold 1001ms 5s 1s', 'hold 1ms 10ms 61s', 'hold 100us 120us 1s', 'hold 1ms 10ms 1s 16',
                  'hold 1ms 10ms 1s 2 9', 'hold 5 10 1'):
        if not (answer := device.ask(f'irqload {wrong}')).startswith('irqload refused'):
            failures.append(
                f'`irqload {wrong}` was not refused: {answer.splitlines()[0]}')
            device.ask('irqload stop')
    device.ask('irqload hold 100us 10ms 20s')
    if not device.ask('irqload watch 1s').startswith('irqload refused'):
        failures.append('a second load was taken while one runs')
    device.ask('irqload stop')
    if device.values('irqload').get('irqload') != 'done':
        failures.append('`irqload stop` did not stop it')
    return failures


def cell_line(cell):
    report = cell['report']
    turn, held = seconds_of(report.get('worst_turn')), seconds_of(
        report.get('worst_turn_held'))
    megabits = [cell[name]['bytes'] * 8 / cell['seconds']
                / 1e6 for name in ('upload', 'download')]
    return (f'{cell["load"]:<20} {span(turn):>10} {span(held):>10} {report.get("fired", "-"):>7} '
            f'{span(cell["echo"]["longest"]):>10} {megabits[0]:>7.1f} {megabits[1]:>7.1f} '
            f'{span(cell["recovery"]):>10}')


HEAD = (f'{"load":<20} {"worst turn":>10} {"of it held":>10} {"fired":>7} {"echo max":>10} {"up Mbit":>7} '
        f'{"down":>7} {"recovered":>10}')


def run(device, loads, seconds, share, record=None):
    """The whole suite: 0, 1 when something failed, 3 when the image has no `irqload`."""
    if 'irqload' not in device.values('irqload'):
        print('irqload: SKIPPED - this image has no `irqload` (build it with -DWIZNET_IRQ_LOAD=ON)')
        return 3
    failures = [f'bounds: {failure}' for failure in check_bounds(device)]
    backend = weather.backend_of(device.ask('status'))
    known = known_weather(backend, weather.load(),
                          datetime.date.today(), seconds)
    print(HEAD, flush=True)
    cells = []
    for load in ('watch', *loads, 'watch'):
        if device.values('irqload').get('irqload') == 'idle':     # check_bounds has run one
            if not cells or cells[-1]['report'].get('irqload') != 'idle':
                failures.append(
                    f'{load}: the device restarted before it: its `irqload` has forgotten the last load')
        cell = run_cell(device, load, seconds)
        if isinstance(cell, str):
            if load.startswith('xip') and 'no XIP cache' in cell:
                print(f'[SKIP] irqload {load}: {cell}')
            else:
                failures.append(f'{load}: {cell}')
            continue
        cell['failures'] = judge_cell(cell, known)
        cells.append(cell)
        print(cell_line(cell), flush=True)
        if cell.get('losses'):
            print('    ' + ', '.join(f'{name} {delta:+d}' for name,
                  delta in cell['losses'].items()), flush=True)
        for failure in cell['failures']:
            print(f'    FAIL {failure}', flush=True)
        failures += [f'{load}: {failure}' for failure in cell['failures']]
    # Not on the Linux process (it has no cache to evict): what that moves is this PC's other work as much as its own.
    if len(cells) > 1 and 'evicted' in cells[-1]['report']:
        failures += [f'recovery: {failure}' for failure in judge_recovery(
            cells[0], cells[-1], share)]
    if record:
        with open(record, 'w', encoding='utf-8') as out:
            json.dump(cells, out, indent=1)
    for failure in failures:
        print(f'[FAIL] {failure}')
    if cells:
        worst = max(cells, key=lambda cell: seconds_of(
            cell['report'].get('worst_turn')) or 0)
        print(
            f'irqload: the loop\'s worst turn {span(seconds_of(worst["report"].get("worst_turn")))} ({worst["load"]})')
    print(
        f'irqload: {"FAILED" if failures else "ok"}, {len(cells)} loads, {len(failures)} failures')
    return 1 if failures else 0


# ---- the self-test -------------------------------------------------------------------------------------------------

class MadeUpDevice:
    """The ports of a device on this machine's loopback, right but for `fault`."""

    def __init__(self, fault=''):
        self.fault = fault
        self.lock = threading.Lock()
        self.sunk, self.state = 0, Digest.OFFSET
        self.job, self.job_words, self.ends = None, [], 0.0
        self.jobs = 0
        self.moved, self.forgets = {}, False
        self.listeners = []
        self.device = Device('127.0.0.1', *(self._listen(serve) for serve in (
            self._echo, self._sink, self._source, self._admin)))

    def __enter__(self):
        return self.device

    def __exit__(self, *_):
        for listener in self.listeners:
            listener.close()

    def _listen(self, serve):
        listener = socket.create_server(('127.0.0.1', 0))
        self.listeners.append(listener)

        def accept():
            while True:
                try:
                    connection, _ = listener.accept()
                except OSError:
                    return
                threading.Thread(target=self._served, args=(
                    serve, connection), daemon=True).start()
        threading.Thread(target=accept, daemon=True).start()
        return listener.getsockname()[1]

    @staticmethod
    def _served(serve, connection):
        with connection, contextlib.suppress(OSError):
            serve(connection)

    def _bad(self, fault):
        """The fault shows from the second load on: the first cell is the measure."""
        return self.fault == fault and self.jobs > 1

    def _echo(self, connection):
        count = 0
        if self._bad('mute') and time.monotonic() > self.ends:
            return
        while data := connection.recv(65536):
            if self._bad('echo') and count > 5000:
                data = bytes([data[0] ^ 1]) + data[1:]
            count += len(data)
            if self._bad('dead'):
                return
            time.sleep(0.0005)
            connection.sendall(data)

    def _sink(self, connection):
        while data := connection.recv(65536):
            if self._bad('sink'):
                data = data[:-1] + b'\0'
            with self.lock:
                for byte in data:
                    self.state = (
                        (self.state ^ byte) * Digest.PRIME) & Digest.MASK
                self.sunk += len(data) - \
                    (100 if self._bad('sink-short') else 0)

    def _source(self, connection):
        slab, offset = checked_stream.slab(4096), 0
        while True:
            data = checked_stream.cut(slab, offset, 4096)
            if self._bad('source') and offset > 20000:
                data = checked_stream.cut(slab, offset + 1024, 4096)
            connection.sendall(data)
            offset += 4096
            slow = self.fault in ('slow-after', 'process') and self.jobs > 2
            time.sleep(0.02 if slow else 0.002)

    def _irqload(self, words):
        now = time.monotonic()
        running = self.job and now < self.ends
        if len(words) == 1:
            return 'irqload idle' if self.forgets else self._report(running)
        if words[1] == 'stop':
            self.ends = now
            return 'irqload stopped'
        if running and not self.fault == 'no-busy':
            return 'irqload refused: one is running'
        fixed = {'watch': 2, 'hold': 4, 'xip': 3}[words[1]]
        length, rest = seconds_of(words[fixed]), words[fixed + 1:]
        if words[1] == 'xip' and self.fault == 'process':
            return 'irqload refused: no XIP cache here'
        limits = [length is None or length > 60, any(int(word) > 15 for word in rest),
                  len(rest) > 1 and int(rest[1]) > 1]
        if words[1] == 'hold':
            hold, period = seconds_of(words[2]), seconds_of(words[3])
            limits += [hold is None or hold > 1 or period < hold
                       + max(50e-6, hold / 9)]
        if any(limits) and self.fault != 'no-bounds':
            return 'irqload refused: a bound'
        self.job, self.job_words = words[1], words
        self.ends = now + (length or 1) + 0.05
        if length and length < 5:
            self.jobs += 1
            self.moved['net.tcp_retransmits'] = self.moved.get(
                'net.tcp_retransmits', 0) + 3
            if self._bad('counter'):
                self.moved['net.frames_dropped_checksum'] = 1
            if self._bad('watchdog'):
                self.moved['drv.txn_stalls'] = 1
            if self._bad('aftermath'):
                self.moved['drv.stage_lost'] = 2
            if self._bad('restart'):
                self.forgets = True
            if self.fault == 'restart-once':
                self.forgets = False
        return f'irqload started {words[1]}'

    def _report(self, running):
        if self._bad('endless') and self.job != 'watch':
            running = True
        hold = seconds_of(
            self.job_words[2]) if self.job == 'hold' else 100e-6 if self.job == 'xip' else 0
        period = seconds_of(
            self.job_words[3 if self.job == 'hold' else 2]) if hold else 1
        length = seconds_of(
            self.job_words[{'hold': 4, 'xip': 3}[self.job]]) if hold else 0
        fired = 0 if self._bad('idle') else round(length / period)
        took = hold / 2 if self._bad('short') else hold
        turn = 300e-6 if self._bad('hidden') else took + 300e-6
        return '\n'.join([f'irqload {"running" if running else "done" if self.job else "idle"}', f'fired {fired}',
                          f'worst_interrupt {round(took * 1e6)}us', f'worst_turn {round(turn * 1e6)}us',
                          f'worst_turn_held {round(took * 1e6)}us', *([] if self.fault == 'process' else [
                              'xip_accesses 9000000', 'xip_misses 5000000',
                              f'evicted {0 if self._bad("cached") else fired}'])])

    def _admin(self, connection):
        line = connection.recv(1024).decode().split()
        if line[0] == 'irqload' and self.fault == 'absent':
            reply = 'usage: status | metrics'
        elif line[0] == 'irqload':
            reply = self._irqload(line)
        elif line[0] == 'sink':
            with self.lock:
                if line[1:] == ['on']:
                    self.sunk, self.state = 0, Digest.OFFSET
                reply = (f'sink_bytes {self.sunk}\nsink_bytes_hi 0\nsink_digest_lo {self.state & 0xFFFFFFFF}\n'
                         f'sink_digest_hi {self.state >> 32}')
        elif line[0] == 'metrics':
            # one reboot behind the second cell's last question: only the next load meets it
            if self.fault == 'restart-once' and self.jobs == 2:
                self.forgets = True
            values = {'net.frames_received': 5, 'net.tcp_retransmits': 0, 'net.frames_dropped_checksum': 0,
                      'drv.txn_stalls': 0, 'drv.stage_lost': 0, **self.moved}
            reply = '\n'.join(
                f'{name} {value}' for name, value in values.items())
        else:
            reply = 'usage: '
        connection.sendall((reply + '\nend\n').encode())


# A made-up device's fault, and what the suite must say of it (a number: its exit status alone).
FAULTS = [
    ('', None),
    ('absent', 3),
    ('echo', 'other bytes back'),
    ('dead', 'closed the connection'),
    ('sink', 'the digest of'),
    ('sink-short', 'bytes sent'),
    ('source', 'a wrong byte at'),
    ('counter', 'net.frames_dropped_checksum'),
    ('watchdog', 'drv.txn_stalls'),
    ('aftermath', 'drv.stage_lost'),
    ('restart', 'has forgotten the job'),
    ('restart-once', '4 loads, 1 failures'),
    ('endless', 'did not end by itself'),
    ('idle', 'interrupts, '),
    ('short', 'its longest interrupt'),
    ('mute', 'no echo within'),
    ('hidden', 'is shorter than the interrupt in it'),
    ('cached', 'the cache was not evicted'),
    ('slow-after', 'after the loads'),
    # the Linux process on a PC that got busy: no cache to evict, and its throughput is not judged
    ('process', 0),
    ('no-bounds', 'was not refused'),
    ('no-busy', 'while one runs'),
]


def self_test():
    global UPLOAD_BYTES, SILENCE, RECOVERY, END
    UPLOAD_BYTES, SILENCE, RECOVERY, END = 40_000, 1.0, 1.0, 0.5
    failures = []

    def expect(what, got, wanted):
        if got != wanted:
            failures.append(f'{what}: {got}, expected {wanted}')

    expect('250us', seconds_of('250us'), 250e-6)
    expect('no unit', seconds_of('250'), None)
    expect('the line of a hold', started('hold 5ms 20ms 2', 5),
           'irqload hold 5ms 20ms 5000ms 2')
    expect('the line of an eviction', started(
        'xip 1ms 15 0', 1.5), 'irqload xip 1ms 1500ms 15 0')
    expect('the line of a watch', started(
        'watch', 1), 'irqload watch 1000ms')
    digest = Digest()
    state = Digest.OFFSET
    for byte in checked_stream.cut(checked_stream.slab(200_000), 0, 200_000):
        state = ((state ^ byte) * Digest.PRIME) & Digest.MASK
    expect('the digest, from its marks', digest.of(200_000), state)
    # every load of the ladder is one the firmware takes: a tenth of the time left to the loop
    for load in LADDER:
        words = load.split()
        if words[0] == 'hold':
            hold, period = seconds_of(words[1]), seconds_of(words[2])
            expect(f'{load} leaves the loop its share', period
                   >= hold + max(50e-6, hold / 9), True)
    # the counters: a loss is explained, a watchdog by a turn as long as its bound, the aftermath by a watchdog
    zero = {'net.tcp_retransmits': 0, 'drv.spi_wedges': 0,
            'drv.stage_lost': 0, 'drv.rx_overflows': 0}
    # an image's weather: an entry of its traffic, of another image, of a suite that provokes it, an expired one
    today = datetime.date(2027, 1, 10)
    entries = [{'backend': backend, 'suite': suite, 'counter': counter, 'bound': 40, 'reason': 'measured',
                'measured': datetime.date(2027, 1, 2), 'expires': datetime.date(2027, 1, day)}
               for backend, suite, counter, day in (
                   ('radio', 'mixed', 'drv.sdpcm_bad_headers',
                    20), ('wire', 'mixed', 'drv.send_timeouts', 20),
                   ('radio', 'raw', 'net.frames_dropped_checksum', 20), ('radio', 'mixed', 'drv.bad', 9))]
    known = known_weather('radio', entries, today, 5.0)
    expect('the weather of an image', known, {'drv.sdpcm_bad_headers': 40})
    for what, moved, turn, failed in (
            ('nothing moved', {}, 0.001, 0),
            # what ordinary traffic moves on a board: the radio's full ring, the CH390's overflow, the LAN8651's
            ('backpressure', {'drv.tx_drops': 75, 'drv.rx_overflows': 1, 'drv.rx_reset_repeats': 1,
                              'drv.data_path': 7}, 0.001, 0),
            ('weather', {'drv.sdpcm_bad_headers': 40}, 0.001, 0),
            ('more than the weather', {'drv.sdpcm_bad_headers': 41}, 0.001, 1),
            # what weather.py passes over
            ('a chip that reset itself', {'drv.sync_losses': 1}, 1.0, 1),
            ('a lost association', {'drv.link_losses': 1}, 1.0, 1),
            ('a garbled bus', {'drv.malformed': 1,
             'drv.footer_parity': 1}, 1.0, 2),
            ('a failed request, long turn', {'drv.spi_overruns': 1, 'drv.spi_wedges': 1, 'drv.spi_align_errors': 1},
             0.05, 0),
            ('a failed request, short turn', {'drv.spi_overruns': 1, 'drv.spi_wedges': 1, 'drv.spi_align_errors': 1},
             0.001, 3),
            ('the radio\'s bus, long turn', {
             'drv.bus_failures': 2, 'drv.rx_aborts': 2}, 0.05, 0),
            ('the radio\'s bus, short turn', {
             'drv.bus_failures': 2, 'drv.rx_aborts': 2}, 0.01, 2),
            ('frames sent', {'net.frames_sent': 9}, 0.001, 0),
            ('losses', {'drv.rx_overflows': 2}, 0.001, 0),
            ('a watchdog, long turn', {'drv.txn_stalls': 1}, 0.251, 0),
            ('a watchdog, short turn', {'drv.txn_stalls': 1}, 0.249, 1),
            ('frames thrown away for nothing', {'drv.stage_lost': 3}, 1.0, 1),
            ('a checksum', {'net.frames_dropped_checksum': 1}, 1.0, 1)):
        expect(f'the counters: {what}', len(judge_counters(
            zero, {**zero, **moved}, turn, known)[0]), failed)
    # the last cell: together enough and none of them starved

    def moved(*counts):
        return {name: {'bytes': count} for name, count in zip(('echo', 'upload', 'download'), counts)}
    for what, last, failed in (
            ('as before', moved(10, 100, 100), 0),
            ('divided otherwise', moved(4, 80, 120), 0),
            ('one starved', moved(10, 25, 180), 1),
            ('all slower', moved(5, 50, 50), 1)):
        expect(f'recovered: {what}', len(judge_recovery(
            moved(10, 100, 100), last, 0.6)), failed)
    loads = ['hold 2ms 20ms 2', 'xip 5ms 15']
    # the whole suite against a device that is right, and against one a fault each; what must be in what it prints
    for fault, wanted in FAULTS:
        said = io.StringIO()
        with MadeUpDevice(fault) as device, contextlib.redirect_stdout(said):
            status = run(device, loads, 0.2, 0.6)
        text = said.getvalue()
        name = f'a device with the fault "{fault}"' if fault else 'a device that is right'
        expect(f'{name}: exit status', status, wanted if isinstance(
            wanted, int) else 1 if wanted else 0)
        if isinstance(wanted, str) and wanted not in text:
            failures.append(f'{name}: nothing says "{wanted}":\n{text}')
        if failures and not fault:
            failures.append(text)
    for failure in failures:
        print(f'net_irqload self-test: {failure}')
    print(f'net_irqload self-test: {"FAILED" if failures else "ok"}')
    return 1 if failures else 0


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('host', nargs='?')
    parser.add_argument('--seconds', type=float, default=5.0,
                        help='how long each load lasts (default 5, at most 60)')
    parser.add_argument('--load', action='append', metavar='LOAD',
                        help='"hold <length> <period> [priority [core]]" or "xip <period> [priority [core]]", '
                             'instead of the ladder')
    parser.add_argument('--recovered', type=float, default=0.6, metavar='SHARE',
                        help='what moves after the loads, as a share of before (default 0.6)')
    parser.add_argument('--json', metavar='FILE',
                        help='write every cell\'s record')
    parser.add_argument('--self-test', action='store_true')
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    if not args.host:
        parser.error('which device?')
    try:
        return run(Device(args.host), args.load or LADDER, args.seconds, args.recovered, args.json)
    except OSError as error:
        print(f'[FAIL] irqload: the device stopped answering: {error}')
        return 1


if __name__ == '__main__':
    sys.exit(main())
