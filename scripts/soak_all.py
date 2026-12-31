#!/usr/bin/env python3
"""The closing soak: every image, one after the other, each proved, judged and summed up.

    ./scripts/soak_all.py --wifi-credentials ~/.config/kvasir/wiznet_wifi.conf --dry-run    # every step, and how long
    ./scripts/soak_all.py --wifi-credentials ~/.config/kvasir/wiznet_wifi.conf              # 25 cycles of each image
    ./scripts/soak_all.py t1s_sanitize sanitize --cycles 1                                  # a trial of two
    ./scripts/soak_all.py --self-test                                                       # made-up boards

One target is: the image flashed and its identity proved (devcheck.sh with the services suite alone), soak.py for
--cycles cycles, soak_judge.py's verdict (failed runs beside resets from outside, boots, reports and panics of the
device log, malfunction counters), the sanitizer's report counter, and what the soak proposes for known/weather.txt.
All of it is in <build>/soak/<stamp>_<target>/, the words of it redacted (redact.py), with what this PC's kernel said
meanwhile (kernel.log: USB disconnects, links down; the judge prints them beside the runs); <build>/soak/<stamp>_all.txt
is the run's own line for line, for `tail -f`.

THE BOARDS. A target's prefix says which board it runs on, and each board is on a probe of its own:

    ch390  t1s  wifi    ch390_ t1s_ wifi_    what the build tree says (`just set-probe`): a Kvasir probe, by its serial
                                             number (usb:) or its address (host:), or a J-Link
    w5500               (none) dual_         the J-Link `EDU`

--probe BOARD=NAME names another J-Link. The W5500 board carries a Kvasir probe's own firmware: its targets go on with
flash_over_probe.py, and at the end the probe is put back (install_ab.py) and asked. A board behind that very probe
therefore comes first, and never runs beside the W5500 board. --parallel soaks all the other boards at a time; without
it one target runs at a time, whatever the boards.

THE PROBES' DEBUG WIRE. The Kvasir probes on the network (PROBE_PAGES) have a page with swd.parity_errors and
swd.sample_*: it is noted at the start, every hour, before an image goes over the W5500 board's probe firmware, and at
the end. No parity error is expected and a sample margin of `ok`; anything else is said (`LOOK:`) and in the summary
again. It stops nothing and changes no verdict, and neither does a page that does not answer. Nothing here looks for a
probe by asking the network: every board that hears such a question counts it (net.udp_dropped_no_socket), so a tree
that names a probe by its name, or none, is refused.

IT DOES NOT START while a build runs in the tree, another soak or battery runs, somebody's log printer or J-Link tool
holds a board it needs, a bench link is up (net_host_link), a weather entry it needs has expired or will before the
end, the raw suites' helper is not installed, or a credentials file is missing or unusable for a radio image. Nothing
is stopped or taken down: it says what is in the way. Every image is built before the first soak - and never during
one: the printer follows the image.

STOPPING. Interrupt it once (or close its terminal, unless it runs under nohup): the running suite is finished, the
target judged, the printer it started ended, the probe put back, and the targets left are printed with the command for
them. Twice: the running suite is killed first.

Exit status: 0 every target passed; 1 one failed; 2 none failed, but one is not proved (inconclusive, stopped, not
run); 4 refused to start.
"""
import argparse
import collections
import contextlib
import datetime
import fcntl
import hashlib
import http.client
import io
import json
import os
import pathlib
import re
import shlex
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import typing
import urllib.request

import redact
import soak
import soak_judge
import weather
import wifi_settings
from find_board import BOARD_OF

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent
TARGETS = ('ch390_sanitize', 't1s_sanitize',
           'wifi_sanitize', 'sanitize', 'dual_sanitize')
CYCLES = 25
W5500_JLINK = 'EDU'
# The Kvasir probe the W5500 board is when none of its images runs.
W5500_PROBE = 'DB80AB55'
# ... and its address then: it is asked over the cable its own suites need; its USB cable may be off.
W5500_PROBE_HOST = '10.42.0.137'
# The Kvasir probes on the network, by serial number: where their page is.
PROBE_PAGES = {W5500_PROBE: W5500_PROBE_HOST, 'EA152DAC': '192.168.1.229'}
# The debug port an RP2350 behind that probe answers with, when the probe was put back and looks.
TARGET_DPIDR = '4C013477'
# A cycle's time, first and later ones: soaks of 2026-11-24 .. 2026-12-14 (9 to 95 cycles; BOARD_RUNS.md step 6).
Minutes = collections.namedtuple('Minutes', 'first later')
MEASURED = {'ch390': Minutes(17.8, 15.2), 't1s': Minutes(17.0, 14.5), 'wifi': Minutes(16.5, 14.0),
            'wired': Minutes(17.7, 15.3), 'dual': Minutes(17.9, 15.3)}
# What those records do not have, a guess: limits and the two stack checks, one suite of the image's own (t1s, portal),
# and a target's setup.
SUITES_SINCE = datetime.timedelta(seconds=15)
OWN_SUITE = datetime.timedelta(minutes=1)
SETUP = datetime.timedelta(minutes=5)

PASS, FAIL, INCONCLUSIVE, NOT_RUN = 'PASS', 'FAIL', 'INCONCLUSIVE', 'NOT RUN'
REFUSED = 4


# ---- What runs on this PC --------------------------------------------------------------------------------------------

class Process(typing.NamedTuple):
    pid: int
    argv: list
    cwd: str

    @property
    def name(self):
        return pathlib.Path(self.argv[0]).name

    def option(self, name):
        """The value of `--name value` or `--name=value`, or None."""
        for index, word in enumerate(self.argv):
            if word == name and index + 1 < len(self.argv):
                return self.argv[index + 1]
            if word.startswith(name + '='):
                return word.partition('=')[2]
        return None


def processes(proc=pathlib.Path('/proc')):
    """Every process that has a command line, this one and the ones that started it left out."""
    found, parents = [], {}
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = [word.decode('utf-8', 'replace')
                    for word in (entry / 'cmdline').read_bytes().split(b'\0')[:-1]]
            parents[int(entry.name)] = int(
                (entry / 'stat').read_text().rpartition(')')[2].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        cwd = ''
        with contextlib.suppress(OSError):
            cwd = os.readlink(entry / 'cwd')
        if argv and argv[0]:
            found.append(Process(int(entry.name), argv, cwd))
    own, pid = set(), os.getpid()
    while pid and pid not in own:
        own.add(pid)
        pid = parents.get(pid, 0)
    return [process for process in found if process.pid not in own]


BUILD_TOOLS = {'ninja', 'cmake', 'make', 'ctest'}
JLINK_TOOLS = {'JLinkExe', 'JLinkGDBServer',
               'JLinkGDBServerCLExe', 'JLinkRTTClient', 'openocd'}
# A battery on a board, by script.
BATTERIES = {'soak.py', 'soak_all.py', 'soak_runner.sh',
             'devcheck.sh', 'run_all.sh', 'devcycle.sh', 'net_soak.py'}


def runs_script(process):
    """The battery a process is, or None: `python3 -B scripts/soak.py ...` is, an editor with that file open is not."""
    if process.name in BATTERIES:
        return process.name
    if re.match(r'(python[\d.]*|bash|sh|dash)$', process.name):
        for word in process.argv[1:]:
            if not word.startswith('-'):
                name = pathlib.Path(word).name
                return name if name in BATTERIES else None
    return None


# ---- The plan --------------------------------------------------------------------------------------------------------

class Probe(typing.NamedTuple):
    kvasir: bool
    # a Kvasir probe's serial number, or its address where PROBE_PAGES has none for it; a J-Link's nickname or serial
    # number; '': whichever is found
    name: str

    def __str__(self):
        return f'the {"Kvasir probe" if self.kvasir else "J-Link"} {self.name or "(whichever is found)"}'


class Target(typing.NamedTuple):
    name: str
    backend: str
    board: str
    probe: Probe

    @property
    def jlink(self):
        return None if self.probe.kvasir else self.probe.name

    @property
    def behind_the_w5500(self):
        """Reached through the Kvasir probe that the W5500 board is."""
        return self.probe == Probe(True, W5500_PROBE)


class Refusal(Exception):
    """Why nothing is started: one line a reason."""

    def __init__(self, *reasons):
        super().__init__('\n'.join(reasons))
        self.reasons = list(reasons)


def printer_probe(printer):
    """The probe a log printer's options name."""
    if printer.option('--backend') != 'probe':
        return Probe(False, printer.option('--probe') or '')
    if not printer.option('--usb_probe') and (host := printer.option('--host')):
        address = host.partition(':')[0] if host.count(
            ':') == 1 else host      # with its port, or IPv6
        return Probe(True, next((serial for serial, page in PROBE_PAGES.items() if page == address), address))
    serial = printer.option('--usb_probe') or ''
    return Probe(True, '' if serial == 'any' else serial.upper())


def tree_probe(build, target):
    """The probe the tree has a target's board on; None when the target is not built."""
    try:
        words = (build / f'{target}.printer_args').read_text().splitlines()
    except OSError:
        return None
    return printer_probe(Process(0, ['', *words], ''))


def make_plan(names, jlinks, build):
    """The targets with their boards and probes, in the order they run. `jlinks`: a board's J-Link, where one
    is named."""
    targets, wrong = [], []
    for name in names:
        backend = weather.backend_of(f'build x {name}/x y\n')
        # Without a known variant at its end `backend_of` leaves the name whole, and that is no board.
        if backend not in BOARD_OF or (backend != 'wired' and not name.startswith(backend + '_')):
            wrong.append(
                f'{name}: no image of a known board (ch390_, t1s_, wifi_, dual_ or none, and a variant)')
            continue
        if name in (target.name for target in targets):
            wrong.append(f'{name} is named twice')
            continue
        board, probe = BOARD_OF[backend], tree_probe(build, name)
        if probe is None:
            wrong.append(
                f'{name}: {build} has no {name}.printer_args - configure the tree')
            continue
        jlink = jlinks.get(board) or (W5500_JLINK if board == 'w5500' else '')
        if probe.kvasir and jlink:
            wrong.append(f'{name}: the tree has it on {probe}, not on the J-Link {jlink} - '
                         f'`just set-probe jlink {board}` first')
        elif not (jlink or probe.name):
            wrong.append(f'{name}: nothing says which probe its board is on - `just set-probe usb:<serial> {board}` or '
                         f'host:<address> (a name would be searched for on the network, and every board that hears the '
                         f'question counts it), or --probe {board}=NAME for a J-Link')
        else:
            targets.append(Target(name, backend, board,
                           Probe(False, jlink) if jlink else probe))
    boards = collections.defaultdict(set)
    for target in targets:
        boards[target.probe].add(target.board)
    wrong += [f'{" and ".join(sorted(on_it))} are both on {probe}: one probe holds one board'
              for probe, on_it in boards.items() if len(on_it) > 1]
    if wrong:
        raise Refusal(*wrong)
    if any(target.behind_the_w5500 for target in targets):
        # stable: the order given, within a board
        targets.sort(key=lambda target: target.board == 'w5500')
    return targets


def lanes(targets, parallel):
    """What runs side by side: a list of targets each. A board behind the W5500 board shares its lane."""
    side_by_side = collections.defaultdict(list)
    for target in targets:
        side_by_side[('w5500' if target.behind_the_w5500 else target.board) if parallel else ''].append(
            target)
    return list(side_by_side.values())


def soak_suites(backend):
    """The suites a soak of this image runs, when the raw helper is installed and faults are compiled in."""
    return [suite.name for suite in soak.SUITES if not suite.backends or backend in suite.backends]


def estimate(target, cycles, build):
    """(how long a target takes, where that is from)."""
    first, later = [], []
    # <date>_<time>_<target>: `sanitize` is not `dual_sanitize`
    records = [record for record in sorted((build / 'soak').glob(f'*_{target.name}/results.jsonl'))
               if record.parent.name.split('_', 2)[-1] == target.name]
    for record in records[-4:]:
        for line in record.read_text(errors='replace').splitlines():
            with contextlib.suppress(ValueError):
                entry = json.loads(line)
                # A cycle that was cut short, or of few suites, says nothing about a whole one.
                if entry.get('kind') == 'cycle' and entry.get('duration', 0) > 600:
                    (first if entry['cycle'] == 1 else later).append(
                        entry['duration'])
    if first and later:
        one, more = (datetime.timedelta(seconds=statistics.median(values))
                     for values in (first, later))
        source = f'{len(first)} soak(s) in {build / "soak"}'
    else:
        one, more = (datetime.timedelta(minutes=minutes)
                     for minutes in MEASURED[target.backend])
        source = 'soaks of 2026-11-24 to 12-14'
    since = SUITES_SINCE + OWN_SUITE * \
        sum(target.backend in suite.backends for suite in soak.SUITES)
    return SETUP + one + more * (cycles - 1) + since * cycles, source


def show(duration):
    minutes = round(duration.total_seconds() / 60)
    return f'{minutes // 60} h {minutes % 60:02d} min'


# ---- What is in the way ----------------------------------------------------------------------------------------------

def in_the_way(targets, build, running, today, last_day, entries, links):
    """Every reason not to start, as lines. `links` is what net_host_link status says, None without that tool."""
    out = []
    build = str(build.resolve())
    names = {target.name for target in targets}
    needed_probes = {target.probe for target in targets}
    # flash_over_probe.py and the way back need the probe's own board to be nobody's.
    if any(target.board == 'w5500' for target in targets):
        needed_probes.add(Probe(True, W5500_PROBE))

    def in_tree(process, word=''):
        path = os.path.normpath(os.path.join(process.cwd, word))
        return path == build or path.startswith(build + '/')

    for process in running:
        who = f'pid {process.pid}'
        inside = in_tree(process) or any(
            in_tree(process, word) for word in process.argv[1:])
        if process.name in BUILD_TOOLS and inside:
            out.append(
                f'{who}: a build runs in {build} ({process.name}) - wait for it')
        battery = runs_script(process)
        if battery:
            out.append(f'{who}: {battery} runs already')
        if process.name in JLINK_TOOLS and not all(probe.kvasir for probe in needed_probes):
            out.append(f'{who}: {process.name} has a J-Link open')
        if process.name != 'uc_log_printer':
            continue
        window = 'headless' if '--disable_ui' in process.argv else 'with a window'
        log_dir, held = process.option(
            '--log_dir') or '', printer_probe(process)
        if not held.kvasir and process.option('--host'):
            continue                # a J-Link on the network: none of these boards
        if any(probe.kvasir == held.kvasir and held.name in ('', probe.name) for probe in needed_probes):
            out.append(f'{who}: a log printer ({window}) holds {held}')
        elif log_dir and pathlib.Path(process.cwd, log_dir).name in names and log_dir.startswith(build):
            out.append(
                f'{who}: a log printer ({window}) serves {pathlib.Path(log_dir).name}')
    if links is not None and 'nothing is up' not in links:
        out.append(
            f'a bench link is up: {" / ".join(links.split())[:200]} - sudo -n net_host_link down <name>')
    needed = {(target.backend, suite)
              for target in targets for suite in soak_suites(target.backend)}
    for entry in entries:
        if 'malformed' in entry:
            out.append(f'known/weather.txt line {entry["line"]} is no entry')
            continue
        holds = [(b, s) for b, s in needed if entry['backend']
                 in ('*', b) and entry['suite'].partition('/')[0] in ('*', s)]
        # The horizon is counted from the day of the check: only an end can come between.
        why = weather.excuses(entry, today) or (f'expires {entry["expires"]}, before the soak ends'
                                                if entry['expires'] < last_day else None)
        if holds and why:
            out.append(f'known/weather.txt line {entry["line"]} ({entry["backend"]} {entry["suite"]} '
                       f'{entry["counter"]}): {why}')
    return out


def unlisted(target, entries):
    """The suites of a target no weather entry names: every watched counter has to stay at 0 there. Not those that are
    held to another suite's entries as well. An entry for `*` is one counter's, and names no suite."""
    named = {entry['suite'] for entry in entries
             if 'malformed' not in entry and entry['backend'] in ('*', target.backend)}
    named |= weather.INJECTING | weather.READING
    return [suite for suite in soak_suites(target.backend) if suite not in named]


# ---- Running it ------------------------------------------------------------------------------------------------------

class Step(typing.NamedTuple):
    what: str
    argv: list
    log: str = ''                   # in the soak's directory
    env: dict = {}
    within: datetime.timedelta = datetime.timedelta(minutes=10)
    # A step that fails is tried again until this long after its first start: a board that boots, a probe just let go.
    again_for: datetime.timedelta = datetime.timedelta()
    leaves_a_printer: bool = False  # also when it fails


KERNEL_LOG = 'kernel.log'


def probe_page(address):
    """The `<key> <value>` lines of a Kvasir probe's status. OSError when there is none."""
    # an opener of its own: no proxy of the environment
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f'http://{address}/status', timeout=5) as answer:
        text = answer.read(65536).decode(errors='replace')
    return dict(line.split(' ', 1) for line in text.splitlines() if ' ' in line)


class DebugWire:
    """What the Kvasir probes on the network say of their debug wire, noted over a run. It only informs."""
    SAMPLE = ('margin', 'delay_cycles', 'window_cycles')

    def __init__(self, page, say):
        self.page, self.say = page, say
        self.last = {}              # serial -> (parity errors, uptime in us)
        self.margin = {}            # serial -> the margin that was said last, None for a good one
        self.counted = collections.Counter()    # parity errors while it was watched
        self.looks = collections.Counter()
        self.pages = collections.Counter()
        self.silent = collections.Counter()
        self.guard = threading.Lock()

    def note(self, when):
        with self.guard:
            for serial, address in PROBE_PAGES.items():
                try:
                    text, looks = self.read(serial, self.page(address))
                    self.pages[serial] += 1
                except (OSError, KeyError, ValueError, http.client.HTTPException) as error:
                    # the W5500 board has no page while an image of its own runs
                    self.silent[serial] += 1
                    text, looks = f'no page ({type(error).__name__}: {error})', [
                    ]
                self.looks[serial] += len(looks)
                self.say(f'probe {serial} ({address}), {when}: {text}' +
                         ''.join(f' - LOOK: {look}' for look in looks))

    def begins_again(self, serial):
        """Its firmware is put back: the next page's counters are new ones, and so is its clock."""
        with self.guard:
            self.last[serial] = (0, 0)

    def read(self, serial, page):
        """(the note, what is not as expected)."""
        # all of it first: a page that lacks one leaves no trace
        errors, uptime = int(page['swd.parity_errors']), int(
            page['probe.uptime_us'])
        sample = {name: page[f'swd.sample_{name}'] for name in self.SAMPLE}
        attached = page['target.attached'] == '1'
        looks = []
        before, was_up = self.last.get(serial, (0, 0))
        if serial not in self.last:
            if errors:
                looks.append(f'{errors} parity error(s) from before this run')
        else:
            if uptime < was_up:
                looks.append('it started again, its counters with it')
                before = 0
            if errors > before:
                looks.append(f'{errors - before} new parity error(s)')
                self.counted[serial] += errors - before
        self.last[serial] = errors, uptime
        # `none`: no sample point was looked for yet, right for a probe nobody has attached to
        good = sample['margin'] == 'ok' or (
            sample['margin'] == 'none' and not attached)
        margin = None if good else sample['margin']
        # once, not every hour of a probe that is so
        if margin and margin != self.margin.get(serial):
            looks.append(f'sample margin {margin}')
        self.margin[serial] = margin
        return (f'swd.parity_errors {errors}, swd.sample_* ' + ' '.join(f'{k} {v}' for k, v in sample.items())
                + f' at {page["target.swclk_khz"]} kHz'), looks

    def hourly(self, ended, every):
        """Until `ended` (an Event) is set."""
        while not ended.wait(every.total_seconds()):
            self.note('on the way')

    def summary(self):
        self.say("the probes' debug wire (no verdict):")
        for serial in PROBE_PAGES:
            self.say(f'  {serial}: {self.counted[serial]} parity error(s) in {self.pages[serial]} note(s), '
                     f'{self.silent[serial]} without a page'
                     + (f' - LOOK: {self.looks[serial]} remark(s) above' if self.looks[serial] else ''))


class Tools(typing.NamedTuple):
    """Where everything is. The self-test has made-up ones."""
    repo: pathlib.Path
    build: pathlib.Path
    build_lock: pathlib.Path
    # The way back to the probe firmware is tried again for so long: the J-Link just let go, the probe booting.
    patience: datetime.timedelta = datetime.timedelta(minutes=1)
    pause: datetime.timedelta = datetime.timedelta(seconds=2)
    page: typing.Callable = probe_page
    probes_every: datetime.timedelta = datetime.timedelta(hours=1)

    @property
    def probe_tools(self):
        return self.repo.parent / 'plans' / 'kvasir_probe'

    @property
    def probe_config(self):
        return self.repo.parent / 'kvasir_probe' / 'build' / 'clang' / 'probe_config'

    def python(self, script, *args):
        return [sys.executable, '-B', str(self.repo / 'scripts' / script), *map(str, args)]

    def bench(self, what, target, log, *args):
        """kvasir_bench.py of the SDK this tree builds with (kvasir-probe.sh knows which), on the target's own probe:
        the tree may name another board's, and a printer it had to start would sit on that."""
        return Step(what, ['bash', '-c', '. "$0" && kvasir_bench "$@"', str(self.repo / 'kvasir-probe.sh'), *args,
                           str(self.build), target.name, *self.jlink(target)], log)

    @staticmethod
    def jlink(target):
        return ['--jlink', target.jlink] if target.jlink else []

    def build_all(self, targets):
        return Step('build every image, once', ['nice', 'cmake', '--build', str(self.build), '--target',
                                                *(target.name for target in targets), 'uc_log_printer'],
                    within=datetime.timedelta(hours=2))

    def setup(self, target, credentials):
        steps = []
        if target.board == 'w5500':
            steps.append(Step('flash over the probe firmware, slot B erased',
                              [sys.executable, '-B', str(self.probe_tools / 'flash_over_probe.py'), str(self.build),
                               target.name, '--probe', target.jlink], 'flash_over_probe.log'))
        steps.append(Step('flash, prove the running image, services',
                          [str(self.repo / 'scripts' / 'devcheck.sh'), target.name, '--skip-host', '--only', 'services',
                           *self.jlink(target), *self.wifi(target, credentials)], 'devcheck.log',
                          within=datetime.timedelta(minutes=30), leaves_a_printer=True))
        return steps

    def soak(self, target, host, cycles, out, credentials):
        return Step(f'soak, {cycles} cycles', self.python('soak.py', host, '--cycles', cycles, '--outdir', out,
                                                          *self.wifi(target, credentials)), 'soak.out',
                    {'DEVICE_LOG_TARGET': target.name}, datetime.timedelta(minutes=40) * cycles)

    @staticmethod
    def kernel_log(since):
        return Step("this PC's kernel log of its span", ['journalctl', '-k', '-o', 'short-iso-precise', '--no-pager',
                                                         '--since', since], KERNEL_LOG)

    def judge(self, target, out, kernel_log):
        return Step('verdict: runs, resets, boots, reports, counters',
                    self.python('soak_judge.py', out, '--build', self.build, '--target', target.name,
                                *(['--kernel-log', kernel_log] if kernel_log else [])), 'judge.txt')

    def reports(self, target):
        return self.bench('sanitizer reports (3 = there are some)', target, 'ub.txt', 'ub')

    def proposal(self, out):
        return Step('what it proposes for known/weather.txt', self.python('weather.py', 'record', '--changes', out),
                    'weather_proposal.txt')

    def stop_printer(self, target):
        return self.bench('end the log printer devcheck.sh started', target, 'printer_stop.txt', 'printer', 'stop')

    def put_probe_back(self, target, a_board_behind):
        look = [str(self.probe_config), '--host', W5500_PROBE_HOST,
                *(['--attach'] if a_board_behind else [])]
        return [Step('the probe firmware back onto the W5500 board',
                     [sys.executable, '-B', str(self.probe_tools / 'install_ab.py'), '--probe', target.jlink,
                      '--install'], 'install_ab.log', again_for=self.patience),
                Step('ask the probe' + (f', which has to find the board behind it (DPIDR 0x{TARGET_DPIDR.lower()})'
                                        if a_board_behind else ''), look, 'probe_config.log',
                     again_for=self.patience)]

    @staticmethod
    def wifi(target, credentials):
        return ['--wifi-credentials', str(credentials)] if target.backend == 'wifi' else []


# An address in the caller's environment would send every suite to one board.
NOT_HANDED_DOWN = ('DEVICE_IP', 'DEVICE_LOG_TARGET', 'WIZNET_BUILD_DIR')
ANSI = re.compile(r'\x1b\[[0-9;]*m')
# What this program reads out of soak.py's output and soak_judge.py's: how a cycle ended, the boots nobody planned.
CYCLE = re.compile(r'  (cycle \d+ (?:clean|\d+ failure|device unreachable).*)')
BOOTS = re.compile(
    r'^  boots: .*, (\d+) from outside .*, (\d+) of its own', re.M)


def digest(path):
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


class Result(typing.NamedTuple):
    verdict: str
    detail: str
    cycles: int = 0


class Runner:
    def __init__(self, tools, cycles, credentials, redactor, stamp):
        self.tools = tools
        self.cycles = cycles
        self.credentials = credentials
        self.redactor = redactor
        self.stamp = stamp
        self.results = {}
        self.stops = 0
        self.soaking = {}           # target name -> soak.py's Popen
        self.guard = threading.RLock()
        # Flashing is one at a time, two boards or not: devcheck.sh has one build log for the machine.
        self.setting_up = threading.Lock()
        self.status = (tools.build / 'soak' / f'{stamp}_all.txt')
        self.status.parent.mkdir(parents=True, exist_ok=True)
        self.wire = DebugWire(tools.page, self.say)

    def say(self, text):
        line = f'{datetime.datetime.now():%F %T} {self.redactor(text)}'
        with self.guard:
            # a terminal that was closed is no reason to leave the boards
            with contextlib.suppress(OSError):
                print(line, flush=True)
            with self.status.open('a') as out:
                out.write(line + '\n')

    def request_stop(self, *_):
        """The first ends the run behind the suite that is running, the second kills that suite (soak.py does both)."""
        self.stops += 1
        for child in list(self.soaking.values()):
            if child.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    child.send_signal(signal.SIGINT)

    def execute(self, step, out=None, soaking=None):
        """The step's exit status and its (redacted) output. In a session of its own: an interrupt from the terminal
        is this program's to pass on, and the log printer a step starts must outlive it."""
        env = {name: value for name, value in os.environ.items()
               if name not in NOT_HANDED_DOWN}
        env.update(step.env, BUILD_DIR=str(self.tools.build),
                   WIZNET_BUILD_DIR=str(self.tools.build))
        lines = []

        def heard(line):
            lines.append(line)
            if soaking and (cycle := CYCLE.match(ANSI.sub('', line))):
                self.say(f'{soaking}: {cycle[1]}')

        with contextlib.ExitStack() as stack:
            log = stack.enter_context(
                (out / step.log).open('w')) if out and step.log else io.StringIO()
            try:
                child = subprocess.Popen(step.argv, cwd=self.tools.repo, env=env, stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
            except OSError as error:
                log.write(f'could not run: {error}\n')
                return -1, str(error)
            copying = threading.Thread(target=redact.copy, daemon=True,
                                       args=(child.stdout, log, self.redactor, heard))
            copying.start()
            if soaking:
                self.soaking[soaking] = child
                if self.stops:      # asked for while the child was being started
                    child.send_signal(signal.SIGINT)
            try:
                status = child.wait(step.within.total_seconds())
            except subprocess.TimeoutExpired:
                self.end_group(child)
                status = -9
                lines.append(f'ended after {show(step.within)}\n')
            finally:
                self.soaking.pop(soaking, None)
            # A log printer that inherits the pipe keeps it open: the child's own words are there at once.
            copying.join(5)
        return status, ANSI.sub('', ''.join(lines))

    @staticmethod
    def end_group(child):
        """A step that hangs, with all it started: its suite would go on and talk to the next target's board."""
        for number in (signal.SIGTERM, signal.SIGKILL):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, number)
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(20)
                return

    def until_it_works(self, step, out):
        """`execute`, again while the step fails and its time for that is not over."""
        end = time.monotonic() + step.again_for.total_seconds()
        while True:
            status, said = self.execute(step, out)
            if not status or time.monotonic() >= end:
                return status, said
            time.sleep(self.tools.pause.total_seconds())

    def build(self, targets):
        """Every image, before anything soaks. The machine's build lock is held for this one call."""
        step = self.tools.build_all(targets)
        self.say(f'build: {" ".join(target.name for target in targets)}')
        with self.tools.build_lock.open('a') as lock:
            # In a thread: somebody's build can hold it for long, and an interrupt has to be heard meanwhile.
            waiting = threading.Thread(target=fcntl.flock, args=(
                lock.fileno(), fcntl.LOCK_EX), daemon=True)
            waiting.start()
            while waiting.is_alive():
                if self.stops:
                    raise Refusal(
                        'stopped while it waited for the build lock: nothing was built or flashed')
                waiting.join(0.5)
            status, said = self.execute(step)
        if status:
            errors = [line for line in said.splitlines(
            ) if 'error' in line.lower()] or said.splitlines()[-3:]
            raise Refusal(
                f'the images do not build (exit {status}): ' + ' | '.join(errors[:3]))

    def new_directory(self, target):
        """<build>/soak/<stamp>_<target>, the name soak_judge.py and the estimate read; never an earlier run's."""
        while True:
            out = self.tools.build / 'soak' / \
                f'{datetime.datetime.now():%Y%m%d_%H%M%S}_{target.name}'
            try:
                out.mkdir(parents=True)
                return out
            except FileExistsError:
                time.sleep(0.1)     # a run of this very second

    def one(self, target):
        """A target from its flash to its verdict."""
        out = self.new_directory(target)
        started = []
        try:
            return self.flash_and_soak(target, out, started)
        finally:
            # Whatever came of it: devcheck.sh leaves its printer when it fails too, and that holds the probe the next
            # target - or the way back - needs. Before that step a printer of this target is somebody else's.
            if any(step.leaves_a_printer for step in started):
                status, said = self.execute(
                    self.tools.stop_printer(target), out)
                if status:
                    self.say(
                        f'{target.name}: ending its log printer: exit {status}: {said.strip()[-200:]}')

    def flash_and_soak(self, target, out, started):
        said = ''
        with self.setting_up:
            if self.stops:          # while the other board was set up
                return Result(NOT_RUN, 'stopped before its flash')
            self.say(
                f'{target.name}: flash and identity, on {target.probe} -> {out}')
            if target.board == 'w5500':     # its counters go with the probe firmware
                self.wire.note(
                    f'before {target.name} goes over the probe firmware')
            for step in self.tools.setup(target, self.credentials):
                started.append(step)
                status, said = self.execute(step, out)
                if status:
                    why = [line.strip() for line in said.splitlines()
                           if 'FAILED' in line or 'refused' in line]
                    return Result(NOT_RUN, f'{step.what}: exit {status}{": " + why[-1] if why else ""} ({step.log})')
        hosts = re.findall(r'^  board at (\S+)$', said, re.M)
        if not hosts or 'identity matches' not in said:
            return Result(NOT_RUN, 'devcheck.sh passed without proving the image (devcheck.log)')
        elf = self.tools.build / f'{target.name}.elf'
        image = digest(elf)
        if self.stops:
            return Result(NOT_RUN, 'stopped before its soak')
        return self.soak(target, hosts[-1], out, elf, image)

    def soak(self, target, host, out, elf, image):
        self.say(f'{target.name}: {self.cycles} cycles on {host}')
        began = time.time()
        status, said = self.execute(self.tools.soak(
            target, host, self.cycles, out, self.credentials), out, target.name)
        records = self.records(out)
        # The whole ones: not the one a stop cut short, nor one the board did not answer in.
        done = sum(record.get('kind') == 'cycle' and soak.is_whole(record)
                   for record in records)
        judged, verdict = self.execute(self.tools.judge(
            target, out, self.kernel_log(target, out, began)), out)
        ub, reports = self.execute(self.tools.reports(target), out)
        _, proposal = self.execute(self.tools.proposal(out), out)
        new = [line for line in proposal.splitlines() if ' measured=' in line]
        first = (verdict.splitlines() or ['no verdict'])[0].strip()
        detail = f'{done}/{self.cycles} cycles; {first}'
        boots = BOOTS.search(verdict)
        if boots and any(map(int, boots.groups())):
            detail += f'; {boots[1]} reset(s) from outside, {boots[2]} boot(s) of its own'
        wrong = []
        if ub == 3:
            wrong.append('sanitizer reports (ub.txt)')
        if judged == 1:
            wrong.append('the judge (judge.txt)')
        unsure = []
        if judged not in (0, 1):
            unsure.append(f'the judge says neither (exit {judged})')
        if ub not in (0, 3):
            unsure.append(
                f'the report counter was not read (exit {ub}): {reports.strip()[-120:]}')
        if done < self.cycles:
            unsure.append('stopped before its last cycle' if self.stops else f'soak.py ended early (exit {status}): '
                          + ' '.join(said.splitlines()[-1:]))
        elif never := [suite for suite in soak_suites(target.backend)
                       if suite not in {record.get('suite') for record in records}]:
            unsure.append(
                f'suites that never ran: {" ".join(never)} (soak.out says why)')
        elif status and not wrong and judged == 0:
            # What the judge lets pass and soak.py does not: a cycle whose counters could not be read. Neither the
            # firmware's failure nor a proof. A run voided by a reset from outside is the judge's: its limit holds.
            own = [line.strip()
                   for line in said.splitlines() if 'VERDICT:' in line]
            if not own or soak_judge.EXCUSED not in verdict:
                unsure.append(
                    f'soak.py itself does not pass it (exit {status}): {own[-1] if own else "see soak.out"}')
        if digest(elf) != image:
            unsure.append(
                f'{elf.name} was built again while it soaked: the printer lost the image')
        if new:
            detail += f'; {len(new)} weather proposal(s)'
        if wrong or unsure:
            detail += ' - ' + '; '.join(wrong + unsure)
        return Result(FAIL if wrong else INCONCLUSIVE if unsure else PASS, detail, done)

    def kernel_log(self, target, out, began):
        """The file with what the kernel said since then. It only informs: without one that is said, and None."""
        status, said = self.execute(self.tools.kernel_log(
            f'@{began - soak_judge.DISTURBED_SECONDS:.0f}'), out)
        try:
            soak_judge.read_kernel_log(out / KERNEL_LOG)
        except argparse.ArgumentTypeError as error:
            status = status or error
        if status:
            self.say(
                f'{target.name}: judged without a kernel log (journalctl: {status}): {said.strip()[-200:]}')
            return None
        return out / KERNEL_LOG

    @staticmethod
    def records(out):
        found = []
        with contextlib.suppress(OSError):
            for line in (out / 'results.jsonl').read_text().splitlines():
                with contextlib.suppress(ValueError):
                    found.append(json.loads(line))
        return found

    def lane(self, targets):
        for target in targets:
            if self.stops:
                return
            try:
                result = self.one(target)
            except Exception as error:      # noqa: BLE001 - the next target and the way back still have to run
                result = Result(NOT_RUN, f'{type(error).__name__}: {error}')
            self.results[target.name] = result
            self.say(f'{target.name}: {result.verdict} - {result.detail}')

    def probe_back(self, targets):
        """The probe firmware onto the board it was taken from. True when the probe answered as it should."""
        w5500 = next(
            (target for target in targets if target.board == 'w5500'), None)
        if w5500 is None:
            return True
        out = self.tools.build / 'soak' / f'{self.stamp}_probe'
        out.mkdir(parents=True, exist_ok=True)
        on_it = any(target.behind_the_w5500 for target in targets)
        for step in self.tools.put_probe_back(w5500, on_it):
            self.say(step.what)
            status, said = self.until_it_works(step, out)
            if not status and 'install_ab.py' in ' '.join(step.argv):
                self.wire.begins_again(W5500_PROBE)
            if status:
                self.say(
                    f'THE PROBE IS NOT BACK: exit {status} ({out / step.log}): {said.strip()[-200:]}')
                return False
        if on_it and TARGET_DPIDR not in said.upper():
            self.say(
                f'the probe answers, but does not find the board behind it: {said.strip()[-200:]}')
            return False
        return True

    def run(self, targets, side_by_side, put_back):
        self.build(targets)
        self.wire.note('at the start')
        ended = threading.Event()
        noting = threading.Thread(target=self.wire.hourly, args=(
            ended, self.tools.probes_every), daemon=True)
        noting.start()
        try:
            back = self.every_lane(targets, side_by_side, put_back)
        finally:
            ended.set()
            # a note that has begun: not behind the last one
            noting.join(30)
        self.wire.note('at the end')
        return self.summary(targets, back)

    def every_lane(self, targets, side_by_side, put_back):
        """Every lane to its end, then the way back. True when the probe is as it was."""
        threads = [threading.Thread(target=self.lane, args=(lane,))
                   for lane in side_by_side]
        for thread in threads:
            thread.start()
        for thread in threads:
            while thread.is_alive():        # in steps: a signal handler runs between them
                thread.join(0.5)
        # Asked for or not, whatever happened to the soaks: the probe is other work's tool.
        w5500_touched = any(
            target.board == 'w5500' and target.name in self.results for target in targets)
        return self.probe_back(targets) if put_back and w5500_touched else True

    def summary(self, targets, back):
        self.say('')
        self.wire.summary()
        for target in targets:
            result = self.results.get(target.name, Result(NOT_RUN, ''))
            self.say(
                f'  {result.verdict:<13} {target.name:<16} {result.detail}')
        left = [target.name for target in targets
                if self.results.get(target.name, Result(NOT_RUN, '')).verdict in (NOT_RUN, INCONCLUSIVE)]
        if left:
            self.say(f'left: {" ".join(left)}')
            self.say(f'  ./scripts/soak_all.py {" ".join(left)} --cycles {self.cycles}'
                     + (f' --wifi-credentials {shlex.quote(str(self.credentials))}' if self.credentials else ''))
        verdicts = {result.verdict for result in self.results.values()}
        return 1 if FAIL in verdicts else 2 if left or not back else 0


def bench_links():
    """What `net_host_link status` says; None without that tool. A question it does not answer is a link that may be
    up."""
    try:
        done = subprocess.run(['sudo', '-n', 'net_host_link', 'status'],
                              capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as error:
        return f'net_host_link status: {error}'
    said = done.stdout + done.stderr
    if done.returncode and 'not found' in said:
        return None
    return said if not done.returncode else f'net_host_link status said (exit {done.returncode}): {said}'


def dry_run(targets, side_by_side, tools, options, entries, problems, last_day):
    """Every step, how long each target takes, and what would keep it from starting now."""
    def show_step(step):
        env = ''.join(f'{name}={shlex.quote(value)} ' for name,
                      value in step.env.items())
        print(f'  {step.what}:\n      {env}{shlex.join(step.argv)}')

    print(
        f'soak_all: {options.cycles} cycles of {", ".join(target.name for target in targets)}')
    print(f'\nchecked at the start: no build in {tools.build}, no battery, printer or J-Link tool on these boards, '
          f'the weather valid to {last_day}, and\n      sudo -n net_host_link status')
    print('\nonce, holding the machine\'s build lock')
    show_step(tools.build_all(targets))
    print(f'\nat the start, every {show(tools.probes_every)}, before a flash over the probe firmware, and at the end\n'
          "  the probes' debug wire, noted from\n      "
          + ' '.join(f'http://{address}/ ({serial})' for serial, address in PROBE_PAGES.items()))
    longest = datetime.timedelta()
    for number, lane in enumerate(side_by_side, 1):
        total = datetime.timedelta()
        if len(side_by_side) > 1:
            print(
                f'\nside by side {number}: {" ".join(target.name for target in lane)}')
        for target in lane:
            took, source = estimate(target, options.cycles, tools.build)
            total += took
            out = tools.build / 'soak' / f'<stamp>_{target.name}'
            print(
                f'\n{target.name}: the {target.board} board on {target.probe}, about {show(took)} (from {source})')
            for step in tools.setup(target, options.wifi_credentials):
                show_step(step)
            show_step(tools.soak(target, '<board>', options.cycles,
                      out, options.wifi_credentials))
            print(f'      suites: {" ".join(soak_suites(target.backend))}')
            if target.backend in soak.NOT_IN_A_SOAK:
                print(
                    f'      not in a soak - {soak.NOT_IN_A_SOAK[target.backend]}')
            missing = unlisted(target, entries)
            if missing:
                print(f'      no weather entry for {", ".join(missing)}: any drop or repair counter that moves there '
                      'fails the soak')
            for step in (tools.kernel_log('@<its start>'), tools.judge(target, out, out / KERNEL_LOG),
                         tools.reports(target), tools.proposal(out), tools.stop_printer(target)):
                show_step(step)
        print(
            f'\n{"these" if len(side_by_side) > 1 else "all"} together: about {show(total)}')
        longest = max(longest, total)
    if not options.leave_image and any(target.board == 'w5500' for target in targets):
        print('\nat the end, also after a stop')
        w5500 = next(target for target in targets if target.board == 'w5500')
        for step in tools.put_probe_back(
                w5500, any(target.behind_the_w5500 for target in targets)):
            show_step(step)
    print(
        f'\nready about {datetime.datetime.now() + longest:%a %F %H:%M} if it starts now')
    for line in problems:
        print(f'IN THE WAY  {line}')
    return REFUSED if problems else 0


def start(options, tools, *, running=processes, links=bench_links, raw=soak.raw_available, entries=None, today=None,
          runner=None):
    """The whole program behind the options. Its questions to the machine are arguments: the self-test answers them."""
    today = today or datetime.date.today()
    entries = weather.load() if entries is None else entries
    try:
        jlinks = dict(word.split('=', 1) for word in options.probe)
        if set(jlinks) - set(BOARD_OF.values()):
            raise ValueError
    except ValueError:
        raise Refusal(
            f'--probe is BOARD=NAME, BOARD one of {" ".join(sorted(set(BOARD_OF.values())))}') from None
    targets = make_plan(options.targets or list(TARGETS), jlinks, tools.build)
    side_by_side = lanes(targets, options.parallel)
    redactor = redact.Redactor()
    problems = []
    if any(target.backend == 'wifi' for target in targets):
        if not options.wifi_credentials:
            problems.append('a radio image without --wifi-credentials FILE: the board has no network, and nothing says '
                            'which names to leave out of the logs')
    if options.wifi_credentials:
        try:
            redactor = redact.Redactor.of_file(options.wifi_credentials)
        except wifi_settings.CredentialsError as error:
            problems.append(str(error))
    if any(target.board == 'w5500' for target in targets):
        needed = [tools.probe_tools / 'flash_over_probe.py']
        if not options.leave_image:
            needed += [tools.probe_tools / 'install_ab.py', tools.probe_config]
        problems += [f'{path} is missing' for path in needed if not path.exists()]
    if not raw():
        problems.append(f'no {soak.RAW_HELPER}: the raw suites would be missing in every soak '
                        '(sudo ./scripts/enable_raw_tests.sh, once)')
    length = max(sum((estimate(target, options.cycles, tools.build)[0] for target in lane), datetime.timedelta())
                 for lane in side_by_side)
    last_day = (datetime.datetime.combine(
        today, datetime.datetime.now().time()) + length).date()
    # The dry run asks root's tool nothing; it says that a run will.
    problems += in_the_way(targets, tools.build, running(), today, last_day, entries,
                           None if options.dry_run else links())
    if options.dry_run:
        return dry_run(targets, side_by_side, tools, options, entries, problems, last_day)
    if problems:
        raise Refusal(*problems)
    runner = (runner or Runner)(tools, options.cycles, options.wifi_credentials, redactor,
                                f'{datetime.datetime.now():%Y%m%d_%H%M%S}')
    # Under nohup a closed terminal is ignored, and stays so: that run is meant to outlive it.
    hangup = [] if signal.getsignal(signal.SIGHUP) == signal.SIG_IGN else [
        signal.SIGHUP]
    before = {number: signal.signal(number, runner.request_stop)
              for number in (signal.SIGINT, signal.SIGTERM, *hangup)}
    try:
        return runner.run(targets, side_by_side, not options.leave_image)
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def arguments():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('targets', nargs='*',
                        help=f'the images (default: {" ".join(TARGETS)})')
    parser.add_argument('--cycles', type=int, default=CYCLES,
                        help=f'cycles of each image (default {CYCLES})')
    parser.add_argument('--build', type=pathlib.Path, default=REPO /
                        'build', help='the build tree (default: build)')
    parser.add_argument('--probe', action='append', default=[], metavar='BOARD=NAME',
                        help='the J-Link a board is on (nickname or serial number), over what the tree says')
    parser.add_argument('--parallel', action='store_true',
                        help='every board at the same time, each on a probe of its own')
    parser.add_argument('--wifi-credentials', type=pathlib.Path, metavar='FILE',
                        help='the radio\'s networks (scripts/wifi_settings.py; mode 600); needed for a wifi_ target')
    parser.add_argument('--leave-image', action='store_true',
                        help='do not put the probe firmware back onto the W5500 board at the end')
    parser.add_argument('--dry-run', action='store_true',
                        help='print every step and how long it takes, run nothing')
    parser.add_argument('--self-test', action='store_true',
                        help='against made-up boards and tools')
    return parser


def main():
    parser = arguments()
    options = parser.parse_args()
    if options.self_test:
        import soak_all_test
        return soak_all_test.run()
    if options.cycles < 1:
        parser.error('--cycles: at least one')
    if options.wifi_credentials:
        options.wifi_credentials = options.wifi_credentials.expanduser().absolute()
    tools = Tools(REPO, options.build.absolute(), pathlib.Path(
        '~/.cache/kvasir_build.lock').expanduser())
    try:
        return start(options, tools)
    except Refusal as refusal:
        for reason in refusal.reasons:
            print(f'soak_all: refused - {reason}', file=sys.stderr)
        return REFUSED


if __name__ == '__main__':
    sys.exit(main())
