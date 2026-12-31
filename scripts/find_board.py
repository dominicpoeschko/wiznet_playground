#!/usr/bin/env python3
"""Where the board of a target answers, told by what runs on it: its address, or why there is none to give.

    ./scripts/find_board.py wifi_sanitize            # prints the address of the radio board
    ./scripts/find_board.py wifi_sanitize --wait 90  # asks again until it answers, or so many seconds are over
    ./scripts/find_board.py --self-test     # against recorded answers

devcheck.sh asks it behind a flash, before anything is tested. With several boards on the bench an answer says little
by itself: multicast DNS is heard from every network of this PC, whoever was asked, and the first address heard was
once the W5500 board's while the radio was joining. So whoever answered is asked for its `status`, and only a board
whose image is one of the target's board (the `build` line: weather.py backend_of) is taken. Two of them, or none when
the time is over: no guess, but the list of what answered, and exit status 1.

Who is asked: every address heard by multicast DNS for the name the board's image carries (NetCfg::hostname), on every
network of this PC, each round anew - the radio is still joining and the T1S board waiting for its lease right behind a
flash, and the CH390 board's port has no address until its image switched the PHY on -, the neighbours with the MAC its
image carries (NetCfg::mac), and the address of a board that has a fixed one.
"""
import argparse
import concurrent.futures
import re
import socket
import subprocess
import sys
import time
import typing

import mdns_query
import weather

ADMIN_PORT = 8083
# The board a backend's image is for: the W5500 board has two of them.
BOARD_OF = {'ch390': 'ch390', 't1s': 't1s',
            'wifi': 'wifi', 'wired': 'w5500', 'dual': 'w5500'}


class Board(typing.NamedTuple):
    hostname: str       # NetCfg::hostname
    mac: str = ''       # NetCfg::mac, where it is the image's own
    fixed: str = ''     # an address nobody gives it


BOARDS = {'ch390': Board('rp2350-ch390', mac='de:ad:be:ef:00:04'),
          't1s': Board('rp2350-t1s', mac='de:ad:be:ef:00:03'),
          'wifi': Board('rp2350-cyw43'),
          'w5500': Board('rp2350-wiznet', fixed='10.42.0.65')}


def board_of(target):
    """The board an image target is for, None for no network image."""
    return BOARD_OF.get(weather.backend_of(f'build x {target}/x y\n'))


def of_board(board, answers):
    """Of `answers`, {address: its `status`, None for none}, the addresses where an image of this board runs."""
    return [address for address, status in answers.items() if BOARD_OF.get(weather.backend_of(status)) == board]


def report(target, board, found, answers, waited):
    """The lines that say why there is no address, and what to do."""
    line = 'DEVICE_IP={} ./scripts/devcheck.sh ' + target
    out = [f'{len(found)} boards answer with an image of the {board} board; which one is meant?' if found else
           f'no board answers with an image of the {board} board' + (f' within {waited:.0f} s' if waited else '')]
    for address, status in answers.items():
        build = re.search(r'^build (.*)$', status or '', re.M)
        out.append(f'  {address:<15} ' + (build.group(1)
                   if build else f'no `status` on port {ADMIN_PORT}'))
    if not answers:
        out.append(
            '  nothing answered at all: is the board up, and on a network of this PC?')
    return out + [f'  {line.format(address)}' for address in found or ['<its address>']]


def networks(listing=None):
    """This PC's own IPv4 addresses, one a network."""
    if listing is None:
        listing = subprocess.run(['ip', '-4', '-o', 'addr', 'show', 'up', 'scope', 'global'],
                                 capture_output=True, text=True).stdout
    return re.findall(r' inet ([\d.]+)/', listing)


def neighbours(mac, listing=None):
    """The IPv4 addresses the PC knows this MAC by."""
    if listing is None:
        listing = subprocess.run(
            ['ip', '-4', 'neigh'], capture_output=True, text=True).stdout
    return [line.split()[0] for line in listing.splitlines() if mac in line.lower().split()]


def heard(board, timeout=2.0):
    """Every address that may be the board's: of whoever answers on any network, the neighbours', its fixed one."""
    def on(address):
        try:
            return [answer['addr'] for answer in mdns_query.answers(
                board.hostname, unicast=False, iface_ip=address, timeout=timeout)]
        except OSError:     # a network that just went
            return []
    with concurrent.futures.ThreadPoolExecutor() as pool:
        spoken = [address for some in pool.map(
            on, networks()) for address in some]
    return [address for address in (board.fixed, *neighbours(board.mac), *spoken) if address]


def search(board, wait, hear=heard, ask=mdns_query.device_status, clock=time.monotonic, sleep=time.sleep):
    """(the addresses where the board answers, {address: status} of all that answered), as soon as there is one."""
    until, answers = clock() + wait, {}
    while True:
        addresses = list(dict.fromkeys(hear(BOARDS[board])))
        with concurrent.futures.ThreadPoolExecutor() as pool:
            answers.update(zip(addresses, pool.map(ask, addresses)))
        found = of_board(board, answers)
        if found or clock() >= until:
            return found, answers
        sleep(2.0)


def self_test():
    failed = 0

    def expect(what, got, wanted):
        nonlocal failed
        failed += got != wanted
        print(f'  {"ok    " if got == wanted else "FAILED"} {what}' + (
            '' if got == wanted else f': {got!r}, wanted {wanted!r}'))

    def status(hostname, image):
        return (f'hostname {hostname}\nrole wired\n'
                f'build rp2350_template(0.1.0+84b378c.dirty 2026-12-23 00:31:37 {image}/size Clang-23.1.7)\nend\n')

    # The night of four boards: the W5500 board's address was heard first, whoever was asked for.
    w5500, radio, ch390, t1s, printer = (
        '192.0.2.65', '198.51.100.36', '192.0.2.133', '192.0.2.197', '198.51.100.225')
    night = {w5500: status('rp2350-wiznet', 'dual_sanitize'), printer: None,
             radio: status('rp2350-cyw43', 'wifi_sanitize'), ch390: status('rp2350-ch390', 'ch390_release_log'),
             t1s: status('rp2350-t1s', 't1s_sanitize')}
    expect('four boards and a printer answer: each target finds its own',
           {board: of_board(board, night) for board in BOARDS},
           {'ch390': [ch390], 't1s': [t1s], 'wifi': [radio], 'w5500': [w5500]})
    expect('the image tells the board, not the name it goes by',
           of_board('w5500', {t1s: status('rp2350-t1s', 'release_log')}), [t1s])
    images = ('wifi_sanitize', 'ch390_release_log', 't1s_debug', 'release_log', 'dual_sanitize', 'usb_tty_debug',
              'ghost_release')
    expect('the board of a target', [board_of(target) for target in images],
           ['wifi', 'ch390', 't1s', 'w5500', 'w5500', None, None])

    class Bench:
        """Rounds of answers and a clock nobody waits for."""

        def __init__(self, *rounds):
            self.rounds, self.now, self.asked, self.statuses = list(
                rounds), 0.0, 0, 0

        def hear(self, _):
            self.answers = self.rounds[min(self.asked, len(self.rounds) - 1)]
            self.asked += 1
            return list(self.answers) * 2       # heard on two networks

        def ask(self, address):
            self.statuses += 1
            return self.answers[address]

        def sleep(self, seconds):
            self.now += seconds

        def search(self, board, wait):
            return search(board, wait, self.hear, self.ask, lambda: self.now, self.sleep)

    joining = {address: said for address,
               said in night.items() if address != radio}
    bench = Bench(joining, joining, night)
    expect('a radio still joining: asked again, and nobody else taken meanwhile',
           (bench.search('wifi', 90)[0], bench.asked), ([radio], 3))
    expect('heard on two networks, asked once a round',
           bench.statuses, 2 * len(joining) + len(night))
    expect('who answered in an earlier round only is in the list too',
           list(Bench({ch390: night[ch390]}, {t1s: night[t1s]}).search('wifi', 3)[1]), [ch390, t1s])
    bench = Bench({**night, radio: None}, night)
    expect('one that is up and does not answer yet is asked again',
           bench.search('wifi', 90)[0], [radio])
    found, answers = Bench(joining).search('wifi', 90)
    lines = report('wifi_sanitize', 'wifi', found, answers, 90)
    expect('none: the time is over, and everybody who answered is listed',
           (found, lines[0], len(lines), [
            address for address in joining if address in '\n'.join(lines)], lines[-1]),
           ([], 'no board answers with an image of the wifi board within 90 s', len(joining) + 2, list(joining),
            '  DEVICE_IP=<its address> ./scripts/devcheck.sh wifi_sanitize'))
    twin = '198.51.100.37'
    found, answers = Bench(
        {**night, twin: status('rp2350-cyw43', 'wifi_release_log')}).search('wifi', 90)
    lines = report('wifi_sanitize', 'wifi', found, answers, 90)
    expect('two: no guess, and a line for each', (found, lines[0], lines[-2:]), (
        [radio, twin], '2 boards answer with an image of the wifi board; which one is meant?',
        [f'  DEVICE_IP={address} ./scripts/devcheck.sh wifi_sanitize' for address in (radio, twin)]))
    expect('nobody at all', report('t1s_debug', 't1s', [], {}, 0)[:2], [
        'no board answers with an image of the t1s board',
        '  nothing answered at all: is the board up, and on a network of this PC?'])
    expect('the networks of this PC', networks(
        '2: eth0    inet 192.0.2.1/24 brd 192.0.2.255 scope global noprefixroute eth0\\       valid_lft forever\n'
        '3: wlan0    inet 198.51.100.7/24 scope global dynamic wlan0\\       valid_lft 7 preferred_lft 7\n'),
        ['192.0.2.1', '198.51.100.7'])
    table = '192.0.2.133 dev eth1 lladdr de:ad:be:ef:00:04 REACHABLE\n192.0.2.9 dev eth1  FAILED\n'
    expect('the neighbours with a MAC, and none for a board without one',
           [neighbours(BOARDS[board].mac, table) for board in ('ch390', 't1s', 'wifi')], [[ch390], [], []])
    print('find_board self-test: ' +
          ('ok' if not failed else f'{failed} FAILED'))
    return 1 if failed else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        'target', nargs='?', help='the image whose board is looked for (wifi_sanitize)')
    parser.add_argument('--wait', type=float, default=0.0,
                        help='ask again for so many seconds')
    parser.add_argument('--self-test', action='store_true')
    options = parser.parse_args()
    if options.self_test:
        return self_test()
    board = board_of(options.target or '')
    if board is None:
        parser.error(f'no image of a board: {options.target}')
    found, answers = search(board, options.wait)
    if len(found) != 1:
        print('\n'.join(report(options.target, board, found,
              answers, options.wait)), file=sys.stderr)
        return 1
    print(found[0])
    return 0


if __name__ == '__main__':
    sys.exit(main())
