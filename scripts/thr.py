#!/usr/bin/env python3
"""The throughput matrix: every transfer mode at 1, 2, 4 and 8 streams, the mixed cells and the UDP modes, against
one board, one JSON line a cell - what an A/B of two images is read from (docs/TESTING.md, "The throughput matrix").

    ./scripts/thr.py <device-ip> --arm A --link wired                  # three rounds, every cell
    ./scripts/thr.py <device-ip> --arm B --link ch390 --rounds 1 --cells mixed-up1,upload/4
    ./scripts/thr.py <device-ip> --arm A --link t1s --cells echo/1 --no-quickack   # the host's ACKs delayed
    ./scripts/thr.py --self-test                                       # the cells and the commands, no device

A round starts from a reboot of the device (the `raw` suite leaves a path MTU of 576 for this host behind for ten
minutes; --no-reboot keeps the device as it is), then runs each cell: one net_test.py per part, all parts at once,
10 s each (5 for UDP), with the device's counters (net_metrics.py) and this host's (nstat: retransmitted segments,
timeouts) read before and after. A mixed cell `mixed-upN` is `-m upload -p N` beside a `-m download-4`: the upload
part gets `--beside download-4`, so it is held to the floors measured under that load (net_test.py SHARED_MIN_MBIT)
and not to the floors of a link to itself - without it every mixed-up1 of the W5500 board fails its 8.0 floor.

--no-quickack goes to every TCP part (net_test.py: the host's quick-ACK off, delayed ACKs); a UDP cell has no ACKs and
runs as ever. The rows say which it was ("quickack": true or false), so that two runs of one arm are not read as one.

Output: one line a cell into <out>/thr_<arm>_<link>.jsonl (appended; default out: build/thr) - the cell, the host's
quick-ACK, Mbit/s of each part, each part's exit status, the device's and the host's counter deltas, the parts' last
lines when one failed - and one line a cell on stdout. The exit status is 0 when every part of every cell passed, 1
otherwise, 2 for bad arguments. Compare two arms by the medians of a cell over the rounds, never one run
(kvasir-net/measuring.md: padding alone moves upload by 12 %).
"""
import argparse
import contextlib
import io
import json
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
PY = [sys.executable, '-B']
TRANSFER = ('upload', 'download', 'echo')
STREAMS = (1, 2, 4, 8)
UDP = ('udp-echo', 'udp-upload', 'udp-download')
SECONDS = {'tcp': 10, 'udp': 5}
HOST_COUNTERS = ('TcpRetransSegs', 'TcpExtTCPTimeouts',
                 'TcpExtTCPSpuriousRtxHostQueues')


def cells():
    """{name: [(mode, streams, seconds, beside)]} in the order a round runs them."""
    table = {}
    for mode in TRANSFER:
        for streams in STREAMS:
            table[f'{mode}/{streams}'] = [(mode,
                                           streams, SECONDS['tcp'], None)]
    for streams in (1, 2, 4):
        table[f'mixed-up{streams}'] = [('download-4', 1, SECONDS['tcp'], None),
                                       ('upload', streams, SECONDS['tcp'], 'download-4')]
    for mode in UDP:
        table[mode] = [(mode, 1, SECONDS['udp'], None)]
    return table


def command(ip, part, no_quickack=False):
    mode, streams, seconds, beside = part
    return PY + [str(HERE / 'net_test.py'), ip, '-t', '-m', mode, '--seconds', str(seconds), '--no-ping',
                 '-p', str(streams)] + (['--beside', beside] if beside else []) + (
                     ['--no-quickack'] if no_quickack and mode not in UDP else [])


def device_counters(ip):
    text = subprocess.run(PY + [str(HERE / 'net_metrics.py'), ip, '--json'], capture_output=True, text=True,
                          timeout=30).stdout
    return {k: v for k, v in json.loads(text).items() if isinstance(v, (int, float))}


def host_counters():
    text = subprocess.run(
        ['nstat', '-asz'], capture_output=True, text=True).stdout
    return {line.split()[0]: int(line.split()[1]) for line in text.splitlines()[1:] if len(line.split()) > 1}


def mbit(text):
    found = re.findall(r'\(([\d.]+) Mbit/s\)', text)
    return float(found[-1]) if found else None


def run_cell(ip, arm, link, name, parts, out, no_quickack=False):
    device_before, host_before = device_counters(ip), host_counters()
    started = [(part, subprocess.Popen(command(ip, part, no_quickack), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       text=True)) for part in parts]
    finished = [(part, process.communicate(timeout=120)[0],
                 process.returncode) for part, process in started]
    time.sleep(1.5)
    device_after, host_after = device_counters(ip), host_counters()
    row = {'arm': arm, 'link': link, 'name': name, 'quickack': not no_quickack,
           'mbit': {f'{part[0]}/{part[1]}': mbit(text) for part, text, _ in finished},
           'rc': [code for *_, code in finished],
           'dev': {k: device_after[k] - device_before.get(k, 0) for k in device_after
                   if device_after[k] != device_before.get(k, 0)},
           'host': {k: host_after[k] - host_before.get(k, 0) for k in HOST_COUNTERS if k in host_after}}
    ok = not any(row['rc']) and None not in row['mbit'].values()
    if not ok:
        row['text'] = [text[-600:] for _, text, _ in finished]
    out.write(json.dumps(row) + '\n')
    out.flush()
    print(name, row['mbit'], row['rc'], row['host'], flush=True)
    return ok


def reboot(ip):
    """The device's `reboot`, then until it answers its metrics again."""
    with socket.create_connection((ip, 8083), timeout=5) as connection:
        connection.sendall(b'reboot\n')
        connection.settimeout(3)
        try:
            connection.recv(200)
        except OSError:
            pass
    time.sleep(5)
    for _ in range(60):
        try:
            device_counters(ip)
            break
        except (OSError, ValueError, subprocess.SubprocessError):
            time.sleep(1)
    time.sleep(5)


def no_quickack_run():
    """One made-up cell without and with --no-quickack through main(), with a stand-in for net_test.py
    that says what it was started with; no device is asked. [(arm, the part had --no-quickack, the row's
    "quickack")]."""
    global HERE, device_counters, host_counters
    saved = HERE, device_counters, host_counters, sys.argv
    seen = []
    with tempfile.TemporaryDirectory() as scratch:
        HERE = pathlib.Path(scratch)
        (HERE / 'net_test.py').write_text(
            'import sys\nprint("quick-ACK off" if "--no-quickack" in sys.argv else "on", "(1.0 Mbit/s)")\n'
            'sys.exit(1)\n')
        device_counters = host_counters = lambda *_: {}
        try:
            for option in ([], ['--no-quickack']):
                sys.argv = ['thr.py', '192.0.2.2', '--arm', 'A', '--link', 'made-up', '--rounds', '1', '--no-reboot',
                            '--cells', 'echo/1', '--out', scratch, *option]
                with contextlib.redirect_stdout(io.StringIO()):
                    main()
            for line in (HERE / 'thr_A_made-up.jsonl').read_text().splitlines():
                row = json.loads(line)
                seen.append(
                    (row['arm'], 'quick-ACK off' in row['text'][0], row['quickack']))
        finally:
            HERE, device_counters, host_counters, sys.argv = saved
    return seen


def self_test():
    failures = []

    def expect(what, got, wanted):
        if got != wanted:
            failures.append(f'{what}: {got!r}, expected {wanted!r}')

    table = cells()
    expect('the cells of a round', list(table)[:4] + list(table)[12:],
           ['upload/1', 'upload/2', 'upload/4', 'upload/8', 'mixed-up1', 'mixed-up2', 'mixed-up4', 'udp-echo',
            'udp-upload', 'udp-download'])
    expect('a mixed cell: download-4 and the upload beside it', [command('192.0.2.2', part)[3:] for part in
                                                                 table['mixed-up1']],
           [['192.0.2.2', '-t', '-m', 'download-4', '--seconds', '10', '--no-ping', '-p', '1'],
            ['192.0.2.2', '-t', '-m', 'upload', '--seconds', '10', '--no-ping', '-p', '1', '--beside', 'download-4']])
    expect('a transfer alone has no --beside',
           '--beside' in command('192.0.2.2', table['upload/2'][0]), False)
    expect('UDP for 5 s', command('192.0.2.2',
           table['udp-echo'][0])[7:9], ['--seconds', '5'])
    expect('the quick-ACK stays on unless asked',
           [name for name, parts in table.items()
            for part in parts if '--no-quickack' in command('192.0.2.2', part)],
           [])
    expect('--no-quickack reaches every TCP part and no UDP one',
           {name: ['--no-quickack' in command('192.0.2.2', part, no_quickack=True) for part in parts]
            for name, parts in table.items()},
           {name: [name not in UDP] * len(parts) for name, parts in table.items()})
    expect('the whole way: the option, the command net_test.py is started with, the row', no_quickack_run(),
           [('A', False, True), ('A', True, False)])
    expect('the Mbit/s of the last summary line',
           mbit('a (3.5 Mbit/s)\nb (12.25 Mbit/s)\n'), 12.25)
    for line in failures:
        print(f'thr: {line}')
    print(f'thr: {"FAILED" if failures else "ok"} (self-test)')
    return 1 if failures else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('ip', nargs='?')
    parser.add_argument(
        '--arm', help='the name of the image under test, as the rows will carry it')
    parser.add_argument(
        '--link', help='wired, ch390, t1s, wifi: the rows carry it, net_test.py finds its own')
    parser.add_argument('--rounds', type=int, default=3,
                        help='rounds, each from a reboot (default 3)')
    parser.add_argument(
        '--cells', help='these cells only, comma-separated (default: every one)')
    parser.add_argument('--out', type=pathlib.Path, default=HERE.parent / 'build' / 'thr',
                        help='where thr_<arm>_<link>.jsonl goes (default build/thr)')
    parser.add_argument('--no-reboot', action='store_true',
                        help='start each round from the device as it is')
    parser.add_argument('--no-quickack', action='store_true',
                        help="the host's TCP quick-ACK off for every TCP part (net_test.py --no-quickack)")
    parser.add_argument('--self-test', action='store_true',
                        help='the cells and the commands, no device')
    options = parser.parse_args()
    if options.self_test:
        return self_test()
    if not (options.ip and options.arm and options.link):
        parser.error('a device address, --arm and --link')
    table = cells()
    chosen = options.cells.split(',') if options.cells else list(table)
    unknown = [name for name in chosen if name not in table]
    if unknown:
        parser.error(
            f'no such cell: {", ".join(unknown)} (cells: {", ".join(table)})')
    options.out.mkdir(parents=True, exist_ok=True)
    failed = 0
    with (options.out / f'thr_{options.arm}_{options.link}.jsonl').open('a') as out:
        for round_number in range(options.rounds):
            print(
                f'=== round {round_number + 1} of {options.rounds}', flush=True)
            if not options.no_reboot:
                reboot(options.ip)
            for name in chosen:
                failed += not run_cell(options.ip, options.arm,
                                       options.link, name, table[name], out, options.no_quickack)
    print(f'thr: {failed} cell run(s) with a failed part', flush=True)
    return 0 if failed == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
