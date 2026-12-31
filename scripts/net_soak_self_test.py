#!/usr/bin/env python3
"""The self-test of net_soak.py: `net_soak.py --self-test` or this file. Needs no device.

First what it counts and how it judges, with recorded numbers. Then the whole program, its load threads and all, against
a made-up board on a made-up clock: what the board does wrong is the case, and what the program says of it."""
import contextlib
import heapq
import io
import itertools
import socket
import struct
import sys
import threading
import types
from unittest import mock

import net_soak


class Clock:
    """The `time` and the `threading` of a program whose threads take turns: one runs until it sleeps, then the one that
    wakes first, and the clock stands at that moment. Nobody waits, and each run is like the last."""

    Event = threading.Event

    def __init__(self):
        self.now = 1000.0
        self.asleep = []
        self.order = itertools.count()

    def time(self):
        return self.now

    monotonic = perf_counter = time

    def wakes_at(self, when):
        wake = threading.Event()
        heapq.heappush(self.asleep, (when, next(self.order), wake))
        return wake

    def next(self):
        self.now, _, wake = heapq.heappop(self.asleep)
        wake.set()

    def sleep(self, seconds):
        wake = self.wakes_at(self.now + seconds)
        self.next()
        wake.wait()

    def Thread(self, target, args, daemon):  # noqa: N802 (threading's name)
        return Thread(self, target, args, daemon)


class Thread:
    def __init__(self, clock, target, args, daemon):
        self.clock = clock
        self.thread = threading.Thread(
            target=self.run, args=(target, args), daemon=daemon)

    def start(self):
        self.turn = self.clock.wakes_at(self.clock.now)
        self.thread.start()

    def run(self, target, args):
        self.turn.wait()
        try:
            target(*args)
        finally:
            self.clock.next()


class Board:
    """Healthy, but for what `wrong` says. Times are seconds of the load."""

    NEVER = 1e9

    def __init__(self, clock, **wrong):
        self.clock, self.began = clock, clock.now
        self.link = wrong.pop("link", "t1s")
        # {upload: (since, until)}
        self.stands = wrong.pop("stands", {})
        # {"upload" or "probe": when}, once
        self.breaks = wrong.pop("breaks", {})
        # every connection is gone, the sink counts from 0
        self.restarts = wrong.pop("restarts", self.NEVER)
        # each so many-th datagram
        self.loses = wrong.pop("loses", 0)
        # the sink says nothing of what it counted
        self.mute = wrong.pop("mute", False)
        # since when no echo comes back
        self.silent = wrong.pop("silent", self.NEVER)
        # since when an echo takes so many times as long
        self.slow = wrong.pop("slow", (self.NEVER, 1))
        # since when an upload does
        self.narrow = wrong.pop("narrow", (self.NEVER, 1))
        assert not wrong, wrong
        self.sent = 0
        self.uploads = []
        self.counted = 500                                      # of an earlier load

    def at(self):
        return self.clock.now - self.began

    def admin(self, _host, command):
        return self.link and command == "status" and f"build 2026-12-23 {self.link}_sanitize/Os 1234\n"

    def restart(self):
        if self.at() >= self.restarts:
            self.restarts, self.counted, self.breaks = self.NEVER, 0, {
                "upload": 0, "probe": 0}

    def breaks_now(self, which):
        self.restart()
        if self.at() >= self.breaks.get(which, self.NEVER):
            del self.breaks[which]
            raise ConnectionResetError(104, "Connection reset by peer")


class Socket:
    def __init__(self, board, _family, _kind):
        self.board, self.acked, self.closed, self.back = board, 0, False, b""

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self in self.board.uploads:
            self.board.uploads[self.board.uploads.index(self)] = None
        self.closed = True

    def settimeout(self, seconds):
        self.timeout = seconds

    def setsockopt(self, *_):
        pass

    def connect(self, address):
        self.port = address[1]
        if self.port == net_soak.SINK_PORT:
            # In the place of the one that was closed, or as one more.
            uploads = self.board.uploads
            if None in uploads:
                uploads[uploads.index(None)] = self
            else:
                uploads.append(self)

    def waits(self, seconds):
        """The board needs that long, or the program has had enough."""
        self.board.clock.sleep(min(seconds, self.timeout))
        if seconds >= self.timeout:
            raise TimeoutError("timed out")

    def send(self, data):
        if self.port == net_soak.UDP_SINK_PORT:
            assert data == b"STAT"
            return 4
        board = self.board
        since, until = board.stands.get(board.uploads.index(self) + 1, (0, 0))
        narrow_since, times = board.narrow
        self.waits(max(0.01 * (times if board.at() >= narrow_since else 1),
                       until - board.at() if board.at() >= since else 0))
        board.breaks_now("upload")
        self.acked += len(data)
        return len(data)

    def sendall(self, data):
        self.back = data

    def recv(self, limit):
        board = self.board
        if self.port == net_soak.UDP_SINK_PORT:
            self.waits(self.timeout if board.mute else 0.001)
            board.restart()
            return struct.pack(">II", 1024 * board.counted, board.counted)
        slow_since, times = board.slow
        self.waits(board.NEVER if board.at() >= board.silent else 0.006 *
                   (times if board.at() >= slow_since else 1))
        if self.back.startswith(b"latency"):
            board.breaks_now("probe")
        back, self.back = self.back[:limit], self.back[limit:]
        return back

    def sendto(self, _data, _address):
        board = self.board
        board.restart()
        board.sent += 1
        board.counted += not (board.loses and board.sent % board.loses == 0)

    def progress(self):
        return (None, None) if self.closed else (self.acked, 1)


def run_against(**wrong):
    """(exit status, what the program fails it for, its lines for soak.py) of 30 s against such a board."""
    clock = Clock()
    board = Board(clock, **wrong)
    said = io.StringIO()
    sockets = types.SimpleNamespace(
        **{**vars(socket), "socket": lambda *kind: Socket(board, *kind)})
    with mock.patch.multiple(net_soak, time=clock, threading=clock, socket=sockets, devlib=board, _COLOR=False,
                             progress=lambda connection: connection.progress() if connection else (None, None)), \
            mock.patch.object(sys, "argv", ["net_soak.py", "192.0.2.7", "--seconds", "30"]), \
            contextlib.redirect_stdout(said):
        status = net_soak.main()
        clock.sleep(10)     # the last of its threads goes home
    lines = said.getvalue().splitlines()
    return status, [line[8:] for line in lines if line.startswith("  FAIL: ")], [
        line for line in lines if line.startswith(("  [", "  TCP throughput drift"))]


def judges(expect):
    """Each count by itself."""
    # As recorded: a stream that moved, stood, was given up after 10 s, connected again and moved.
    def stood(*samples):
        """The longest standstills of an upload whose (time, acknowledged, queued) are these: at the opening, later."""
        upload = net_soak.Upload()
        with mock.patch.object(net_soak, "progress", tuple):
            for now, *upload.connection in samples:
                upload.look(now)
        return list(upload.longest.values())

    none, later = (0.0, 0.0), (0.0, 2.0)
    expect("an upload that moves", stood(
        (0, 1, 9), (1, 5, 9), (2, 9, 9), (3, 11, 9)), [none, later])
    expect("... that stands", stood((0, 1, 9), (6, 5, 9), (7, 5, 9), (9.5, 5, 9), (10, 6, 9), (11, 6, 9)),
           [none, (3.5, 6)])
    expect("... at the opening, and less later", stood(
        (0, 1, 9), (1.5, 5, 9), (2, 5, 9), (3, 5, 9), (4, 6, 9), (5, 6, 9)), [(1.5, 1.5), (1, 4)])
    expect("... given up and connected again: one standstill", stood(
        (0, 1, 9), (40, 5, 9), (50, 5, 9), (50.25, None, None), (50.5, 1, 9), (51, 7, 9)), [none, (10.25, 40)])
    expect("... never accepted", stood(
        (0, None, None), (3, None, None)), [(3, 0.0), later])
    expect("... with nothing to send: the PC's", stood(
        (0, 1, 9), (5, 5, 0), (9, 5, 0), (10, 5, 9)), [none, (1, 9)])

    def standstill(*longest):
        return net_soak.standstill([types.SimpleNamespace(longest=dict(enumerate(stood))) for stood in longest])

    expect("two uploads, one stood", standstill([none, (0.24, 3.0)], [none, (10.2, 57.4)]), (
        "standstill", False, "an upload stood for 10.20 s at most (upload 2 from t=57s on), bound 1 s"))
    expect("a lost SYN, and little later: the bound of the opening", standstill([(1.64, 0.3), (0.39, 9.0)]), (
        "standstill", True, "an upload stood for 1.64 s at most (upload 1 from t=0s on), bound 2 s"))
    expect("... that covers no later one", standstill([(1.64, 0.3), (1.49, 97.0)])[1:], (
        False, "an upload stood for 1.49 s at most (upload 1 from t=97s on), bound 1 s"))
    expect("two lost SYNs", standstill([(3.0, 0.0), later])[1], False)
    expect("a segment lost twice in a row, three times", [
        standstill([none, (stood, 2.0)])[1] for stood in (0.65, 1.4)], [True, False])
    expect("no connection broke", net_soak.reconnects([]),
           ("reconnects", True, "0 connection(s) broke, bound 0"))
    expect("one did", net_soak.reconnects([(67.6, "an upload", "TimeoutError: timed out")]), (
        "reconnects", False, "1 connection(s) broke, bound 0; t=68s an upload: TimeoutError: timed out"))
    # Of 29312: what the worst healthy run and the best overrun one of each link lost, 2026-11-24 to 12-23.
    udp_loss = net_soak.udp_loss
    for link, healthy, overrun in (("wired", 0, 537), ("dual", 25, 277), ("t1s", 29, 325), ("ch390", 3, 633),
                                   ("wifi", 108, 1500)):
        expect(f"{link}: a healthy run, one that overran, a third of it", [
            udp_loss(link, 29312, 29312 - lost)[1] for lost in (healthy, overrun, overrun // 3)], [True, False, False])
    expect("the line", udp_loss("t1s", 29312, 27349)[
           2], "loss 6.70 % (1963 of 29312), bound 0.3 % on t1s")
    expect("a board that does not say what it is: the strictest", [
        udp_loss(None, 1000, 1000 - lost)[1] for lost in (1, 2)], [True, False])
    expect("a sink that does not say", udp_loss("t1s", 29312, None)[1], False)
    expect("nothing sent", udp_loss("t1s", 0, 0)[1], False)

    # The kernel's words for a connection: the peer has read 5000 octets when its answer comes.
    progress = net_soak.progress
    with socket.create_server(("127.0.0.1", 0)) as server, socket.create_connection(server.getsockname()) as near:
        far, _ = server.accept()
        with far:
            near.sendall(bytes(5000))
            far.recv(5000, socket.MSG_WAITALL)
            far.sendall(b"x")
            near.recv(1)
            expect("acknowledged (the opening counts as one), and nothing queued", progress(
                near), (5001, 0))
            near.setblocking(False)
            with contextlib.suppress(BlockingIOError):
                while near.send(bytes(65536)):
                    pass
            expect("queued, to a peer that reads nothing",
                   progress(near)[1] > 0, True)
    expect("a closed connection", progress(near), (None, None))
    expect("none", progress(None), (None, None))

    def arrived(before, *counts):
        with mock.patch.object(net_soak, "udp_sink_count", lambda _host, left=iter(counts): next(left)):
            return net_soak.arrived_since("192.0.2.7", before, pause=0)

    expect("what arrived, when it no longer moves",
           arrived(100, 300, 340, 340), 240)
    expect("... after a restart", arrived(100, 40, 40), 40)
    expect("... no first answer", arrived(None, 340, 340), None)
    expect("... no last one", arrived(100, 300, None), None)


RESET = "ConnectionResetError: [Errno 104] Connection reset by peer"
TIMED_OUT = "TimeoutError: timed out"


def whole_program(expect):
    # Two uploads, 100 times 4096 octets a second each: 8.2 MB in each third of the 30 s.
    expect("a healthy board", run_against(), (0, [], [
        "  TCP throughput drift 8.2 -> 8.2 MB per third",
        "  [PASS] standstill  an upload stood for 0.00 s at most (upload 2 from t=2s on), bound 1 s",
        "  [PASS] reconnects  0 connection(s) broke, bound 0",
        "  [PASS] udp-loss  loss 0.00 % (0 of 7325), bound 0.3 % on t1s"]))
    expect("... whose uploads are faster until the datagrams come", run_against(narrow=(2, 1.6))[2][0],
           "  TCP throughput drift 5.1 -> 5.1 MB per third")
    for what, wrong, status, *fails in (
            ("an upload that stands for 1.9 s from the start",
             {"stands": {1: (0, 1.9)}}, 0),
            ("... for 0.9 s later", {"stands": {1: (10, 10.9)}}, 0),
            ("... for 1.4 s", {"stands": {2: (10, 11.4)}}, 1,
             "standstill: an upload stood for 1.36 s at most (upload 2 from t=10s on), bound 1 s"),
            # The next connection's handshake is an answer.
            ("... for 12 s", {"stands": {2: (10, 22)}}, 1,
             "standstill: an upload stood for 10.48 s at most (upload 2 from t=10s on), bound 1 s",
             f"reconnects: 1 connection(s) broke, bound 0; t=20s an upload: {TIMED_OUT}"),
            ("an upload that breaks", {"breaks": {"upload": 10}}, 1,
             f"reconnects: 1 connection(s) broke, bound 0; t=10s an upload: {RESET}"),
            ("the latency probe's connection", {"breaks": {"probe": 12}}, 1,
             f"reconnects: 1 connection(s) broke, bound 0; t=12s the latency probe: {RESET}"),
            ("one datagram in 100 lost", {"loses": 100}, 1,
             "udp-loss: loss 1.00 % (73 of 7325), bound 0.3 % on t1s"),
            ("one in 400", {"loses": 400}, 0),
            ("... on the CH390", {"loses": 400, "link": "ch390"}, 1,
             "udp-loss: loss 0.25 % (18 of 7325), bound 0.1 % on ch390"),
            ("... on a board that does not say what it is", {"loses": 400, "link": None}, 1,
             "udp-loss: loss 0.25 % (18 of 7325), bound 0.1 % on an unknown link"),
            ("a sink that does not say", {"mute": True}, 1,
             "udp-loss: 7325 datagrams sent, and the sink did not say how many arrived"),
            ("a restart", {"restarts": 16}, 1,
             f"reconnects: 2 connection(s) broke, bound 0; t=16s an upload: {RESET}; t=16s the latency probe: {RESET}",
             "udp-loss: loss 53.49 % (3918 of 7325), bound 0.3 % on t1s"),
            ("no echo in the last third", {"silent": 15}, 1,
             "no latency samples in the final third (device stopped responding)",
             "reconnects: 3 connection(s) broke, bound 0" + "".join(
                 f"; t={when}s the latency probe: {TIMED_OUT}" for when in (20, 26, 31))),
            ("no echo at all", {"silent": 0}, 1),
            ("echoes that take ten times as long", {"slow": (15, 10)}, 1,
             "latency degraded over the run (6.0 -> 60.0 ms)"),
            ("uploads that take four times as long", {
             "narrow": (12, 4)}, 1, "TCP throughput collapsed over the run"),
            ("uploads that take a hundred times as long", {"narrow": (0, 100)}, 1,
             "the bulk TCP streams carried 0.07 Mbit/s, less than 1.0")):
        expect(what, run_against(**wrong)[:2], (status, fails))


def run():
    failed = []

    def expect(what, got, wanted):
        if got != wanted:
            failed.append(f"{what}: {got!r}, expected {wanted!r}")

    judges(expect)
    whole_program(expect)
    for line in failed:
        print(f"net_soak: {line}")
    print(f"net_soak: {'FAILED' if failed else 'ok'} (self-test)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run())
