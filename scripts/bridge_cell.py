#!/usr/bin/env python3
"""One cell of the bridge matrix, or the matrix: a node or a board behind kvasir_devices' net_bridge (a bad wire with
a seed), and the workloads that found what the wire showed (B032 a lost window update, B007 a slow reader).

A cell runs INSIDE `net_ns.py --bridge ...` against the address it is given; the matrix runs net_ns.py once a cell
and seed:

    # one cell, as net_ns.py's command (the node's or the board's address in place of {ip4}):
    python3 -B scripts/bridge_cell.py cell {ip4} --label loss=1% --echo 1048576 --sink 4194304
    # the matrix against the Linux node of kvasir_devices (or wiznet's build/host/wiznet_host), no board:
    python3 -B scripts/bridge_cell.py matrix --net-ns <kvasir_devices>/test/net_live/net_ns.py \\
        --bridge <build>/net_live/net_bridge --node <build>/net_live/host_node_static --seeds 1-5 \\
        --cell 'lost-updates:--a-to-b loss=100% --a-to-b-only window-update' --slow-download 524288
    # against a board on a cable (the wire up first: sudo -n net_host_link up wire kvwire0 <user> <interface>):
    ... matrix ... --device macvtap:kvwire0 --address4 10.42.0.1/24 --peer4 10.42.0.65

    # B032's shape: the node's sink a slow application, every window update it sends lost - only its answer to
    # the kernel's zero-window probe reopens the window:
    ... matrix ... --node <build>/net_live/host_node_static --node-arg=--sink-pace --node-arg=64 --sink 1048576 \
        --cell 'lost-updates-in:--b-to-a loss=100% --b-to-a-only window-update'

Workloads, in this order, each only if asked for:
  --echo N           N checked octets through the echo port (8080), sent and read back at once;
  --sink N           N octets into the sink port (8081) - the device's receive window;
  --slow-download N  N octets of the checked stream (checked_stream.py) from the source port (8082) into a reader with
                     SO_RCVBUF 4 KiB that takes 1 KiB every 10 ms: the PC's window shuts and opens again, the device
                     has to probe it - with the PC's window updates lost (`--a-to-b-only window-update`), only the
                     answer to its probe reopens it (B032's precondition on every seed, not on one in five).
A workload that moves no octet for --stall seconds (default 30) has hung: the cell fails. The metrics (8083) are read
before and after; what moved is printed with the cell (a node's or firmware's `net.` and `drv.` counters).

Output: one line `CELL {json}` a cell; exit status 0 when every workload of every cell finished and checked out, 1
otherwise, 2 for bad arguments. The wire's own counts (net_bridge's last lines) are net_ns.py's output beside it.
Bridge seeds decide per frame: one more connection in a cell moves every later drop, so keep a cell's workloads fixed
when a stall is to come back with the same seed.
"""
import argparse
import json
import os
import random
import shlex
import socket
import subprocess
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import checked_stream  # noqa: E402
import net_metrics  # noqa: E402

ECHO_PORT, SINK_PORT, SOURCE_PORT, ADMIN_PORT = 8080, 8081, 8082, 8083
SLOW_RCVBUF = 4096
SLOW_READ = 1024
SLOW_PAUSE = 0.010   # seconds between two reads of the slow reader


def metrics(host):
    for _ in range(5):
        try:
            return net_metrics.fetch(host, ADMIN_PORT, timeout=10)
        except OSError:
            time.sleep(1)
    return {}


class Stalled(Exception):
    """No octet moved for the stall bound."""


def echo(host, count, stall):
    payload = random.Random(1).randbytes(count)
    with socket.create_connection((host, ECHO_PORT), timeout=stall) as s:
        got = bytearray()
        sent = 0
        view = memoryview(payload)
        while len(got) < count:
            if sent < count:
                sent += s.send(view[sent:sent + 4096])
            try:
                chunk = s.recv(65536)
            except socket.timeout as error:
                raise Stalled(
                    f'echo: nothing for {stall} s at {len(got)} of {count} octets') from error
            if not chunk:
                break
            got += chunk
    return {'echo_ok': bytes(got) == payload}


def sink(host, count, stall):
    with socket.create_connection((host, SINK_PORT), timeout=stall) as s:
        chunk = bytes(8192)
        sent = 0
        try:
            while sent < count:
                sent += s.send(chunk[:min(len(chunk), count - sent)])
            s.shutdown(socket.SHUT_WR)
            s.recv(1)
        except socket.timeout as error:
            raise Stalled(
                f'sink: nothing for {stall} s at {sent} of {count} octets') from error
    return {'sink_ok': True}


def slow_download(host, count, stall):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # before connect: the window scale follows it
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SLOW_RCVBUF)
    s.settimeout(stall)
    with s:
        s.connect((host, SOURCE_PORT))
        got = 0
        while got < count:
            try:
                chunk = s.recv(min(SLOW_READ, count - got))
            except socket.timeout as error:
                raise Stalled(
                    f'slow-download: nothing for {stall} s at {got} of {count} octets') from error
            if not chunk:
                return {'slow_download_ok': False, 'slow_download_err': f'closed at {got} of {count}'}
            wrong = checked_stream.first_wrong(chunk, got)
            if wrong >= 0:
                return {'slow_download_ok': False, 'slow_download_err': f'octet {got + wrong} is wrong'}
            got += len(chunk)
            time.sleep(SLOW_PAUSE)
    return {'slow_download_ok': True}


def run_cell(options):
    before = metrics(options.host)
    result = {'cell': options.label}
    ok = True
    for name, count, work in (('echo', options.echo, echo), ('sink', options.sink, sink),
                              ('slow_download', options.slow_download, slow_download)):
        if not count:
            continue
        started = time.monotonic()
        try:
            outcome = work(options.host, count, options.stall)
        except (OSError, Stalled) as error:
            outcome = {f'{name}_ok': False, f'{name}_err': str(
                error) if isinstance(error, Stalled) else repr(error)}
        outcome[f'{name}_s'] = round(time.monotonic() - started, 2)
        if outcome.get(f'{name}_ok'):
            outcome[f'{name}_mbit'] = round(
                count * 8 / max(outcome[f'{name}_s'], 1e-3) / 1e6, 2)
        ok = ok and bool(outcome.get(f'{name}_ok'))
        result.update(outcome)
    after = metrics(options.host)
    result['moved'] = {k: after.get(k, 0) - before.get(k, 0) for k in sorted(after)
                       if after.get(k, 0) != before.get(k, 0)}
    result['ok'] = ok
    print('CELL ' + json.dumps(result), flush=True)
    return 0 if ok else 1


def seeds_of(text):
    first, _, last = text.partition('-')
    return range(int(first), int(last or first) + 1)


def run_matrix(options):
    workloads = []
    for name in ('echo', 'sink', 'slow_download'):
        if getattr(options, name):
            workloads += [f'--{name.replace("_", "-")}',
                          str(getattr(options, name))]
    failed = 0
    for cell in options.cell:
        label, _, bridge_args = cell.partition(':')
        for seed in seeds_of(options.seeds):
            command = [sys.executable, '-B', options.net_ns, '--bridge', options.bridge,
                       f'--bridge-arg=--seed', f'--bridge-arg={seed}']
            command += [
                f'--bridge-arg={arg}' for arg in shlex.split(bridge_args)]
            if options.node:
                command += ['--node', options.node] + \
                    [f'--node-arg={arg}' for arg in options.node_arg]
            else:
                command += ['--device', options.device, '--address4',
                            options.address4, '--peer4', options.peer4]
            target = '{ip4}' if options.node else options.peer4
            command += ['--', sys.executable, '-B', os.path.abspath(__file__), 'cell', target,
                        '--label', f'{label} seed {seed}', '--stall', str(options.stall), *workloads]
            print(f'=== {label} seed {seed}', flush=True)
            # The cell's own bound and net_ns.py's start and stop: a hang inside is a failed cell, never a hung run.
            bound = options.stall * (1 + len(workloads) // 2) + 120
            try:
                code = subprocess.run(
                    command, timeout=bound, check=False).returncode
            except subprocess.TimeoutExpired:
                print(
                    f'bridge_cell: {label} seed {seed}: no end after {bound} s', flush=True)
                code = 1
            failed += code != 0
    print(
        f'bridge_cell: {failed} of {len(options.cell) * len(seeds_of(options.seeds))} cell runs failed', flush=True)
    return 0 if failed == 0 else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='mode', required=True)
    for name in ('cell', 'matrix'):
        p = sub.add_parser(name)
        p.add_argument('--echo', type=int, default=0, metavar='OCTETS')
        p.add_argument('--sink', type=int, default=0, metavar='OCTETS')
        p.add_argument('--slow-download', type=int,
                       default=0, metavar='OCTETS')
        p.add_argument('--stall', type=int, default=30, metavar='SECONDS',
                       help='a workload that moves nothing this long has hung (default 30)')
        if name == 'cell':
            p.add_argument('host')
            p.add_argument('--label', default='cell')
        else:
            p.add_argument('--net-ns', required=True,
                           help="kvasir_devices' test/net_live/net_ns.py")
            p.add_argument('--bridge', required=True,
                           help='the net_bridge binary')
            p.add_argument(
                '--node', help='a node program (host_node_static, wiznet_host): no board')
            p.add_argument('--node-arg', action='append', default=[], metavar='ARG',
                           help="one more argument for the node (repeat): host_node's --sink-pace 100 makes the "
                                'sink a slow application')
            p.add_argument(
                '--device', help='macvtap:NAME - a board behind this machine\'s interface')
            p.add_argument(
                '--address4', help='this end on the board\'s link (with --device)')
            p.add_argument(
                '--peer4', help='the board\'s address (with --device)')
            p.add_argument('--seeds', default='1-5',
                           help='FIRST-LAST (default 1-5)')
            p.add_argument('--cell', action='append', required=True, metavar="'LABEL:BRIDGE ARGS'",
                           help="a cell: its label, a colon, net_bridge's arguments ('loss3:--a-to-b loss=3%%')")
    options = parser.parse_args()
    if not (options.echo or options.sink or options.slow_download):
        parser.error('no workload: --echo, --sink or --slow-download')
    if options.mode == 'cell':
        return run_cell(options)
    if bool(options.node) == bool(options.device) or (options.device and not (options.address4 and options.peer4)):
        parser.error('either --node, or --device with --address4 and --peer4')
    return run_matrix(options)


if __name__ == '__main__':
    sys.exit(main())
