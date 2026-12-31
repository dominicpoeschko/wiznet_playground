#!/usr/bin/env python3
"""A wrong passphrase, and the way back that a person would take, without a reset in between.

    ./scripts/net_wrong_passphrase.py 192.0.2.40 --wifi-credentials ~/.config/kvasir/wiznet_wifi.conf
    ./scripts/net_wrong_passphrase.py 192.0.2.40 --wifi-credentials FILE --by portal --wifi-dev wlan0
    ./scripts/net_wrong_passphrase.py 192.0.2.40 --wifi-credentials FILE --build-dir build --target wifi_sanitize
    ./scripts/net_wrong_passphrase.py --self-test

Somebody gives the board a passphrase that does not fit its network. The board cannot join, gives up after a while
(services/ProvisionFallback.hpp) and raises its own access point; this host's WiFi joins that, and the right
passphrase goes in there. Once over the admin port (`mode sta`), once over the web page (`POST /connect`). net_ap.py
covers a network that is not there, and recovers by a reboot; this one has to come back without one.

What is asked of each of the two ways:

  1. the wrong passphrase is taken: the answer comes before the board leaves the network,
  2. the board's access point is on the air within 90 s (30 s of grace after the first failed join),
  3. this host joins it, and the board says that it was the fallback which raised it (`provision`),
  4. the right passphrase is taken there,
  5. the board answers at its home address again within 60 s, as a station,
  6. it was not reset meanwhile: its counts of repeated joins and of radio restarts have both grown (a reset begins
     again at 0 and would bring it home by itself, on the networks in its flash).

What it does to this host: the WiFi interface joins the board's access point for about a minute a way, with one
temporary NetworkManager profile of its own (in memory, no default route and no name server from it) that is deleted
again, also after Ctrl-C, SIGTERM or a closed terminal. It starts only when that interface is disconnected, and it
compares the stored profiles, the default route and the interface's state before and after. The passphrase goes to
nmcli through its standard input: net_ap.py's `nmcli device wifi connect` has it on the command line, where every
user of the host can read it.

What it does to the board: nothing that stays. What `mode sta` or the page joins is not stored, so if a way fails,
a reset or a power cycle puts the board back on its stored network. It stops at the first way that fails.

Every line it prints goes through redact.py, which knows the names and passphrases of the credentials file.
With --build-dir and --target it first proves that the board runs that image, and prints the board's own log lines
of each way (kvasir_bench.py of the SDK the tree builds with; a printer it had to start is stopped again).

Not in run_all.sh and not in run_host_checks.sh: it needs a board and moves this host's WiFi. Exit status: 0 every way
passed, 1 one did not, 2 not run (nothing was done to the board).
"""
import argparse
import contextlib
import pathlib
import re
import secrets
import signal
import subprocess
import sys
import time
import urllib.parse

import devlib
import redact
import wifi_settings
from net_ap import ap_on_air, heard
from net_switch import portal_status, wifi_device

REPO = pathlib.Path(__file__).resolve().parent.parent
PROFILE = 'kvasir-wrong-passphrase'
RAISED_WITHIN = 90
BACK_WITHIN = 60
LOG_LINES = (r'provision|cyw43: (associated|connection|join|auth|restart|access|AP)|dhcp: (bound|disc)|Reset cause|'
             r'admin:|portal|UB:|assert')


class NotRun(Exception):
    """Why nothing was done to the board."""


class Redacted:
    """A text stream whose every line goes through a redactor: this script's own, its modules', a traceback's."""

    def __init__(self, out, redactor):
        self._out, self._redactor, self._held = out, redactor, ''

    def write(self, text):
        *whole, self._held = (self._held + text).split('\n')
        for line in whole:
            self._out.write(self._redactor(line) + '\n')
        self._out.flush()
        return len(text)

    def flush(self):
        self._out.flush()


class Host:
    """This PC: its WiFi interface through nmcli, its clock."""

    def __init__(self, dev):
        self.dev = dev

    @staticmethod
    def nmcli(*args, stdin=None, timeout=90):
        return subprocess.run(['nmcli', *args], input=stdin, capture_output=True, text=True, timeout=timeout)

    def profiles(self):
        return sorted(self.nmcli('-t', '-f', 'UUID,NAME', 'connection', 'show').stdout.splitlines())

    def state(self):
        listed = self.nmcli('-t', '-f', 'DEVICE,STATE',
                            'device').stdout.splitlines()
        return next((line.split(':', 1)[1] for line in listed if line.startswith(self.dev + ':')), 'missing')

    @staticmethod
    def route():
        return subprocess.run(['ip', '-4', 'route', 'show', 'default'], capture_output=True, text=True).stdout

    def add_profile(self, ssid, passphrase):
        self.nmcli('connection', 'edit', 'type', 'wifi', 'con-name', PROFILE, stdin='\n'.join([
            f'set connection.interface-name {self.dev}', 'set connection.autoconnect no',
            f'set 802-11-wireless.ssid {ssid}', 'set 802-11-wireless-security.key-mgmt wpa-psk',
            f'set 802-11-wireless-security.psk {passphrase}', 'set ipv4.never-default yes',
            'set ipv4.ignore-auto-dns yes', 'set ipv6.method link-local', 'save temporary', 'quit', '']))
        return any(line.endswith(':' + PROFILE) for line in self.profiles())

    def join(self):
        up = self.nmcli('--wait', '60', 'connection', 'up', PROFILE)
        return up.returncode == 0, ' '.join(up.stderr.split())

    def delete_profile(self):
        """Not to be cut short by a second Ctrl-C."""
        mask = signal.pthread_sigmask(
            signal.SIG_BLOCK, (signal.SIGINT, signal.SIGTERM, signal.SIGHUP))
        try:
            self.nmcli('connection', 'delete', PROFILE)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)

    def on_air(self, ssid, seconds):
        return ap_on_air(self.dev, ssid, seconds=seconds)

    now = staticmethod(time.monotonic)
    sleep = staticmethod(time.sleep)


class Board:
    """The board under test, at whatever address it has at the moment."""

    @staticmethod
    def ask(host, command, timeout=4):
        return devlib.parse(devlib.admin(host, command, timeout=timeout))

    @staticmethod
    def page(host):
        return portal_status(host)

    @staticmethod
    def enter(host, way, ssid, passphrase):
        """Gives the board a network; what it answered, or None."""
        if way == 'admin':
            answer = devlib.admin(host, f'mode sta {ssid} {passphrase}')
            return answer.strip().splitlines()[0] if answer and answer.strip() else None
        got = devlib.http_request(host, 'POST', '/connect', 'ssid=' + urllib.parse.quote_plus(ssid) + '&other=&pass='
                                  + urllib.parse.quote_plus(passphrase), 10)
        return got[0] if got else None


def taken(way, answer):
    return answer is not None and ('switching to sta' in answer if way == 'admin' else ' 200 ' in answer + ' ')


class Test:
    def __init__(self, address, host, board, networks, say=print):
        self.address, self.host, self.board, self.say = address, host, board, say
        (self.ssid, self.right), (self.ap_ssid, self.ap_pass) = networks
        self.start = host.now()

    def record(self, name, ok, detail=''):
        self.say(f'    [{"PASS" if ok else "FAIL"}] {name:<28} {detail}')
        return ok

    def counts(self):
        """What a reset sets back to 0. Not `join_failures`: that one counts a whole row of failed joins, and the
        access point is up before a row is full. Not the joins alone: the way home after a reset may need two."""
        metrics = self.board.ask(self.address, 'metrics')
        return [int(metrics.get(f'drv.{name}', -1)) for name in ('join_retries', 'chip_restarts')]

    def ready(self, ways):
        """The ways that can be tried now. Raises NotRun; changes nothing."""
        if 'wifi_' not in self.board.ask(self.address, 'status').get('build', ''):
            raise NotRun(f'no radio image answers at {self.address}')
        page = self.board.page(self.address)
        if page.get('role') != 'sta' or page.get('home') != self.ssid or page.get('ap_ssid') != self.ap_ssid:
            raise NotRun('the board is not a station on the network of the credentials file, or its access point is '
                         'not the one of that file')
        if 'admin' in ways and ' ' in self.ssid + self.right:
            self.say(
                '    [NOTE] a space in the name or the passphrase: `mode sta` takes words, only the page is tried')
            ways = [way for way in ways if way != 'admin']
        if not ways:
            raise NotRun('no way is left to try')
        if self.host.state() != 'disconnected':
            raise NotRun(
                f'{self.host.dev} is {self.host.state()}: only a disconnected interface is taken')
        if any(line.endswith(':' + PROFILE) for line in self.host.profiles()):
            raise NotRun(
                f'a profile {PROFILE} is there already: delete it first')
        self.ap_address = page['ap_ip']
        return ways

    def one_way(self, way, wrong, first):
        """Whether the board came back by this way. The profile is made before the board is touched."""
        before = self.counts()
        try:
            if not self.host.add_profile(self.ap_ssid, self.ap_pass):
                if first:
                    raise NotRun(
                        'NetworkManager did not take the temporary profile')
                return self.record(f'{way}-profile', False, 'NetworkManager did not take it; the board was not touched')
            entered = self.enter_the_right_one(way, wrong)
        finally:
            self.host.delete_profile()
        if entered is None:
            return False
        back = None
        while back is None and self.host.now() - entered < BACK_WITHIN:
            if self.board.ask(self.address, 'status', timeout=2).get('role') == 'sta':
                back = self.host.now() - entered
            else:
                self.host.sleep(0.3)
        if not self.record(f'{way}-back-home', back is not None,
                           f'{back:.1f} s after the right passphrase' if back is not None
                           else f'not within {BACK_WITHIN} s; a reset puts it back on its stored network'):
            return False
        after = self.counts()
        return self.record(f'{way}-no-reset', all(b > a >= 0 for a, b in zip(before, after)),
                           ', '.join(f'drv.{name} {a} -> {b}'
                                     for name, a, b in zip(('join_retries', 'chip_restarts'), before, after)))

    def enter_the_right_one(self, way, wrong):
        """From the wrong passphrase to the right one: when the right one was taken, or None."""
        answer = self.board.enter(self.address, way, self.ssid, wrong)
        since = self.host.now()
        if not self.record(f'{way}-wrong-one-taken', taken(way, answer), answer or 'no answer'):
            return None
        channel = self.host.on_air(self.ap_ssid, RAISED_WITHIN)
        if not self.record(f'{way}-access-point-raised', channel is not None,
                           f'seen on channel {channel} after {self.host.now() - since:.1f} s' if channel is not None
                           else f'not on the air within {RAISED_WITHIN} s'):
            return None
        for attempt in range(1, 4):
            joined, why = self.host.join()
            if joined:
                break
            self.host.sleep(3)
        if not self.record(f'{way}-host-joins', joined, f'{self.host.dev}, try {attempt}' if joined else why):
            return None
        provision = self.board.ask(self.ap_address, 'provision')
        fallback = self.record(f'{way}-fallback-says-so', provision.get('fallback_triggered') == '1',
                               f'fallback_triggered={provision.get("fallback_triggered")}')
        answer = self.board.enter(self.ap_address, way, self.ssid, self.right)
        since = self.host.now()
        if not self.record(f'{way}-right-one-taken', taken(way, answer), answer or 'no answer'):
            return None
        return since if fallback else None

    def host_as_before(self, before):
        """NetworkManager needs a moment to let go of the interface."""
        deadline = self.host.now() + 15
        while self.host.state() != 'disconnected' and self.host.now() < deadline:
            self.host.sleep(1)
        now = (self.host.profiles(), self.host.route(), self.host.state())
        parts = zip(('stored profiles', 'default route',
                    self.host.dev), before, now)
        changed = [what for what, was, is_now in parts if was != is_now]
        return self.record('host-as-before', not changed, 'changed: ' + ', '.join(changed) if changed
                           else f'profiles, default route, {self.host.dev}')

    def run(self, ways, learn=lambda value: None, log=None):
        ways = self.ready(ways)
        before = (self.host.profiles(), self.host.route(), self.host.state())
        ok = True
        try:
            for way in ways:
                wrong = secrets.token_hex(8)
                learn(wrong)
                self.say(f'  {way}')
                ok = self.one_way(way, wrong, first=way == ways[0])
                if log:
                    log()
                if not ok:
                    break
        finally:
            as_before = self.host_as_before(before)
        return ok and as_before


class DeviceLog:
    """The board's own lines, through kvasir_bench.py of the SDK the build tree names (kvasir-probe.sh)."""

    def __init__(self, build_dir, target):
        self.build, self.target, self.known, self.started = pathlib.Path(
            build_dir).resolve(), target, set(), False

    def shell(self, script, *args, timeout=120):
        return subprocess.run(['bash', '-c', 'BUILD_DIR=$0; . "$1"; shift; ' + script, str(self.build),
                               str(REPO / 'kvasir-probe.sh'), *args], capture_output=True, text=True, timeout=timeout)

    def prove(self, build):
        """Raises NotRun unless `build`, the board's own words, stands in the image."""
        elf = self.build / f'{self.target}.elf'
        identity = re.search(r'\(.*\)', build)
        if not elf.is_file() or identity is None or identity.group(0).encode() not in elf.read_bytes():
            raise NotRun(f'the board does not run {elf}')

    def lines(self):
        got = self.shell('kvasir_bench log "$@"', str(self.build), self.target, '--last', '6000', '--width', '1000',
                         '--grep', LOG_LINES)
        return [line for line in got.stdout.splitlines() if not line.startswith('(')]

    def __enter__(self):
        if self.shell('probe_printer_serves "$@"', self.target).returncode != 0:
            got = self.shell('kvasir_bench printer start "$@"',
                             str(self.build), self.target)
            if got.returncode != 0:
                raise NotRun('no printer: ' +
                             ' '.join((got.stdout + got.stderr).split())[-300:])
            self.started = True
        try:
            self.known = set(self.lines())
        except BaseException:
            self.__exit__()
            raise
        return self

    def show(self):
        for line in self.lines():
            if line not in self.known:
                self.known.add(line)
                print(line)

    def __exit__(self, *_):
        if self.started:
            self.shell('kvasir_bench printer stop "$@"',
                       str(self.build), self.target)


def self_test():
    """The test's own steps against a made-up board and host: what passes, and what each fault is called."""
    failures = []

    class Made:
        """Host and board in one, on a clock that only sleep() and on_air() move."""
        dev = 'wlan7'

        def __init__(self, **faults):
            self.faults, self.clock, self.role, self.stored = faults, 0.0, 'sta', [
                'u1:home']
            self.joins = self.restarts = 0   # as after a flash
            self.wlan, self.back_at = faults.get('wlan', 'disconnected'), None
            self.tries = self.added = 0

        def now(self): return self.clock
        def sleep(self, seconds): self.clock += seconds
        def profiles(self): return sorted(self.stored)
        def route(self): return 'default via 192.0.2.1\n'
        def state(self): return self.wlan

        def add_profile(self, ssid, passphrase):
            self.added += 1
            if self.added == self.faults.get('no_profile'):
                return False
            self.stored.append('u2:' + PROFILE)
            return True

        def delete_profile(self):
            self.wlan = 'disconnected'
            if not self.faults.get('profile_stays'):
                self.stored = [
                    line for line in self.stored if not line.endswith(PROFILE)]

        def on_air(self, ssid, seconds):
            self.clock += seconds if self.faults.get('no_ap') else 32
            return None if self.faults.get('no_ap') else '6'

        def join(self):
            self.tries += 1
            if self.tries <= self.faults.get('refused_joins', 0):
                return False, 'refused'
            self.wlan = 'connected'
            return True, ''

        def ask(self, host, command, timeout=4):
            if self.back_at is not None and self.clock >= self.back_at:
                self.role, self.back_at = 'sta', None
            if command == 'provision':
                return {'fallback_triggered': '0' if self.faults.get('asked_to') else '1'}
            if (host == '192.0.2.40') != (self.role == 'sta'):
                return {}
            return {'build': self.faults.get('build', 'x wifi_sanitize'), 'role': self.role,
                    'drv.join_retries': str(self.joins), 'drv.chip_restarts': str(self.restarts),
                    'drv.join_failures': str(self.joins // 6)}

        def page(self, host):
            return {'role': 'sta', 'home': self.faults.get('home', 'Corner Shop'), 'ap_ssid': 'lab',
                    'ap_ip': '192.0.2.1'}

        def enter(self, host, way, ssid, passphrase):
            if passphrase != self.faults.get('right', 'the right one'):
                if self.faults.get('deaf'):
                    return None
                self.role, self.joins, self.restarts = 'ap', self.joins + 4, self.restarts + 1
            elif not self.faults.get('lost'):
                self.back_at = self.clock + 5.9
                self.restarts += 1
                if self.faults.get('reset') or self.faults.get('reset_and_a_repeated_join'):
                    self.joins, self.restarts = int(
                        bool(self.faults.get('reset_and_a_repeated_join'))), 0
            return 'switching to sta' if way == 'admin' else 'HTTP/1.1 200 OK'

    def outcome(ways=('portal',), ssid='Corner Shop', **faults):
        made, said = Made(**faults), []
        networks = ((ssid, faults.get('right', 'the right one')),
                    ('lab', 'another one'))
        test = Test('192.0.2.40', made, made, networks, said.append)
        try:
            ok = test.run(list(ways))
        except NotRun:
            ok = None
        left = [line for line in made.stored if line.endswith(PROFILE)]
        return ok, [line.split()[1] for line in said if '[FAIL]' in line], len(left), said

    def expect(what, got, wanted):
        if got != wanted:
            failures.append(f'{what}: {got!r}, expected {wanted!r}')

    expect('a good run', outcome()[:3], (True, [], 0))
    both = outcome(ways=('admin', 'portal'), home='Corner', ssid='Corner')
    expect('a passphrase of three words goes by the page only',
           (both[0], [line.strip() for line in both[3] if line.strip() in ('admin', 'portal')]), (True, ['portal']))
    expect('the second try joins', outcome(refused_joins=1)[:3], (True, [], 0))
    for fault, name in (('deaf', 'wrong-one-taken'), ('no_ap', 'access-point-raised'), ('lost', 'back-home'),
                        ('reset', 'no-reset'), ('reset_and_a_repeated_join', 'no-reset'),
                        ('asked_to', 'fallback-says-so')):
        expect(fault, outcome(**{fault: True})
               [:3], (False, [f'portal-{name}'], 0))
    expect('never joined', outcome(refused_joins=3)
           [:3], (False, ['portal-host-joins'], 0))
    expect('a profile left behind', outcome(profile_stays=True)
           [:3], (False, ['host-as-before'], 1))
    for what, faults in (('a wired image', {'build': 'x sanitize'}), ('another network', {'home': 'Elsewhere'}),
                         ('an interface in use', {'wlan': 'connected'}), ('no profile', {'no_profile': 1})):
        expect(what, outcome(**faults)[0], None)

    second = outcome(ways=('admin', 'portal'), home='Corner',
                     ssid='Corner', right='right', no_profile=2)
    expect('no profile for the second way',
           second[:3], (False, ['portal-profile'], 0))
    expect('both ways', outcome(ways=('admin', 'portal'), home='Corner', ssid='Corner', right='right')[:3],
           (True, [], 0))

    def air(ssid, ago, more='\tDS Parameter set: channel 6\n'):
        return (f'BSS 02:00:00:00:00:01(on wlan7)\n\tlast seen: 159263.038s [boottime]\n\tfreq: 2437.0\n'
                f'\tlast seen: {ago} ms ago\n\tSSID: {ssid}\n{more}')

    for what, dump, ssid, wanted in (
            ('heard since', air('lab', 1200), 'lab', '6'),
            ('an entry from before', air('lab', 31000), 'lab', None),
            ('the old entry of one, the new one of another', air(
                'lab', 31000) + air('labs', 900), 'lab', None),
            ('a second station of the same name', air(
                'lab', 31000) + air('lab', 900), 'lab', '6'),
            ('a name iw escapes', air(
                'caf\\xc3\\xa9 bar\\x20', 900), 'caf\u00e9 bar ', '6'),
            ('5 GHz', air('lab', 900, '\t\t * primary channel: 40\n'), 'lab', '40'),
            ('no answer from iw', '', 'lab', None)):
        expect(what, heard(dump, ssid, 30), wanted)

    class Sink(list):
        def write(self, text): self.append(text)
        def flush(self): pass

    redactor, sink = redact.Redactor(), Sink()
    redactor.learn(['the right one'], redact.SECRET)
    out = Redacted(sink, redactor)
    out.write('psk the ri')
    out.write('ght one\nnext')
    expect('a value written in two halves',
           ''.join(sink), f'psk {redact.SECRET}\n')
    for line in failures:
        print(f'net_wrong_passphrase: {line}')
    print(
        f'net_wrong_passphrase: {"FAILED" if failures else "ok"} (self-test)')
    return 1 if failures else 0


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('host', nargs='?',
                    help='the address the board has on its own network')
    ap.add_argument('--wifi-credentials', metavar='FILE', help='the mode-600 file the board was provisioned from '
                    '(scripts/wifi_settings.py): the right passphrase, and the one of its access point')
    ap.add_argument('--by', choices=('admin', 'portal', 'both'),
                    default='both', help='how it is entered')
    ap.add_argument(
        '--wifi-dev', help='host WiFi interface to join with (default: a free one)')
    ap.add_argument(
        '--build-dir', help='build tree of the image on the board, with --target')
    ap.add_argument(
        '--target', help='the image on the board, e.g. wifi_sanitize')
    ap.add_argument('--self-test', action='store_true')
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    if not args.host or not args.wifi_credentials or bool(args.build_dir) != bool(args.target):
        ap.error(
            'needs the address and --wifi-credentials; --build-dir and --target go together')
    try:
        redactor = redact.Redactor.of_file(args.wifi_credentials)
        networks = wifi_settings.read_credentials(args.wifi_credentials)
    except wifi_settings.CredentialsError as error:
        print(f'  NOT RUN: {error}')
        return 2
    sys.stdout, sys.stderr = Redacted(
        sys.stdout, redactor), Redacted(sys.stderr, redactor)
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, lambda *_: sys.exit('stopped by a signal'))
    try:
        if None in networks.values():
            raise NotRun('the credentials file has to name both networks')
        dev, why = wifi_device(args.wifi_dev)
        if dev is None:
            raise NotRun(why)
        pairs = [tuple(part.decode('utf-8') for part in networks[role])
                 for role in ('station', 'ap')]
        log = contextlib.nullcontext()
        if args.build_dir:
            log = DeviceLog(args.build_dir, args.target)
            log.prove(Board.ask(args.host, 'status').get('build', ''))
        print(f'\n  a wrong passphrase, and back, on {args.host}')
        with log as device_log:
            ok = Test(args.host, Host(dev), Board, pairs).run(
                ['admin', 'portal'] if args.by == 'both' else [args.by],
                learn=lambda value: redactor.learn([value], redact.SECRET),
                log=device_log.show if device_log else None)
    except NotRun as why:
        print(f'  NOT RUN: {why}')
        return 2
    print(f'\n  --> {"passed" if ok else "FAILED"}')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
