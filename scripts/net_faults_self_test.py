#!/usr/bin/env python3
"""The self-test of net_faults.py and fault_judge.py: `net_faults.py --self-test` or this file. Needs no device.

Two parts. RECORDED holds what the boards counted in earlier runs, and every table has to call them right, and wrong
once a count is one off. The rest runs the suite's own cases against a made-up device on a made-up clock: what the
device does wrong is the case, and what the suite has to say of it."""
import contextlib
import socket
import sys
import threading
import types
from unittest import mock

import checked_stream
import fault_excuses
import fault_judge
import net_faults

W5500, T1S, CH390 = fault_judge.W5500, fault_judge.T1S, fault_judge.CH390
RADIO, LINUX = fault_judge.RADIO, fault_judge.LINUX

# (table, case, what moved), out of the firmware's own `driver health` and `net:` log lines of runs on the boards
# (LINUX: of a run of the process): the `drv.` counters, and of the `net.` ones those a case is about.
RECORDED = [
    (W5500, "spi_wedge", {"drv.spi_wedges": 1, "drv.chain_cuts": 14}),
    (W5500, "send_ok_lost", {"drv.send_timeouts": 1, "drv.chain_cuts": 22}),
    (W5500, "rx_corrupt_len", {"drv.forced_flushes": 1,
     "drv.chain_cuts": 8, "net.tcp_retransmit_timeouts": 1}),
    (W5500, "rx_stall", {"drv.rx_stalls": 1, "drv.stage_lost": 4}),
    (W5500, "cmd_q_stall", {"drv.cmd_q_stalls": 1, "drv.stage_lost": 6}),
    (W5500, "tx_drop", {"drv.injected_drops": 15,
     "net.tcp_retransmit_timeouts": 8}),
    (W5500, "rx_drop", {"net.tcp_retransmit_timeouts": 2}),
    (W5500, "pool_exhaust", {
     "net.packet_pool_exhausted": 5, "net.tcp_segments_refused": 5}),
    (W5500, "stage_overflow", {
     "drv.stage_drops": 40, "net.tcp_segments_refused": 40}),
    (W5500, "dhcp_expire", {"net.dhcp_leases_acquired": 1}),
    (T1S, "cmd_q_stall", {"drv.cmd_q_stalls": 1,
     "drv.stage_lost": 4, "net.tcp_retransmit_timeouts": 3}),
    (T1S, "spi_wedge", {"drv.txn_stalls": 1,
     "drv.stage_lost": 4, "net.tcp_retransmit_timeouts": 5}),
    (T1S, "spi_wedge", {"drv.txn_stalls": 1,
     "drv.stage_drops": 23, "net.tcp_segments_refused": 146}),
    (T1S, "send_ok_lost", {"drv.tx_stalls": 1, "drv.stage_lost": 10}),
    (T1S, "tx_drop", {"drv.injected_drops": 15}),
    (T1S, "pool_exhaust", {"net.packet_pool_exhausted": 5}),
    (T1S, "stage_overflow", {"drv.stage_drops": 40}),
    (T1S, "dhcp_expire", {"net.dhcp_leases_acquired": 1}),
    (CH390, "spi_wedge", {"drv.spi_wedges": 1}),
    (CH390, "send_ok_lost", {
     "drv.tx_timeouts": 1, "drv.stage_lost": 5, "net.tcp_retransmit_timeouts": 3}),
    (CH390, "rx_corrupt_len", {
     "drv.rx_pointer_resets": 1, "net.tcp_retransmit_timeouts": 1}),
    (CH390, "rx_stall", {"drv.chain_stalls": 1, "drv.stage_lost": 4}),
    (CH390, "cmd_q_stall", {"drv.cmd_q_stalls": 1, "drv.stage_lost": 5}),
    (CH390, "tx_drop", {"drv.injected_drops": 15}),
    (CH390, "pool_exhaust", {"net.packet_pool_exhausted": 5}),
    (CH390, "stage_overflow", {"drv.stage_drops": 40}),
    (CH390, "dhcp_expire", {
     "net.dhcp_leases_acquired": 1, "net.tcp_address_lost": 3}),
    (RADIO, "send_ok_lost", {"drv.tx_credit_stalls": 1, "drv.chip_restarts": 1, "drv.eventless_frames": 2,
                             "drv.stage_lost": 14, "net.dhcp_leases_acquired": 1}),
    (RADIO, "tx_drop", {"drv.injected_drops": 15, "drv.ioctl_failures": 1}),
    (RADIO, "rx_drop", {"drv.injected_drops": 60}),
    (RADIO, "pool_exhaust", {"net.packet_pool_exhausted": 2}),
    (LINUX, "pool_exhaust", {
     "net.packet_pool_exhausted": 2, "drv.rx_copied": 1, "drv.frames_read": 1914}),
]


class Clock:
    """time.monotonic() and time.sleep() that nobody waits for; every step of it is a turn of what is registered."""

    TICK = 0.005

    def __init__(self):
        self.now = 1000.0
        self.turns = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        until = self.now + seconds
        while self.now < until:
            self.now += self.TICK
            for turn in list(self.turns):
                turn()


class EchoSocket:
    """The device's end of the checked connection: what is sent comes back, as the device's behaviour has it."""

    def __init__(self, device):
        self.device = device
        self.back = bytearray()
        self.taken = 0
        self.shut = False
        self.closed = False

    def setblocking(self, _flag):
        pass

    def send(self, data):
        self.device.stream_moved(self)
        if self.device.connection_reset:
            raise ConnectionResetError
        self.taken += len(data)
        self.back += data
        return len(data)

    def recv(self, limit):
        self.device.stream_moved(self)
        if self.device.connection_reset:
            raise ConnectionResetError
        if self.device.silent():
            raise BlockingIOError
        if self.back:
            data = bytes(self.back[:limit])
            del self.back[:limit]
            return data
        if self.shut and self.device.goes_on:
            # Bytes nobody sent, and the right ones for their place.
            self.device.goes_on = False
            return checked_stream.cut(checked_stream.slab(100), self.taken, 100)
        if self.shut and self.device.closes or self.device.hangs_up():
            return b""
        raise BlockingIOError

    def shutdown(self, _how):
        self.shut = True

    def close(self):
        self.closed = True


class Device:
    """A device that recovers from any fault within `outage`, counting `moves`, unless told to do something wrong."""

    def __init__(self, clock, table, moves, outage=1.0, **wrong):
        self.clock = clock
        self.table = table
        self.moves = moves
        self.outage = outage
        self.kind = None
        self.armed = 0
        self.armed_at = None
        self.connection_reset = False
        self.damaged = False
        self.closes = wrong.pop("closes", True)
        # it sends on after the last byte
        self.goes_on = wrong.pop("goes_on", False)
        # it closes the connection in the fault, with nothing lost
        self.ends = wrong.pop("ends", False)
        # what becomes of the stream's bytes during the fault
        self.damage = wrong.pop("damage", None)
        # the connection ends in the fault
        self.resets = wrong.pop("resets", False)
        self.restarts = wrong.pop("restarts", False)        # the whole device
        # what it answers to `fault <kind>`
        self.refuses = wrong.pop("refuses", None)
        # how often it says the fault fired (else: as armed)
        self.fires = wrong.pop("fires", None)
        # the connection stays, and never carries a byte again
        self.stream_dead = wrong.pop("stream_dead", False)
        # seconds from the arming until broadcasts arrive
        self.broadcast_after = wrong.pop("broadcast_after", None)
        # how many of them do from then on
        self.broadcast_share = wrong.pop("broadcast_share", 1.0)
        self.broadcast_before = wrong.pop("broadcast_before", 1.0)
        self.lacks = wrong.pop("lacks", ())
        # how many of its counter tables end early
        self.cuts = wrong.pop("cuts", 0)
        assert not wrong, wrong
        # No counter stands at zero: a judgement of the value in place of the difference has to show.
        names = {"net.frames_received", "net.tcp_retransmit_timeouts", "net.packet_pool_exhausted",
                 "net.dhcp_leases_acquired", "net.tcp_address_lost"} | set(moves)
        names |= {part for row in table.exact.values()
                  for key in row for part in key.split(" + ")}
        self.counters = {name: 7 for name in names if name not in self.lacks}

    def silent(self):
        if self.armed_at is None:
            return False
        return self.stream_dead or self.clock.now - self.armed_at < self.outage

    def hangs_up(self):
        return self.ends and self.armed_at is not None

    def admin(self, _host, command, timeout=15.0):
        words = command.split()
        if command == "metrics":
            self.counters["net.frames_received"] += 100
            lines = [f"{name} {value}\n" for name,
                     value in self.counters.items()] + ["end\n"]
            if self.cuts:
                self.cuts -= 1
                return "".join(lines[:1])
            return "".join(lines)
        if command == "fault":
            count = self.fires if self.fires is not None else self.armed
            return f"fault {self.kind} remaining 0 fired {count}"
        if words == ["fault", "none"]:
            return "fault cleared"
        assert words[0] == "fault", command
        if self.refuses is not None:
            return self.refuses
        self.kind, self.armed, self.armed_at = words[1], int(
            words[2]), self.clock.now
        for name, delta in self.moves.items():
            self.counters[name] += delta
        if self.restarts:
            self.counters = {name: 0 for name in self.counters}
        if self.armed_at is not None and timeout < self.outage:
            raise TimeoutError   # the reply is withheld with everything else
        return "fault armed"

    def echo_ok(self, _host, payload=b"", timeout=8):
        del payload, timeout
        return self.armed_at is None or self.clock.now - self.armed_at >= self.outage

    def stream_moved(self, sock):
        """The fault's work on the stream, once, when there is something of it under way."""
        if self.armed_at is None or self.damaged:
            return
        if self.resets:
            self.connection_reset = True
        if self.damage is not None and len(sock.back) >= 2 * fault_judge.CheckedStream.BLOCK:
            self.damage(sock.back)
            self.damaged = True

    def hears_broadcast(self):
        if self.armed_at is None:
            return self.broadcast_before
        if self.broadcast_after is None or self.clock.now - self.armed_at < self.broadcast_after:
            return 0.0
        return self.broadcast_share


class ProbeSocket:
    """The device's UDP echo port as the probe sees it."""

    HOST, BROADCAST = "192.0.2.7", "192.0.2.255"

    def __init__(self, device):
        self.device = device
        self.answers = []
        self.calls = 0

    def setsockopt(self, *_):
        pass

    def setblocking(self, _flag):
        pass

    def sendto(self, data, to):
        # A stranger's datagram and one of an earlier run come in any case: neither is the answer.
        self.answers += [(data, ("192.0.2.9", 9000)),
                         (bytes(8) + data[8:], (self.HOST, 9000))]
        if to[0] == self.BROADCAST:
            # Every share as an even pattern: 0.5 is every other one.
            self.calls += 1
            share = self.device.hears_broadcast()
            if int(self.calls * share) == int((self.calls - 1) * share):
                return
        elif not self.device.echo_ok(None):
            return
        self.answers.append((data, (self.HOST, 9000)))

    def recvfrom(self, _limit):
        if not self.answers:
            raise BlockingIOError
        return self.answers.pop(0)

    def close(self):
        pass


@contextlib.contextmanager
def made_up(device):
    """net_faults with `device` for its device, and the device's clock for the time."""
    clock = device.clock
    streams = []

    def open_stream(host):
        stream = fault_judge.CheckedStream(
            host, 8080, connect=lambda *_: EchoSocket(device), threaded=False)
        clock.turns.append(stream.step)
        streams.append(stream)
        return stream

    def open_probe(host, broadcast):
        return fault_judge.EchoProbe(host, broadcast, 9000, sock=ProbeSocket(device))

    with mock.patch.multiple(net_faults, admin=device.admin, echo_ok=device.echo_ok, time=clock,
                             traffic=lambda _host, seconds: clock.sleep(seconds), open_stream=open_stream,
                             open_probe=open_probe, DELTAS=[], LAST_READING=None), \
            mock.patch.multiple(fault_judge, time=clock, broadcast_address=lambda _host: ProbeSocket.BROADCAST):
        yield streams


def flip(back):
    back[700] ^= 0x01


def lose(back):
    del back[512:1024]


def double(back):
    back[1024:1024] = back[512:1024]


def swap(back):
    back[0:512], back[512:1024] = back[512:1024], back[0:512]


def surplus(back):
    offset_after = bytes(back[-512:])
    back += offset_after


class Tally:
    def __init__(self):
        self.count = 0
        self.failed = 0

    def expect(self, what, right, seen=""):
        self.count += 1
        if not right:
            self.failed += 1
            print(f"  [FAIL] {what}: {seen}")


def test_recorded(tally):
    for table, name, deltas in RECORDED:
        base = {key: 11 for key in deltas}
        after = {key: 11 + delta for key, delta in deltas.items()}
        counts = fault_judge.judge_counts(table, name, base, after)
        tally.expect(f"recorded {table.driver} {name}",
                     not counts.wrong and not counts.not_recorded, counts)
        tally.expect(
            f"recorded {table.driver} {name}: fault_judge has a row", name in table.exact)
        # The same run with any one judged count off by one.
        for key, want in table.exact[name].items():
            part = key.split(" + ")[0]
            most = want.most if isinstance(want, fault_judge.AtMost) else None
            for off in ([most + 1, 0] if most else [fault_judge.moved(base, after, key) + 1,
                                                    fault_judge.moved(base, after, key) - 1]):
                others = fault_judge.moved(
                    base, after, key) - deltas.get(part, 0)
                bent = {**after, part: 11 + off - others}
                counts = fault_judge.judge_counts(
                    table, name, {**base, part: 11}, bent)
                tally.expect(
                    f"{table.driver} {name}: {key} {off:+d} is wrong", counts.wrong, counts)
        if table.strays:
            counts = fault_judge.judge_counts(
                table, name, base, {**after, "drv.no_such_count": 1})
            tally.expect(
                f"{table.driver} {name}: a stray counter is wrong", counts.wrong, counts)


def test_tables(tally):
    """Every case of a driver has a row; the one that has none is said to have none."""
    lists = [(W5500, net_faults.CASES), (T1S, net_faults.T1S_CASES), (CH390, net_faults.CH390_CASES),
             (RADIO, net_faults.RADIO_CASES), (LINUX, net_faults.STACK_CASES)]
    without = [(table.driver, case[0]) for table,
               cases in lists for case in cases if case[0] not in table.exact]
    tally.expect("the cases without a row", without == [
                 ("radio", "stage_overflow")], without)
    for table, cases in lists:
        names = {case[0] for case in cases} | (
            {"tx_drop", "rx_drop"} if table is LINUX else set())
        tally.expect(f"{table.driver}: no row without a case", set(
            table.exact) <= names, set(table.exact) - names)
    for exported, want in [({"drv.tx_credit_stalls"}, RADIO), ({"drv.tx_stalls"}, T1S),
                           ({"drv.rx_pointer_resets"}, CH390), ({
                               "drv.frames_read"}, LINUX),
                           ({"drv.forced_flushes"}, W5500)]:
        with mock.patch.object(net_faults, "metrics", lambda _host, names=exported: dict.fromkeys(names, 0)):
            _cases, table, _which = net_faults.select_cases("192.0.2.7")
        tally.expect(f"{want.driver} is told by its counters",
                     table is want, table.driver)
    # A chip reset drops what was staged: a case that has one has the other.
    for table, _cases in lists:
        drops = {case for case, counters in table.also.items()
                 if "drv.stage_lost" in counters}
        tally.expect(f"{table.driver}: resets and what they drop",
                     table.resets == drops, (table.resets, drops))


def run_one(table, name, moves, cases, **device):
    """One case of the suite against a made-up device: (ok, detail, the --deltas records, the stream)."""
    arm, counter, settle = next(case[1:] for case in cases if case[0] == name)
    made = Device(Clock(), table, moves, **device)
    with made_up(made) as streams:
        ok, detail = net_faults.RUNNERS.get(name, net_faults.run_case)(
            "192.0.2.7", name, arm, counter, settle, table)
        records = list(net_faults.DELTAS)
    return ok, detail, records, streams


def test_cases(tally):
    stall = {"drv.cmd_q_stalls": 1, "drv.stage_lost": 6,
             "net.tcp_retransmit_timeouts": 2}
    expired = {"net.dhcp_leases_acquired": 1, "net.tcp_address_lost": 1}
    # What a renewal at T1 moves, and the radio's question for the lease it holds: the address stays.
    asked = {"net.dhcp_leases_acquired": 1}

    def case(what, want, said, name="cmd_q_stall", moves=None, table=W5500, cases=net_faults.CASES, **device):
        ok, detail, records, streams = run_one(
            table, name, stall if moves is None else moves, cases, **device)
        tally.expect(what, ok is want and said in detail, (ok, detail))
        tally.expect(f"{what}: the stream is closed", all(
            stream.sock is None for stream in streams))
        return records

    records = case("a recovery that is right", True, "whole")
    tally.expect("--deltas has the row to paste",
                 [record["row"] for record in records]
                 == ['"cmd_q_stall": {"drv.cmd_q_stalls": 1},  # w5500; beside it drv.stage_lost +6'], records)
    case("a slow recovery that is right", True, "whole", outage=30.0)
    case("a counter table that ended early", True, "whole", cuts=1)
    case("no recovery", False, "did NOT recover", outage=400.0)
    case("a fault that never reached the code", False,
         "did not move", moves={"drv.cmd_q_stalls": 0})
    case("one fault counted twice", False,
         "drv.cmd_q_stalls +2 (want +1)", moves={"drv.cmd_q_stalls": 2})
    case("a counter of something else", False, "unexpected drv.spi_wedges +1",
         moves={**stall, "drv.spi_wedges": 1})
    case("a fault that fired less than armed", False, "fired 11 times, armed for 15", name="rx_drop",
         moves={"net.tcp_retransmit_timeouts": 1}, fires=11)
    case("a fault whose count is not told", False,
         "fired None times", fires="(gone)")
    case("the device restarted", None,
         "skipped: the device restarted", restarts=True)
    case("no such counter", None, "not exported by this firmware",
         moves={}, lacks=("drv.cmd_q_stalls",))
    case("a build without fault injection", None,
         "without Traits::FaultInjection", refuses="fault: not compiled in")
    case("a device that refuses", False,
         "refused to arm", refuses="unknown fault")

    for damage in (flip, lose, double, swap):
        case(f"the stream: {damage.__name__}", False,
             "the checked stream is wrong from byte", damage=damage)
    case("the stream: bytes behind the last one", False,
         "the checked stream is wrong from byte", damage=surplus)
    case("the stream: right bytes nobody sent", False,
         "the checked stream is wrong from byte", goes_on=True)
    case("the stream: the device hangs up", False,
         "ended (end of stream)", ends=True)
    case("the stream: the connection ended", False,
         "though the device kept its address", resets=True)
    case("the stream: the connection ended with the address", True, "gave its address up", name="dhcp_expire",
         moves=expired, resets=True)
    case("the stream: the connection ended with the link after a chip reset", True, "gave its address up",
         moves={**stall, **asked}, resets=True)
    case("the stream: the connection ended, the lease only renewed", False, "though the device kept its address",
         name="tx_drop", moves={"drv.injected_drops": 15, **asked}, resets=True)
    case("the stream: the connection ended in the radio's restart, the lease asked for again", False,
         "though the device kept its address", name="send_ok_lost", table=RADIO, cases=net_faults.RADIO_CASES,
         moves={"drv.tx_credit_stalls": 1, "drv.chip_restarts": 1, **asked}, resets=True)
    records = case("the stream: wrong bytes, then the device restarted", False, "is wrong from byte", damage=flip,
                   restarts=True)
    tally.expect("--deltas has no row of a device that restarted",
                 [record["row"] for record in records] == [None], records)
    case("the stream: wrong bytes in a connection that may end", False, "is wrong from byte", name="dhcp_expire",
         moves=expired, damage=flip)
    case("the stream: silent for ever", False,
         "did not come back within", stream_dead=True)
    case("the stream: the device never closes", False,
         "did not close the checked connection", closes=False)

    lost = {"drv.spi_wedges": 1, "drv.send_timeouts": 1}
    case("a lost SEND_OK beside another fault", False,
         "unexpected drv.send_timeouts +1", name="spi_wedge", moves=lost)
    records = case("a case with no exact count", True, "whole", name="rx_drop",
                   moves={"net.tcp_retransmit_timeouts": 3})
    tally.expect("--deltas makes none of it exact",
                 [record["row"] for record in records] == ['"rx_drop": {},  # w5500'], records)

    refused = {"net.packet_pool_exhausted": 5, "net.tcp_segments_refused": 5}
    case("the CH390's five refused packets", True, "whole",
         name="pool_exhaust", table=CH390, moves=refused)
    case("... the fifth refused to the receive path, which counts nothing", True, "whole", name="pool_exhaust",
         table=CH390, moves={"net.packet_pool_exhausted": 4, "net.tcp_segments_refused": 4})
    case("... more than were armed", False, "net.packet_pool_exhausted +6 (want +1..+5)", name="pool_exhaust",
         table=CH390, moves={**refused, "net.packet_pool_exhausted": 6})
    case("counters of work done", True, "whole", table=T1S, cases=net_faults.T1S_CASES,
         moves={**stall, "drv.chunks": 5000, "drv.exchanges": 600, "drv.credit_polls": 40})

    # A count nobody has recorded: a skip with the line to paste, and never a pass; what is known to be wrong stays so.
    unknown = W5500._replace(
        exact={**W5500.exact, "cmd_q_stall": {"drv.cmd_q_stalls": fault_judge.NOT_RECORDED}})
    case("a count not recorded", None,
         'to paste: "cmd_q_stall": {"drv.cmd_q_stalls": 1},', table=unknown)
    case("a count not recorded, says so", None,
         "not recorded yet: drv.cmd_q_stalls +1", table=unknown)
    case("a count not recorded, the stream wrong", False,
         "is wrong from byte", table=unknown, damage=flip)
    rowless = W5500._replace(exact={})
    case("no row at all", None,
         "not recorded yet: no row for cmd_q_stall", table=rowless)


def test_pauses(tally):
    """What the board counts between two cases is a record of its own, a case that was skipped or not."""
    made = Device(Clock(), W5500, {"drv.cmd_q_stalls": 1, "drv.stage_lost": 6})
    cases = {name: rest for name, *rest in net_faults.CASES}
    with made_up(made):
        for name in ("cmd_q_stall", "rx_drop"):
            made.refuses = "fault: not compiled in" if name == "rx_drop" else None
            net_faults.run_case("192.0.2.7", name, *cases[name], W5500)
            made.clock.turns.clear()
            made.counters["drv.rx_stalls"] = made.counters.get(
                "drv.rx_stalls", 0) + 2
            made.clock.sleep(net_faults.PAUSE_SECONDS)
        net_faults.case_begins("reboot-under-load", "192.0.2.7")
        records = [(record["case"], *map(record["delta"].get, ("drv.cmd_q_stalls", "drv.rx_stalls")),
                    record["seconds"] >= net_faults.PAUSE_SECONDS) for record in net_faults.DELTAS]
    tally.expect("a recovery that goes on behind its case is counted, and the case itself not twice", records == [
        ("cmd_q_stall", 1, None, False), ("behind cmd_q_stall", None, 2, True), ("behind rx_drop", None, 2, True)],
        records)
    name, * \
        rest = next(
            case for case in net_faults.RADIO_CASES if case[0] == "broadcast_restart")
    with made_up(Device(Clock(), RADIO, {"drv.tx_credit_stalls": 1, "drv.chip_restarts": 1}, broadcast_after=5.5)):
        net_faults.LAST_READING = "rx_drop", {net_faults.LIVENESS: 1}, 0.0
        net_faults.run_broadcast_restart("192.0.2.7", name, *rest, RADIO)
        records = [record["case"] for record in net_faults.DELTAS]
    tally.expect("... also in front of the radio's broadcast case",
                 records == ["behind rx_drop", name], records)

    # The whole suite: every case has its pause behind it, whatever became of the case.
    ran, waited = [], []
    outcomes = {"a": lambda *_: (True, ""), "b": lambda *_: (None,
                                                             "skipped"), "c": lambda *_: (False, "")}
    with contextlib.ExitStack() as stack:
        captured = stack.enter_context(mock.patch.object(
            net_faults, "device_log")).Capture.return_value
        captured.__enter__.return_value.silent_for.return_value = 0.0
        stack.enter_context(mock.patch.multiple(
            net_faults, RUNNERS={
                case: lambda *_, case=case: ran.append(case) or outcomes[case]() for case in outcomes},
            select_cases=lambda _host: (
                [(case, "", "", 0.0) for case in outcomes], W5500, "made up"),
            echo_ok=lambda _host: True, wait_until_serving=lambda *_: 0.0, log=lambda _line: None,
            time=types.SimpleNamespace(sleep=lambda seconds: waited.append((ran[-1], seconds)))))
        stack.enter_context(mock.patch.object(
            sys, "argv", ["net_faults.py", "192.0.2.7", "--skip-reboot"]))
        status = net_faults.main()
    tally.expect("a pause behind every case", (status, waited) == (
        1, [(case, net_faults.PAUSE_SECONDS) for case in outcomes]), (status, waited))


def test_address_holders(tally):
    """What can still be in TIME-WAIT on the board when `dhcp_expire` takes its address, counted from the suite's own
    calls: fault_excuses.py says it in a number."""
    made = Device(Clock(), W5500, {"net.dhcp_leases_acquired": 1})
    sessions, asked = [], made.admin

    def admin(host, command, **rest):
        sessions.append((made.clock.now, command))
        return asked(host, command, **rest)

    made.admin = admin
    with made_up(made):
        for name, *case in net_faults.STACK_CASES:
            net_faults.run_case("192.0.2.7", name, *case, W5500)
            made.clock.turns.clear()
            made.clock.sleep(net_faults.PAUSE_SECONDS)
    taken = next(when for when, command in sessions if command ==
                 "fault dhcp_expire 1")
    lingering = [command for when,
                 command in sessions if taken - 10.0 <= when <= taken]
    tally.expect("the sessions a lost address can find in TIME-WAIT, and the case's stream and traffic",
                 len(lingering) + 2 == fault_excuses.HOLD_THE_ADDRESS, lingering)


def test_reboot(tally):
    """The reboot under load: a transfer that was cut, by a board that restarted, or it is no pass."""
    def reboot(listens=True, restarts=True, closes=True, before=1):
        gone, taken, clock = threading.Event(), [], Clock()
        frames = iter((9000, 40) if restarts else (9000, 9100))

        def admin(_host, command):
            if command == "reboot":
                gone.set()
                return "rebooting"
            return f"{net_faults.LIVENESS} {next(frames)}\nend\n"

        def connect(*_):
            if not listens:
                raise ConnectionRefusedError(111, "Connection refused")
            return types.SimpleNamespace(settimeout=lambda _seconds: None, sendall=send, close=lambda: None)

        def send(_data):
            taken.append(1)
            if not closes:
                clock.sleep(1.0)
            elif len(taken) > before and gone.wait(10):
                raise ConnectionResetError

        with mock.patch.multiple(net_faults, admin=admin, time=clock, wait_until_serving=lambda *_: 0.0), \
                mock.patch.object(socket, "create_connection", connect), \
                mock.patch.multiple(net_faults, DELTAS=[],
                                    LAST_READING=("dhcp_expire", {net_faults.LIVENESS: 8990}, 0.0)):
            return (*net_faults.run_reboot_under_load("192.0.2.7"), [record["case"] for record in net_faults.DELTAS])

    for what, want, said, board in (
            ("a transfer the reboot cut", True, "ConnectionResetError", {}),
            ("... on a link that took 53 MiB before it",
             True, "ConnectionResetError", {"before": 40000}),
            ("nobody listens on the sink port", False,
             "no transfer was under way", {"listens": False}),
            ("... and the board does not reboot", False,
             "did not restart", {"listens": False, "restarts": False}),
            ("a transfer the reboot did not cut", False,
             "no transfer was under way", {"closes": False}),
            ("a connection that was reset, not the board", False, "did not restart", {"restarts": False})):
        ok, detail, behind = reboot(**board)
        tally.expect(f"reboot under load: {what}", ok is want and said in detail and behind == ["behind dhcp_expire"],
                     (ok, detail, behind))


def test_broadcast(tally):
    restart = {"drv.tx_credit_stalls": 1,
               "drv.chip_restarts": 1, "drv.eventless_frames": 2}

    def case(what, want, said, moves=None, **device):
        ok, detail, records, _streams = run_one(RADIO, "broadcast_restart", moves or restart, net_faults.RADIO_CASES,
                                                outage=5.5, **device)
        tally.expect(f"broadcast: {what}",
                     ok is want and said in detail, (ok, detail))
        return records

    records = case("back with the association", True,
                   "broadcast back after 6.", broadcast_after=5.5)
    tally.expect("broadcast: the times are recorded",
                 records and records[0]["broadcast_back_s"] < 7 and records[0]["unicast_back_s"] < 7, records)
    case("back after the driver joined again", True,
         "broadcast back after 4", broadcast_after=44.0)
    case("after 102 s", False, "carries no broadcast", broadcast_after=102.0)
    case("never", False, "broadcast back never", broadcast_after=None)
    case("one in five", False, "next to no broadcast",
         broadcast_after=5.5, broadcast_share=0.2)
    case("a network that loses some of it", True, "of 10 heard (7 before)", broadcast_after=5.5, broadcast_share=0.7,
         broadcast_before=0.7)
    case("a network that carries none", None, "does not carry them", broadcast_after=5.5,
         broadcast_before=0.0)
    case("no restart", False, "did not move", moves={
         "drv.tx_credit_stalls": 1}, broadcast_after=0.0)
    case("two restarts", False, "drv.chip_restarts +2 (want +1)", moves={**restart, "drv.chip_restarts": 2},
         broadcast_after=5.5)


def test_broadcast_address(tally):
    listing = ("7: tap0    inet 192.0.2.1/25 brd 192.0.2.127 scope global tap0\\ valid_lft forever\n"
               "7: tap0    inet 192.0.2.129/26 scope global tap0\\ valid_lft forever\n")
    for host, want in [("192.0.2.7", "192.0.2.127"), ("192.0.2.150", "192.0.2.191"), ("198.51.100.3", None),
                       ("fe80::1%tap0", None), ("board.local", None)]:
        got = fault_judge.broadcast_address(
            host, device="tap0", addresses=listing)
        tally.expect(f"the broadcast address for {host}", got == want, got)
    for address in ("192.0.2.1 peer 192.0.2.7/32", "192.0.2.6/31"):
        got = fault_judge.broadcast_address(
            "192.0.2.7", device="tun0", addresses=f"9: tun0  inet {address}\n")
        tally.expect(
            f"no broadcast on a link with {address}", got is None, got)


def test_fired(tally):
    for reply, want in [("fault rx_drop remaining 0 fired 15", 15), ("fault none remaining 0 fired 0\nend", 0),
                        ("fault rx_drop remaining 0 fired", None), ("", None), (None, None)]:
        got = fault_judge.fired(reply)
        tally.expect(f"fired in {reply!r}", got == want, got)


def run():
    tally = Tally()
    for test in (test_recorded, test_tables, test_cases, test_pauses, test_address_holders, test_reboot, test_broadcast,
                 test_broadcast_address, test_fired):
        test(tally)
    print(
        f"net_faults self-test: {tally.count - tally.failed}/{tally.count} passed")
    return 1 if tally.failed else 0


if __name__ == "__main__":
    sys.exit(run())
