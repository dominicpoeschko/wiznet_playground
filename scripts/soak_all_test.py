"""soak_all.py against made-up boards: its tools are stand-ins that write down how they were called.

    ./scripts/soak_all.py --self-test        # or this file itself: the same

No probe, printer, link or board is touched, and nothing outside a temporary directory is read, the process table and
the weather list included - but for the text of the scripts a soak starts, which is searched for a search for probes.
"""
import argparse
import contextlib
import datetime
import fcntl
import io
import json
import os
import http.server
import pathlib
import re
import signal
import sys
import tempfile
import threading
import time

import redact
import soak_all
import weather

# Every stand-in is this program; its file name says which one it is, behaviour.json what goes wrong.
STAND_IN = '''#!{python}
import json, os, pathlib, signal, sys, time
top = pathlib.Path({top!r})
role, args = pathlib.Path(sys.argv[0]).name, sys.argv[1:]
behaviour = json.loads((top / 'behaviour.json').read_text())

def operand(option):
    return args[args.index(option) + 1] if option in args else None

def note(**more):
    with (top / 'calls.jsonl').open('a') as out:
        out.write(json.dumps(dict(role=role, args=args, jlink=operand('--jlink'),
                                  log=os.environ.get('DEVICE_LOG_TARGET'), address=os.environ.get('DEVICE_IP'),
                                  **more)) + '\\n')

def status(name):
    return behaviour.get(role, {{}}).get(name, 0)

if role in ('devcheck.sh', 'flash_over_probe.py'):
    alone = top / 'setting_up'
    crowd = alone.exists()
    alone.touch()
    time.sleep(behaviour.get('setup_s', 0))
    alone.unlink(missing_ok=True)
    if crowd:
        (top / 'two_at_once').touch()
if role == 'devcheck.sh':
    print('the station joins "Corner Shop"')
    if status(args[0]):
        print('\\x1b[31mFAILED at step 5: flash failed\\x1b[0m')
    else:
        print('  board at ' + behaviour.get('at', {{}}).get(args[0], '192.0.2.5'))
        if args[0] != behaviour.get('unproved'):
            print('  \\x1b[32midentity matches - the tests below run against the new image\\x1b[0m')
    note()
    sys.exit(status(args[0]))
if role == 'journalctl' and not behaviour.get('no_kernel'):
    print('2026-12-22T10:00:00.000001+01:00 pc kernel: usb 1-5: USB disconnect, device number 2')
    print('2026-12-22T10:00:00.000002+01:00 pc kernel: wlan0: left "Corner Shop"')
if role == 'soak.py':
    began = time.time()
    stop = []
    signal.signal(signal.SIGINT, lambda *_: stop.append(1))
    out = pathlib.Path(args[args.index('--outdir') + 1])
    target = os.environ['DEVICE_LOG_TARGET']
    (top / ('soaks_' + target)).touch()
    # Until the other board soaks too, if it is to; given up only when it does not come at all.
    until = time.monotonic() + behaviour.get('meet_s', 0)
    while not (met := (top / 'they_met').exists() or len(list(top.glob('soaks_*'))) > 1) and time.monotonic() < until:
        time.sleep(0.01)
    if met:
        (top / 'they_met').touch()
    print('config: Corner Shop, made-up-phrase', flush=True)
    done = 0
    with (out / 'results.jsonl').open('w') as results:
        for suite in json.loads((top / 'suites.json').read_text())[target]:
            if suite not in behaviour.get('lost', ()):
                results.write(json.dumps(dict(kind='run', cycle=1, suite=suite)) + '\\n')
        while done < int(args[args.index('--cycles') + 1]) and not stop:
            (top / 'soaking').write_text(target)
            time.sleep(behaviour.get('cycle_s', 0))
            done += 1
            results.write(json.dumps(dict(kind='cycle', cycle=done, ok=True, duration=1.0,
                                          cut=behaviour.get('cut') == target)) + '\\n')
            print('      malfunction counter moved during mixed: drv.rx_stalls +1')
            print(f'  \\x1b[31mcycle {{done}} 1 failure(s)\\x1b[0m in 0h17m53s: mixed, drv.rx_stalls +1', flush=True)
    if status(target):
        print('  VERDICT: FAIL - 1 suite run(s) failed')
    if behaviour.get('rebuilt') == target:
        (top / 'fw/build' / (target + '.elf')).write_text('another image')
    (top / ('soaks_' + target)).unlink()
    note(met=met, began=began)
    sys.exit(status(target))
if role == 'soak_judge.py':
    target = args[args.index('--target') + 1]
    note()
    print('VERDICT: ' + {{0: 'PASS', 1: 'FAIL', 2: 'INCONCLUSIVE'}}[status(target)] + '  (' + target + ')')
    if behaviour.get('excused') == target:
        print('  ' + {excused!r})
    print('  boots: 2 planned, {{}} from outside (0 of them between runs), {{}} of its own'.format(
        *behaviour.get('boots', (0, 0))))
    sys.exit(status(target))
if role == 'weather.py':
    print('t1s faults net.tcp_dup_acks 3 measured=2026-12-14 expires=2027-03-14 # max 2/run x1.5  (new)')
if role == 'probe_config':
    print('probe 0000ABCD, build "x"')
    print(behaviour.get('found', 'DPIDR 0x4c013477'))
note()
calls = [json.loads(line)['role'] for line in (top / 'calls.jsonl').read_text().splitlines()]
if calls.count(role) <= behaviour.get('fails_at_first', {{}}).get(role, 0):
    sys.exit(3)
sys.exit(status(args[2]) if role == 'kvasir_bench' and args[0] == 'ub' else status('exit'))
'''

TODAY = datetime.date(2026, 12, 22)


def on_kvasir(serial):
    return ('--backend', 'probe', '--usb_probe', serial)


# A tree as `just set-probe` leaves it: a Kvasir probe each, the W5500 board on whatever J-Link the tree names.
PROBES = {'ch390': on_kvasir('0000C390'), 't1s': on_kvasir(
    '00000715'), 'wifi': on_kvasir('00000F1F')}


def page(errors=0, uptime=1, margin='ok', attached=1, **other):
    """A probe's page, as soak_all.probe_page gives it."""
    return {'swd.parity_errors': str(errors), 'probe.uptime_us': str(uptime), 'target.attached': str(attached),
            'target.swclk_khz': '50000', 'swd.sample_margin': margin, 'swd.sample_delay_cycles': '5',
            'swd.sample_window_cycles': '3', **other}


class Bench:
    """A made-up kvasir_work with a firmware, its build tree and the probe's tools."""

    def __init__(self, top, **probes):
        self.top = pathlib.Path(top)
        self.build = self.top / 'fw/build'
        self.tools = soak_all.Tools(self.top / 'fw', self.build, self.top / 'build.lock',
                                    patience=datetime.timedelta(seconds=0.5), pause=datetime.timedelta(seconds=0.1),
                                    page=lambda _: page())
        text = STAND_IN.format(python=sys.executable, top=str(
            self.top), excused=soak_all.soak_judge.EXCUSED)
        for path in ('fw/scripts/devcheck.sh', 'fw/scripts/soak.py', 'fw/scripts/soak_judge.py',
                     'fw/scripts/weather.py', 'fw/scripts/kvasir_bench', 'bin/cmake', 'bin/journalctl',
                     'plans/kvasir_probe/flash_over_probe.py', 'plans/kvasir_probe/install_ab.py',
                     'kvasir_probe/build/clang/probe_config'):
            file = self.top / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text)
            file.chmod(0o755)
        (self.top / 'fw/kvasir-probe.sh').write_text(
            f'kvasir_bench() {{ "{self.top}/fw/scripts/kvasir_bench" "$@"; }}\n')
        self.build.mkdir()
        for target in soak_all.TARGETS:
            on = {**PROBES, **probes}.get(
                target.split('_')[0], ('--probe', 'Base Black'))
            (self.build / f'{target}.printer_args').write_text(
                '\n'.join(('--device', 'X', *on)) + '\n')
            (self.build / f'{target}.elf').write_text('image ' + target)
        (self.top / 'suites.json').write_text(json.dumps(
            {name: soak_all.soak_suites(weather.backend_of(f'build x {name}/x y\n')) for name in soak_all.TARGETS}))
        self.networks = self.top / 'networks.conf'
        self.networks.write_text(
            'WIZNET_WIFI_SSID=Corner Shop\nWIZNET_WIFI_PASSPHRASE=made-up-phrase\n')
        self.networks.chmod(0o600)
        self.behave()

    def behave(self, **behaviour):
        (self.top / 'behaviour.json').write_text(json.dumps(behaviour))
        (self.top / 'calls.jsonl').write_text('')

    @property
    def calls(self):
        return [json.loads(line) for line in (self.top / 'calls.jsonl').read_text().splitlines()]

    def names(self):
        """The calls, short: `devcheck.sh t1s_sanitize`."""
        out = []
        for call in self.calls:
            target = [word for word in call['args']
                      if word in soak_all.TARGETS] or [call['log'] or '']
            out.append(' '.join(filter(None, (call['role'], call['args'][0] if call['role'] == 'kvasir_bench' else '',
                                              '' if call['role'] == 'cmake' else target[0]))))
        return out

    def start(self, *words, credentials=True, **questions):
        """(exit status or the refusal's reasons, what was printed)."""
        options = soak_all.arguments().parse_args(
            [*words, '--build', str(self.build)])
        options.wifi_credentials = self.networks if credentials else None
        asked = {'running': list, 'links': lambda: 'nothing is up\n',
                 'raw': lambda: True, 'entries': [], 'today': TODAY, **questions}
        said = io.StringIO()
        path = os.environ['PATH']
        os.environ.update(PATH=f'{self.top}/bin:{path}',
                          DEVICE_IP='192.0.2.99')
        try:
            with contextlib.redirect_stdout(said):
                return soak_all.start(options, self.tools, **asked), said.getvalue()
        except soak_all.Refusal as refusal:
            return refusal.reasons, said.getvalue()
        finally:
            os.environ['PATH'] = path
            del os.environ['DEVICE_IP']


def made_up_process(proc, pid, argv, cwd='/'):
    entry = proc / str(pid)
    entry.mkdir(parents=True)
    (entry / 'cmdline').write_bytes(b''.join(word.encode() + b'\0' for word in argv))
    (entry / 'stat').write_text(f'{pid} (a) name) S 1 1 1')
    (entry / 'cwd').symlink_to(cwd)


def entry(expires, backend='t1s', suite='mixed'):
    return {'line': 7, 'backend': backend, 'suite': suite, 'counter': 'net.tcp_dup_acks', 'bound': 3,
            'measured': TODAY, 'expires': expires, 'reason': 'x'}


def run():
    failures = []

    def expect(what, got, wanted):
        if got != wanted:
            failures.append(f'{what}: {got!r}, expected {wanted!r}')

    def says(what, text, *parts):
        for part in parts:
            if part not in str(text):
                failures.append(
                    f'{what}: {part!r} is not in {str(text)[-1500:]!r}')

    def bench(**more):
        return Bench(stack.enter_context(tempfile.TemporaryDirectory()), **more)

    with contextlib.ExitStack() as stack:
        a_whole_run(bench(), expect, says)
        what_goes_wrong(bench(), expect, says)
        a_stop(bench(), expect, says)
        side_by_side(bench(), expect, says)
        which_probe(bench(t1s=on_kvasir(soak_all.W5500_PROBE)), expect, says)
        what_is_in_the_way(
            bench(t1s=('--probe', 'Base Black')), expect, says)
        a_dry_run(bench(), expect, says)
        the_debug_wire(bench(), expect, says)
        a_page(expect)
        nobody_searches(bench(), expect)
    for line in failures:
        print(f'soak_all: {line}')
    print(f'soak_all: {"FAILED" if failures else "ok"} (self-test)')
    return 1 if failures else 0


def a_whole_run(bench, expect, says):
    where = {target: f'192.0.2.{number}' for number,
             target in enumerate(soak_all.TARGETS, 10)}
    bench.behave(at=where)
    status, said = bench.start('--cycles', '2')
    expect('every target passes', status, 0)
    per = ['devcheck.sh {}', 'soak.py {}', 'journalctl', 'soak_judge.py {}', 'kvasir_bench ub {}', 'weather.py',
           'kvasir_bench printer {}']
    wanted = ['cmake']
    for target in soak_all.TARGETS:
        w5500 = target in ('sanitize', 'dual_sanitize')
        wanted += [step.format(target)
                   for step in (['flash_over_probe.py {}'] if w5500 else []) + per]
    expect('the steps, and the probe firmware back at the end', bench.names(),
           [*wanted, 'install_ab.py', 'probe_config'])
    calls = bench.calls
    expect('every image is built in one call', [word for word in calls[0]['args'] if word in soak_all.TARGETS],
           list(soak_all.TARGETS))
    checks = [call for call in calls if call['role'] == 'devcheck.sh']
    expect('the W5500 board\'s own J-Link, and only that one named', [call['jlink'] for call in checks],
           [None] * 3 + ['EDU'] * 2)
    expect('never the caller\'s address', {
           call['address'] for call in calls}, {None})
    expect('... for the bench tool too, whatever the tree says',
           {call['jlink'] for call in calls if call['role'] == 'kvasir_bench'
            and {'sanitize', 'dual_sanitize'} & set(call['args'])}, {'EDU'})
    expect('the flash over the probe names it', [call['args'][-2:] for call in calls
                                                 if call['role'] == 'flash_over_probe.py'], [['--probe', 'EDU']] * 2)
    expect('each soak goes to the board devcheck.sh found for its image',
           {call['log']: call['args'][0] for call in calls if call['role'] == 'soak.py'}, where)
    expect('cycles, not seconds', {tuple(call['args'][1:3]) for call in calls if call['role'] == 'soak.py'},
           {('--cycles', '2')})
    expect('the credentials file to the radio\'s two steps only',
           [call['role'] for call in calls if '--wifi-credentials' in call['args']], ['devcheck.sh', 'soak.py'])
    given = [call['args'][-1] for call in calls if call['role']
             == 'soak_judge.py' and '--kernel-log' in call['args']]
    expect('each judge has the kernel log beside its own results', given, [
        str(pathlib.Path(call['args'][0]) / 'kernel.log') for call in calls if call['role'] == 'soak_judge.py'])
    expect('... which is there', all('USB disconnect' in pathlib.Path(
        path).read_text() for path in given), True)
    logs = [path for path in (
        bench.build / 'soak').rglob('*') if path.is_file()]
    raw = [path.name for path in logs if 'Corner' in path.read_text()
           or 'made-up' in path.read_text()]
    expect('no log names a network or its passphrase', raw, [])
    expect('... and they were written', sum('<network>' in path.read_text()
           for path in logs) >= 10, True)
    says('the summary', said, 'PASS          dual_sanitize',
         '2/2 cycles', '1 weather proposal(s)')
    expect('one line a finished cycle, as it ends',
           [line[20:]
               for line in said.splitlines() if ' t1s_sanitize: cycle' in line],
           [f't1s_sanitize: cycle {n} 1 failure(s) in 0h17m53s: mixed, drv.rx_stalls +1' for n in (1, 2)])
    expect('no reset, no word about one', 'from outside' in said, False)
    status, said = bench.start(
        'wifi_sanitize', '--cycles', '1', '--leave-image')
    expect('a run without the W5500 board leaves the probe alone',
           'install_ab.py' in bench.names()[-8:], False)


def what_goes_wrong(bench, expect, says):
    bench.behave(**{'devcheck.sh': {'t1s_sanitize': 1}, 'soak_judge.py': {'ch390_sanitize': 1}},
                 unproved='wifi_sanitize', rebuilt='sanitize')
    status, said = bench.start('--cycles', '1')
    expect('one that fails fails the run', status, 1)
    says('each its own verdict', said, 'FAIL          ch390_sanitize', 'NOT RUN       t1s_sanitize',
         'FAILED at step 5: flash failed', 'NOT RUN       wifi_sanitize', 'without proving the image',
         'INCONCLUSIVE  sanitize', 'built again while it soaked', 'PASS          dual_sanitize',
         'left: t1s_sanitize wifi_sanitize sanitize\n')
    expect('no soak of an image that is not proved', [name for name in bench.names() if name.startswith('soak.py')],
           ['soak.py ch390_sanitize', 'soak.py sanitize', 'soak.py dual_sanitize'])
    expect('the printer a failed devcheck.sh leaves is ended before the next target is flashed',
           [name for name in bench.names() if 't1s' in name],
           ['devcheck.sh t1s_sanitize', 'kvasir_bench printer t1s_sanitize'])
    bench.behave(**{'flash_over_probe.py': {'exit': 1}})
    bench.start('sanitize', '--cycles', '1')
    expect('a flash that failed before devcheck.sh: no printer is ours to end',
           [name for name in bench.names() if 'printer' in name or 'devcheck' in name], [])
    bench.behave(**{'soak.py': {'t1s_sanitize': 1}})
    status, said = bench.start('t1s_sanitize', '--cycles', '1')
    expect('soak.py fails what the judge passes: not proved', status, 2)
    says('... with its reason', said, 'INCONCLUSIVE',
         'VERDICT: FAIL - 1 suite run(s) failed')
    bench.behave(excused='t1s_sanitize', **{'soak.py': {'t1s_sanitize': 1}})
    expect('... but for what the judge says a reset from outside did', bench.start(
        't1s_sanitize', '--cycles', '1')[0], 0)
    bench.behave(cut='t1s_sanitize')
    status, said = bench.start('t1s_sanitize', '--cycles', '1')
    says('a cycle that was cut short is none',
         said, 'INCONCLUSIVE', '0/1 cycles')
    bench.behave(cycle_s=1)
    bench.start('t1s_sanitize', '--cycles', '1')
    since = [float(call['args'][-1].removeprefix('@'))
             for call in bench.calls if call['role'] == 'journalctl']
    began = [call['began']
             for call in bench.calls if call['role'] == 'soak.py']
    expect("the kernel log is the soak's span, from a little before it", [
        4.4 <= start - at < 60 for at, start in zip(since, began, strict=True)], [True])
    for trouble in ({'journalctl': {'exit': 1}}, {'no_kernel': True}):
        bench.behave(**trouble)
        status, said = bench.start('t1s_sanitize', '--cycles', '1')
        expect(f'no kernel log to read {trouble}: judged all the same', (status, [
            '--kernel-log' in call['args'] for call in bench.calls if call['role'] == 'soak_judge.py']), (0, [False]))
        says('... and said', said,
             't1s_sanitize: judged without a kernel log (journalctl: ')
    bench.behave(boots=(3, 0))
    _, said = bench.start('t1s_sanitize', '--cycles', '1')
    says('resets from outside are in the summary of a soak that passes',
         said.splitlines()[-1], 'PASS          t1s_sanitize', '3 reset(s) from outside, 0 boot(s) of its own')
    bench.behave(lost=['faults', 'raw'])
    status, said = bench.start('t1s_sanitize', '--cycles', '1')
    expect('a soak without two of its suites proves nothing', status, 2)
    says('... and names them', said, 'suites that never ran: faults raw')
    bench.behave(kvasir_bench={'t1s_sanitize': 3})
    status, said = bench.start('t1s_sanitize', '--cycles', '1')
    expect('a sanitizer report fails a soak the judge passed', status, 1)
    says('... and says so', said, 'sanitizer reports (ub.txt)')
    bench.behave(cmake={'exit': 1})
    refused, _ = bench.start('t1s_sanitize')
    says('images that do not build', refused, 'do not build')
    expect('... nothing is flashed', bench.names(), ['cmake'])
    bench.behave(**{'install_ab.py': {'exit': 1}})
    status, said = bench.start('sanitize', '--cycles', '1')
    expect('a probe that is not back is no success', status, 2)
    says('... and is said', said, 'THE PROBE IS NOT BACK')
    bench.behave(fails_at_first={'install_ab.py': 1, 'probe_config': 2})
    # However long three tries take on a busy machine.
    bench.tools = bench.tools._replace(patience=datetime.timedelta(minutes=5))
    status, said = bench.start('sanitize', '--cycles', '1')
    expect('one that needs a moment to come back is back', (status, bench.names()[-5:]),
           (0, ['install_ab.py'] * 2 + ['probe_config'] * 3))
    hangs(bench, expect)


def hangs(bench, expect):
    """A step past its time goes with everything it started."""
    pids = bench.top / 'pids'
    runner = soak_all.Runner(bench.tools, 1, None,
                             redact.Redactor(), 'hanging')
    status, _ = runner.execute(soak_all.Step(
        'x', ['bash', '-c', f'sleep 60 & echo $! > "{pids}"; wait'], within=datetime.timedelta(seconds=0.5)))
    grandchild = pathlib.Path('/proc', pids.read_text().strip(), 'stat')
    until = time.monotonic() + 10
    while time.monotonic() < until and (alive := grandchild.exists() and ') Z' not in grandchild.read_text()):
        time.sleep(0.01)
    expect('a step that hangs', (status, alive), (-9, False))


def a_stop(bench, expect, says):
    bench.behave(cycle_s=0.05)

    def stop_when(there, number):
        until = time.monotonic() + 30
        while time.monotonic() < until and not list(bench.top.glob(there)):
            time.sleep(0.01)
        os.kill(os.getpid(), number)

    def stop_soon(there, number=signal.SIGINT):
        threading.Thread(target=stop_when, args=(
            there, number), daemon=True).start()

    with bench.tools.build_lock.open('a') as somebody:
        fcntl.flock(somebody, fcntl.LOCK_EX)
        # its first word
        stop_soon('fw/build/soak/*_all.txt')
        says('while somebody builds', bench.start(
            'sanitize')[0], 'waited for the build lock')
    expect('... nothing ran', bench.names(), [])
    was = signal.getsignal(signal.SIGHUP)
    for handler, cycles, wanted in ((signal.default_int_handler, 500, 2), (signal.SIG_IGN, 20, 0)):
        signal.signal(signal.SIGHUP, handler)
        stop_soon('soaking', signal.SIGHUP)
        status, said = bench.start('t1s_sanitize', '--cycles', str(cycles))
        expect(f'a terminal that is closed, {handler}', (status, bench.names()[-1]),
               (wanted, 'kvasir_bench printer t1s_sanitize'))
        (bench.top / 'soaking').unlink()
    signal.signal(signal.SIGHUP, was)
    bench.behave(cycle_s=0.05)
    stop_soon('soaking')
    status, said = bench.start('sanitize', 't1s_sanitize', '--cycles', '500')
    expect('a stop is no pass', status, 2)
    expect('soak.py ends by itself, the target is judged, its printer ended, the probe put back', bench.names()[2:],
           ['devcheck.sh sanitize', 'soak.py sanitize', 'journalctl', 'soak_judge.py sanitize',
            'kvasir_bench ub sanitize', 'weather.py', 'kvasir_bench printer sanitize', 'install_ab.py', 'probe_config'])
    says('what is left', said, 'stopped before its last cycle', 'left: sanitize t1s_sanitize',
         './scripts/soak_all.py sanitize t1s_sanitize --cycles 500')


def side_by_side(bench, expect, says):
    def met():
        return [call['met'] for call in bench.calls if call['role'] == 'soak.py']

    status, _ = bench.start('t1s_sanitize', 'sanitize', '--cycles', '2')
    expect('two boards, one after the other',
           (status, met()), (0, [False, False]))
    bench.behave(meet_s=30, setup_s=0.2)
    status, _ = bench.start('t1s_sanitize', 'sanitize',
                            '--cycles', '2', '--parallel')
    expect('--parallel: at the same time', (status, True in met()), (0, True))
    expect('... but flashed one at a time',
           (bench.top / 'two_at_once').exists(), False)
    _, said = bench.start('t1s_sanitize', 'sanitize',
                          '--parallel', '--dry-run')
    says('... the dry run says so', said,
         'side by side 1: t1s_sanitize', 'side by side 2: sanitize')
    _, said = bench.start('--parallel', '--dry-run')
    says('... the whole soak is a lane for each board', said, 'side by side 1: ch390_sanitize\n',
         'side by side 2: t1s_sanitize\n', 'side by side 3: wifi_sanitize\n',
         'side by side 4: sanitize dual_sanitize\n', 'the t1s board on the Kvasir probe 00000715',
         'the w5500 board on the J-Link EDU')


def which_probe(bench, expect, says):
    """The T1S board is behind the very probe the W5500 board is."""
    status, _ = bench.start('sanitize', 't1s_sanitize', '--cycles', '1')
    soaks = [name for name in bench.names() if name.startswith('soak.py')]
    expect('what is behind the probe comes before the probe\'s own board', (status, soaks),
           (0, ['soak.py t1s_sanitize', 'soak.py sanitize']))
    expect('the probe is asked for its target', bench.calls[-1]['args'],
           ['--host', soak_all.W5500_PROBE_HOST, '--attach'])
    _, said = bench.start('sanitize', 't1s_sanitize',
                          'wifi_sanitize', '--parallel', '--dry-run')
    says('... and never beside it', said,
         'side by side 1: t1s_sanitize sanitize\n', 'side by side 2: wifi_sanitize\n')
    bench.behave(found='nothing answers on the target\'s debug port')
    status, said = bench.start('t1s_sanitize', 'sanitize', '--cycles', '1')
    expect('a probe that finds no target is no success', status, 2)
    says('... and is said', said, 'does not find the board behind it')
    bench.behave()
    says('a J-Link for a board the tree has on a Kvasir probe', bench.start(
        't1s_sanitize', '--probe', 't1s=Base Black')[0], 'the tree has it on the Kvasir probe', 'set-probe jlink t1s')
    says('a board that is none', bench.start(
        't1s_sanitize', '--probe', 'pico2w=EDU')[0], 'BOARD one of ch390 t1s w5500 wifi')
    args = bench.build / 'wifi_sanitize.printer_args'
    for what, on, wanted in (
            ('two boards on one probe', on_kvasir(soak_all.W5500_PROBE),
             f't1s and wifi are both on the Kvasir probe {soak_all.W5500_PROBE}'),
            ('two boards on one J-Link', ('--probe', 'EDU'),
             'w5500 and wifi are both on the J-Link EDU'),
            ('a Kvasir probe without its serial', on_kvasir(
                'any'), 'nothing says which probe'),
            ('a J-Link without its name', (), 'nothing says which probe')):
        args.write_text('\n'.join(('--device', 'X', *on)) + '\n')
        says(what, bench.start('t1s_sanitize', 'wifi_sanitize',
             'sanitize')[0], wanted)
    args.write_text('\n'.join(('--device', 'X', *on_kvasir('any'))) + '\n')
    says('... a J-Link named for it does not help', bench.start('wifi_sanitize', '--probe', 'wifi=Base Black')[0],
         'the tree has it on')
    for what, on in (('a Kvasir probe by its name, which the network would be asked for',
                      ('--backend', 'probe', '--probe', 'kvasir-probe-00000f1f')),
                     ('... or none', ('--backend', 'probe'))):
        args.write_text('\n'.join(('--device', 'X', *on)) + '\n')
        says(what, bench.start('wifi_sanitize')[
             0], 'nothing says which probe', 'searched for on the network')
    for host, name in ((soak_all.W5500_PROBE_HOST, soak_all.W5500_PROBE), ('192.0.2.7', '192.0.2.7'),
                       (soak_all.W5500_PROBE_HOST + ':4000', soak_all.W5500_PROBE), ('2001:db8::7', '2001:db8::7')):
        args.write_text('\n'.join(('--device', 'X', '--host',
                        host, '--backend', 'probe')) + '\n')
        expect(f'a Kvasir probe at its address {host}', soak_all.make_plan(['wifi_sanitize'], {}, bench.build)[0].probe,
               soak_all.Probe(True, name))
    args.write_text('\n'.join(('--device', 'X', '--backend',
                    'probe', '--host', soak_all.W5500_PROBE_HOST)) + '\n')
    (bench.build / 't1s_sanitize.printer_args').write_text(
        '\n'.join(('--device', 'X', *on_kvasir('00000715'))) + '\n')
    _, said = bench.start('sanitize', 't1s_sanitize',
                          'wifi_sanitize', '--parallel', '--dry-run')
    says('... the W5500 board\'s: its lane', said, 'side by side 1: t1s_sanitize\n',
         'side by side 2: wifi_sanitize sanitize\n')
    args.write_text('--device\nX\n')
    expect('... but for a tree on a J-Link it does',
           bench.start('wifi_sanitize', '--probe', 'wifi=Base Black', '--dry-run')[0], 0)
    expect('nothing ran for a refusal', bench.names(), [])


def what_is_in_the_way(bench, expect, says):
    build = str(bench.build.resolve())

    def refused(*processes, targets=('t1s_sanitize',), **questions):
        with tempfile.TemporaryDirectory() as proc:
            for pid, process in enumerate(processes, 100):
                made_up_process(pathlib.Path(proc), pid, *process)
            answer, _ = bench.start(*targets, '--cycles', '1',
                                    running=lambda: soak_all.processes(pathlib.Path(proc)), **questions)
        return answer

    says('a build in the tree', refused(
        (['/usr/bin/ninja', 'other'], build)), 'pid 100', 'a build runs')
    says('one named from outside', refused(
        (['cmake', '--build', build],)), 'a build runs')
    says('... by where it was started', refused(
        (['cmake', '--build', 'build'], str(bench.build.parent.resolve()))), 'a build runs')
    printer = ['/x/uc_log_printer', '--log_dir',
               f'{build}/rtt_log/other', '--probe']
    says('a window on the board\'s J-Link',
         refused(([*printer, 'Base Black'],)), 'with a window', 'Base Black')
    says('a headless one that took any', refused(
        (['uc_log_printer', '--disable_ui'],)), 'headless')
    says('another soak', refused(
        (['python3', '-B', 'scripts/soak.py', '10.0.0.1'],)), 'soak.py runs already')
    says('a battery', refused(
        (['bash', './scripts/devcheck.sh', 'x'],)), 'devcheck.sh runs already')
    says('a J-Link tool',
         refused((['/opt/JLinkExe', '-CommandFile', 'x'],)), 'JLinkExe')
    on_probe = ['uc_log_printer', '--backend', 'probe', '--usb_probe']
    for what, target, serial in (('the Kvasir probe in use, whose board is needed', 'sanitize', 'db80ab55'),
                                 ('... or one that may be it', 'sanitize', 'any'),
                                 ('a board\'s own Kvasir probe', 'ch390_sanitize', '0000C390')):
        says(what, refused(([*on_probe, serial],), targets=(target,)),
             'holds the Kvasir probe', '(whichever' if serial == 'any' else serial.upper())
    says('no raw helper', refused(raw=lambda: False), 'enable_raw_tests.sh')
    says('a link that is up', refused(
        links=lambda: 'kvwire0: up; down will run\n    ip link del'), 'kvwire0')
    says('a link nobody can say anything about', refused(
        links=lambda: 'sudo: a password is required'), 'password')
    says('an entry that expired', refused(
        entries=[entry(TODAY - datetime.timedelta(days=1))]), 'line 7', 'EXPIRED')
    says('... of one fault case', refused(
        entries=[entry(TODAY - datetime.timedelta(days=1), suite='faults/send_ok_lost')]), 'line 7', 'EXPIRED')
    says('a radio image without its networks', refused(targets=('wifi_sanitize',), credentials=False),
         '--wifi-credentials')
    says('a target of no board', refused(
        targets=('usb_tty_sanitize',)), 'no image of a known board')
    says('one that was never configured', refused(
        targets=('t1s_debug',)), 'no t1s_debug.printer_args')
    says('one named twice', refused(
        targets=('sanitize', 'sanitize')), 'named twice')
    expect('every reason at once', len(refused((['ninja'], build), (['uc_log_printer'],),
                                               links=lambda: 'x: up')), 3)
    expect('nothing ran', bench.names(), [])
    # A long soak outlives an entry that holds today.
    long = bench.start('t1s_sanitize', '--cycles', '200',
                       entries=[entry(TODAY + datetime.timedelta(days=1))])[0]
    says('one that ends before the soak does', long, 'before the soak ends')

    others = (([*printer, 'Somebody\'s'],), (['uc_log_printer', '--backend', 'probe'],), (['ninja'], '/elsewhere'),
              (['uc_log_printer', '--host', '192.0.2.7'],
               ), (['ninja', '-C', f'{build}_gcc'],),
              (['vim', 'scripts/soak.py'],), (['python3', 'notes.py', 'soak.py'],))
    fine = refused(*others, entries=[entry(TODAY + datetime.timedelta(days=60)),
                                     entry(
                                         TODAY - datetime.timedelta(days=9), backend='wifi'),
                                     entry(TODAY - datetime.timedelta(days=9), suite='ap')])
    expect('what is somebody else\'s and not in the way', fine, 0)
    expect('nor is another board\'s Kvasir probe, or a J-Link beside one',
           refused(([*on_probe, '00000F1F'],), ([*printer, 'Base Black'],),
                   (['JLinkExe'],), targets=('ch390_sanitize',)), 0)


def the_debug_wire(bench, expect, says):
    """What the probes' pages say is noted, and changes nothing."""
    w5500, t1s = soak_all.PROBE_PAGES
    address = soak_all.PROBE_PAGES[w5500]
    said = []

    def wire(*pages):
        """The lines about the first probe, one a note, of these pages of it; the other's page is right."""
        said.clear()
        left = iter(pages)

        def ask(where):
            answer = next(left) if where == address else page()
            if isinstance(answer, Exception):
                raise answer
            return answer
        watched = soak_all.DebugWire(ask, said.append)
        for number in range(len(pages)):
            watched.note(f'note {number}')
        return watched, [line for line in said if w5500 in line]

    _, lines = wire(page())
    expect('a note', lines, [f'probe {w5500} ({address}), note 0: swd.parity_errors 0, swd.sample_* margin ok '
                             'delay_cycles 5 window_cycles 3 at 50000 kHz'])
    expect('... of every probe', len(said), len(soak_all.PROBE_PAGES))
    says_look = [[line.partition(' - ')[2] for line in wire(*pages)[1]] for pages in (
        (page(2, 1), page(2, 2), page(5, 3)),
        (page(2, 5), page(1, 3), page(1, 4)),
        (page(0, 5), page(0, 3)),
        (page(margin='narrow'), page(margin='none'), page(margin='none', attached=0),
         page(margin='narrow', attached=0)),
        (page(0, 1), OSError('no route'), page(1, 3)),
        (page(margin='narrow'), page(margin='narrow'), page(), page(margin='narrow')))]
    expect('a rise, and what was there before', says_look[0], [
        'LOOK: 2 parity error(s) from before this run', '', 'LOOK: 3 new parity error(s)'])
    expect('a probe that started again counts from 0', says_look[1][1:], [
        'LOOK: it started again, its counters with it - LOOK: 1 new parity error(s)', ''])
    expect('... and is said without an error too', says_look[2], [
           '', 'LOOK: it started again, its counters with it'])
    expect('a margin that is not ok, but for a probe nobody has attached to', says_look[3], [
        'LOOK: sample margin narrow', 'LOOK: sample margin none', '', 'LOOK: sample margin narrow'])
    expect('a rise across a page that did not answer',
           says_look[4], ['', '', 'LOOK: 1 new parity error(s)'])
    expect('a margin that stays is said once, and again when it comes back', says_look[5], [
        'LOOK: sample margin narrow', '', '', 'LOOK: sample margin narrow'])
    broken = [dict(page(9, 9), **{'swd.parity_errors': 'x'}),
              {key: value for key, value in page(9, 9).items() if 'window' not in key}]
    watched, lines = wire(page(1, 1), *broken, page(1, 2))
    expect('a page without its lines is none, and leaves no trace', [' no page (' in line for line in lines],
           [False, True, True, False])
    expect('... what comes behind it is no rise', 'LOOK' in lines[-1], False)
    watched.summary()
    says('the summary',
         said[-2], f'{w5500}: 0 parity error(s) in 2 note(s), 2 without a page - LOOK: 1 remark')
    expect('... says nothing more of one that is right', said[-1],
           f'  {t1s}: 0 parity error(s) in 4 note(s), 0 without a page')
    watched, _ = wire(page(7, 9))
    watched.begins_again(w5500)
    expect('a probe put back begins again',
           watched.read(w5500, page(0, 3))[1], [])
    expect('... but not without its errors', watched.read(
        w5500, page(2, 4))[1], ['2 new parity error(s)'])

    class Hours:
        """An Event nobody waits for, set after three."""
        waited = []

        def wait(self, seconds):
            self.waited.append(seconds)
            return len(self.waited) > 3
    said.clear()
    soak_all.DebugWire(lambda _: page(), said.append).hourly(
        Hours(), bench.tools.probes_every)
    expect('every hour, until the end', (Hours.waited, len(said)),
           ([3600.0] * 4, 3 * len(soak_all.PROBE_PAGES)))

    # In a run: the W5500 board's page goes with the probe firmware and comes back with new counters.
    def notes(text):
        return [re.sub(r'^.{20}probe (\w+) \S+ (.*?): .*?( - .*)?$', r'\1 \2\3', line)
                for line in text.splitlines() if ' probe ' in line and '), ' in line]

    def asked(where):
        if where != address:
            raise OSError('no route')
        return page(3, 9) if 'install_ab.py' not in bench.names() else page(0, 2)
    tools, bench.tools = bench.tools, bench.tools._replace(page=asked)
    status, text = bench.start('t1s_sanitize', 'sanitize', '--cycles', '1')
    expect('parity errors and a silent page change no verdict', status, 0)
    expect('the notes of a run', notes(text), [
        f'{w5500} at the start - LOOK: 3 parity error(s) from before this run', f'{t1s} at the start',
        f'{w5500} before sanitize goes over the probe firmware', f'{t1s} before sanitize goes over the probe firmware',
        f'{w5500} at the end', f'{t1s} at the end'])
    says('... and its summary', text, f'{w5500}: 0 parity error(s) in 3 note(s), 0 without a page - LOOK: 1 remark',
         f'{t1s}: 0 parity error(s) in 0 note(s), 3 without a page')
    expect('... with the verdicts as its last words',
           text.splitlines()[-1].split()[2:4], ['PASS', 'sanitize'])
    bench.behave()
    bench.tools = tools._replace(probes_every=datetime.timedelta(0))
    says('on the way too, without anybody asking', bench.start(
        't1s_sanitize', '--cycles', '1')[1], ', on the way: ')
    bench.tools = tools


def a_page(expect):
    """probe_page() against a server here."""
    class Answer(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path ==
                               '/status' and self.server.there else 404)
            self.end_headers()
            self.wfile.write(
                b'probe.serial 0x1\nprobe.build x (1.0 today)\nalone\n')

        def log_message(self, *_):
            pass
    with http.server.HTTPServer(('127.0.0.1', 0), Answer) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        where = f'127.0.0.1:{server.server_port}'
        server.there = True
        expect('a page', soak_all.probe_page(where), {
               'probe.serial': '0x1', 'probe.build': 'x (1.0 today)'})
        server.there = False
        try:
            answer = soak_all.probe_page(where)
        except OSError:
            answer = 'none'
        expect('... and one that is not there', answer, 'none')
        server.shutdown()


# What asks the network which probes there are: every board that hears the question counts it.
SEARCH = re.compile(r'probe_update|uc_log_probe_tool|kvasir-probe\.#'
                    r'|kvasir_bench(?:\.py)?["\']?[ ,]+["\']?status\b')


def nobody_searches(bench, expect):
    """Nothing a soak starts looks for a probe by asking the network."""
    expect('the question is known', [bool(SEARCH.search(line)) for line in (
        'kvasir_bench status', '"$sdk/tools/kvasir_bench.py" status', "'kvasir_bench', 'status'",
        'kvasir_bench printer status', 'uc_log_probe_tool list', 'kvasir_bench ub x', 'joined 239.255.13.37:7331')],
        [True, True, True, False, True, False, False])
    bench.start('--cycles', '1')
    calls = bench.calls
    expect('the bench tool\'s status, which searches, is not asked for', [
        call['args'] for call in calls if call['role'] == 'kvasir_bench' and call['args'][0] == 'status'], [])
    expect('the probe is asked at its address', [
        '--host' in call['args'] for call in calls if call['role'] == 'probe_config'], [True])
    expect('a flash over it is told its J-Link', [
        '--probe' in call['args'] for call in calls if call['role'] in ('flash_over_probe.py', 'install_ab.py')],
        [True] * 3)
    here = soak_all.HERE
    scripts = [path for path in (*here.glob('*.py'), *here.glob('*.sh'), *here.parent.glob('*.sh'))
               if path.name != pathlib.Path(__file__).name]
    expect('the scripts are there', {'devcheck.sh', 'kvasir-probe.sh', 'soak.py'} <= {path.name for path in scripts},
           True)
    expect('no script of this repository does it', [
        f'{path.name}:{number}' for path in scripts
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if SEARCH.search(line) and not line.lstrip().startswith('#')], [])


def a_dry_run(bench, expect, says):
    status, said = bench.start('--dry-run', entries=[entry(TODAY + datetime.timedelta(days=60))],
                               links=lambda: 1 / 0)      # not asked
    expect('a dry run', status, 0)
    expect('... runs nothing', bench.names(), [])
    expect('... and writes nothing', (bench.build / 'soak').exists(), False)
    says('... prints every step', said, 'cmake --build', 'flash_over_probe.py', '--only services --jlink EDU',
         'devcheck.sh t1s_sanitize --skip-host --only services', '--cycles 25', 'journalctl -k', 'soak_judge.py',
         'kvasir_bench "$@"', 'weather.py record --changes', 'install_ab.py --probe EDU --install',
         'net_host_link status', f'http://{soak_all.W5500_PROBE_HOST}/ ({soak_all.W5500_PROBE})',
         'about 6 h', 'suites: t1s services test', 'services portal test', 'switch, ap and dhcp-client',
         'no weather entry for t1s, services, test')
    says('... whatever one counter may do everywhere', bench.start('--dry-run', entries=[
        entry(TODAY + datetime.timedelta(days=60)), entry(TODAY + datetime.timedelta(days=60), '*', '*')],
        links=lambda: 1 / 0)[1], 'no weather entry for t1s, services, test')
    minutes = 60
    record = bench.build / 'soak/20260101_000000_t1s_sanitize'
    wired_record = bench.build / 'soak/20260101_000000_sanitize'
    others = [bench.build /
              f'soak/2026010{day}_000000_dual_sanitize' for day in range(2, 8)]
    for path, first, later in ((record, 30 * minutes, 20 * minutes), (wired_record, 40 * minutes, 20 * minutes),
                               *((other, 90 * minutes, 90 * minutes) for other in others)):
        path.mkdir(parents=True)
        (path / 'results.jsonl').write_text('\n'.join(json.dumps(dict(kind='cycle', cycle=n, duration=d)) for n, d in (
            (1, first), (2, later), (3, 12))))
    target = soak_all.make_plan(['t1s_sanitize'], {}, bench.build)[0]
    expect('a target\'s time from its own records', soak_all.estimate(target, 3, bench.build)[0],
           datetime.timedelta(minutes=5 + 30 + 2 * 20 + 3, seconds=45))
    wired = soak_all.make_plan(['sanitize'], {}, bench.build)[0]
    expect('... not from another image\'s, however new', soak_all.estimate(wired, 1, bench.build)[0],
           datetime.timedelta(minutes=5 + 40, seconds=15))
    ch390 = soak_all.make_plan(['ch390_sanitize'], {}, bench.build)[0]
    expect('... without one from the old soaks',
           'to 12-14' in soak_all.estimate(ch390, 3, bench.build)[1], True)
    status, said = bench.start(
        't1s_sanitize', '--dry-run', entries=[entry(TODAY - datetime.timedelta(days=1))])
    expect('a dry run says what is in the way', (status, 'IN THE WAY  known/weather.txt line 7' in said),
           (soak_all.REFUSED, True))


if __name__ == '__main__':
    sys.exit(run())
