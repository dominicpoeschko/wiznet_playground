#!/usr/bin/env python3
"""What an injected fault must do to the device's counters and to a connection that lives through it.

net_faults.py breaks the device and asks it afterwards; this file says what the answer has to be:

- the TABLES, one a link driver: the counters each fault moves, by exactly how much, which others its recovery may
  move, and what the wire or the loop moves on its own. Every other `drv.` counter that moves fails the case;
- CheckedStream: a connection to the echo port that carries the checked stream (checked_stream.py) across the fault.
  A fault may delay it. A byte lost, changed, doubled or out of place, or a connection that ends though the device kept
  its address, fails the case: TCP hides from every other check what a driver lost or delivered twice;
- EchoProbe: numbered datagrams to the UDP echo port, by unicast and by broadcast, for "does broadcast reach this
  station again" after the radio's chip was restarted.

A count nobody has recorded on a board yet stands in the table as NOT_RECORDED. Its case is reported as "not recorded
yet" (a skip: never a pass), with the line to paste (net_faults.py --deltas prints one for every case).

All times are seconds of time.monotonic(). `net_faults.py --self-test` tests this file.
"""
import ipaddress
import itertools
import os
import socket
import subprocess
import threading
import time
from typing import NamedTuple

import checked_stream
import devlib

# ---- The counters --------------------------------------------------------------------------------------------------

NOT_RECORDED = None


class AtMost(NamedTuple):
    """A count that is at least 1 and at most this: part of what the fault refused is counted nowhere."""
    most: int

    def __repr__(self):
        return f"AtMost({self.most})"


class Table(NamedTuple):
    """What the faults do on one link driver.

    exact: case -> {counter: count}. A key "a + b" is the sum of the two; a count is a number, AtMost or NOT_RECORDED.
    also: case -> counters its recovery moves by a number that depends on the traffic (shown, not judged).
    weather: counters that move without a fault -> at most by how much in one case, None for no bound (shown; a stray
    past its bound).
    resets: the cases whose recovery resets the chip and its PHY: the link may flap after it, and a link that went down
    takes the device's address and its connections with it (gave_up_address).
    accounting: counters of work done, no malfunction (neither shown nor judged).
    strays: whether any other `drv.` counter that moves fails the case.
    """
    driver: str
    exact: dict
    also: dict
    weather: dict
    resets: frozenset = frozenset()
    accounting: frozenset = frozenset()
    strays: bool = True


# How the rows were made: from the drivers (kvasir_devices src/kvasir/Net/drivers: where each FaultKind is asked, which
# bound answers it, what that bound counts), then held against the boards' own records - the `driver health` and `net:`
# lines the firmware logs while the suite runs; some of those runs are the self-test's RECORDED.
#
# pool_exhaust, everywhere: the pool refuses five packets. The stack counts a refusal of its own
# (net.packet_pool_exhausted; the out-of-order store's is tcp_out_of_order_dropped, and nothing arrives out of order
# here); one a driver meets on its receive path makes it take its scratch buffer, and only Tc6Raw
# counts that (drv.pool_exhausted). There the sum is five. The others count nothing (Cyw43Raw and FdLink ask for the
# packet before they know that a frame waits), so there the count is five less what the receive path was refused -
# hence AtMost; that all five were used is the device's own `fired`, judged in every case. On the CH390 the stack's own
# sends nearly always meet all five; when a frame arrives between them it is four, and one segment more was copied out
# of the scratch buffer (net.tcp_rx_segments_copied).
#
# drv.stage_lost: the frames staged when a chip is reset. As many as the traffic had there.

W5500 = Table(
    "w5500",
    exact={
        "spi_wedge": {"drv.spi_wedges": 1},
        # One lost SEND_OK. The frame written behind that SEND goes with it: two frames, one timeout.
        "send_ok_lost": {"drv.send_timeouts": 1},
        "rx_corrupt_len": {"drv.forced_flushes": 1},
        "rx_stall": {"drv.rx_stalls": 1},
        "cmd_q_stall": {"drv.cmd_q_stalls": 1},
        "tx_drop": {"drv.injected_drops": 15},
        # Counted by no driver counter: `fired` says 15, tcp_retransmit_timeouts that TCP repaired it.
        "rx_drop": {},
        "pool_exhaust": {"net.packet_pool_exhausted": AtMost(5)},
        "stage_overflow": {"drv.stage_drops": 40},
        "dhcp_expire": {"net.dhcp_leases_acquired": 1},
    },
    # Both end in the reset pulse (hwResetPulse), which drops the staging ring and the frame written unsent.
    # flushed_octets: what stood in the receive ring at the flush.
    also={"rx_stall": {"drv.stage_lost"}, "cmd_q_stall": {"drv.stage_lost"},
          "rx_corrupt_len": {"drv.flushed_octets"}},
    # chain_cuts: a chain cut at the queue's 1 ms, every burst has some. ring_full_seen: a full receive window.
    weather=dict.fromkeys(("drv.chain_cuts", "drv.ring_full_seen")),
    resets=frozenset({"rx_stall", "cmd_q_stall"}))

T1S = Table(
    "t1s",
    exact={
        "cmd_q_stall": {"drv.cmd_q_stalls": 1},
        "spi_wedge": {"drv.txn_stalls": 1},
        "send_ok_lost": {"drv.tx_stalls": 1},
        "tx_drop": {"drv.injected_drops": 15},
        "rx_drop": {},
        "pool_exhaust": {"net.packet_pool_exhausted + drv.pool_exhausted": 5},
        "stage_overflow": {"drv.stage_drops": 40},
        "dhcp_expire": {"net.dhcp_leases_acquired": 1},
    },
    # All three hold transmit (250 ms, 250 ms, 5 s) and then re-initialise the chip (restart(), beginReset() drops the
    # ring): what the stack sends meanwhile can fill the ring, and a full ring refuses.
    also={case: {"drv.stage_lost", "drv.stage_drops"}
          for case in ("cmd_q_stall", "spi_wedge", "send_ok_lost")},
    # data_path: the chip's receive buffer overflowed (RXBOE), what a receiver at its ceiling looks like.
    weather=dict.fromkeys(("drv.data_path",)),
    resets=frozenset({"cmd_q_stall", "spi_wedge", "send_ok_lost"}),
    accounting=frozenset({"drv.chunks", "drv.chunks_tx", "drv.chunks_rx", "drv.exchanges", "drv.credit_polls"}))

CH390 = Table(
    "ch390",
    exact={
        "spi_wedge": {"drv.spi_wedges": 1},
        "send_ok_lost": {"drv.tx_timeouts": 1},
        "rx_corrupt_len": {"drv.rx_pointer_resets": 1},
        "rx_stall": {"drv.chain_stalls": 1},
        "cmd_q_stall": {"drv.cmd_q_stalls": 1},
        "tx_drop": {"drv.injected_drops": 15},
        "rx_drop": {},
        "pool_exhaust": {"net.packet_pool_exhausted": AtMost(5)},
        "stage_overflow": {"drv.stage_drops": 40},
        "dhcp_expire": {"net.dhcp_leases_acquired": 1},
    },
    # The resync writes the read address again, and the chip's status bit may promise a record over the empty ring
    # behind it until the driver resets the addresses (5 of 7 on one board, 0 in 12 000 frames without a fault).
    also={"send_ok_lost": {"drv.stage_lost"}, "rx_stall": {"drv.stage_lost"}, "cmd_q_stall": {"drv.stage_lost"},
          "spi_wedge": {"drv.rx_ready_stale"}},
    # What a wire under load moves on its own (overflow records and their error records under a flood), and the chains
    # the command queue's 1 ms cut.
    weather=dict.fromkeys(("drv.rx_overflows", "drv.rx_overflow_frames", "drv.rx_errors", "drv.rx_reset_repeats",
                           "drv.chain_cuts")),
    resets=frozenset({"send_ok_lost", "rx_stall", "cmd_q_stall"}))

# The radio's strays are shown, not judged: its network moves them (a roam, a retried join), and no run has recorded
# which of them a quiet network leaves at rest. No `resets`: a restart of this chip keeps the addresses and the
# connections (Cyw43Raw joins again and tells the DHCP client, attachedAgain()).
RADIO = Table(
    "radio",
    exact={
        "send_ok_lost": {"drv.tx_credit_stalls": 1, "drv.chip_restarts": 1},
        "broadcast_restart": {"drv.tx_credit_stalls": 1, "drv.chip_restarts": 1},
        "tx_drop": {"drv.injected_drops": 15},
        # This driver counts the frames it drops on the way in, too.
        "rx_drop": {"drv.injected_drops": 60},
        "pool_exhaust": {"net.packet_pool_exhausted": AtMost(5)},
        # stage_overflow: no row. This driver exports no count of what its ring refused, so the case is skipped.
        # A roam or a rejoin asks for the lease again, which counts one more: run_case's "it moved" is all there is.
        "dhcp_expire": {},
    },
    also={},
    weather={},
    accounting=frozenset({"drv.roams", "drv.eventless_frames"}),
    strays=False)

# The application as a Linux process (host/, FdLink): the stack's faults, and the two a link without a chip has.
LINUX = Table(
    "linux",
    exact={
        "tx_drop": {"drv.injected_drops": 15},
        "rx_drop": {"drv.rx_injected_drops": 15},
        "pool_exhaust": {"net.packet_pool_exhausted": AtMost(5)},
        "stage_overflow": {"drv.stage_drops": 40},
        "dhcp_expire": {"net.dhcp_leases_acquired": 1},
    },
    also={},
    weather={},
    accounting=frozenset({"drv.frames_read", "drv.frames_written", "drv.rx_copied", "drv.tx_refused"}))


def moved(before, after, key):
    """By how much a counter moved; "a + b" is the sum of the two."""
    return sum(after.get(name, 0) - before.get(name, 0) for name in key.split(" + "))


def moved_beside(table, name, before, after):
    """The `drv.` counters that moved and are none of the case's own: {counter: delta}, the accounting left out."""
    own = {part for key in table.exact.get(
        name, {}) for part in key.split(" + ")}
    return {key: after[key] - before.get(key, 0) for key in sorted(after)
            if key.startswith("drv.") and key not in own and key not in table.accounting
            and after[key] != before.get(key, 0)}


class Counts(NamedTuple):
    """The judgement of a case's counters: what is wrong, what nobody has recorded yet, and the line for a reader."""
    wrong: list
    not_recorded: list
    detail: str


def is_weather(table, key, delta):
    """Whether the link or the loop moves this counter by this much without a fault."""
    return key in table.weather and (table.weather[key] is None or 0 < delta <= table.weather[key])


def _listed(deltas):
    return ", ".join(f"{key} {delta:+d}" for key, delta in deltas.items())


def judge_counts(table, name, before, after):
    """The counters of one case against its row."""
    row = table.exact.get(name, NOT_RECORDED)
    beside = moved_beside(table, name, before, after)
    if row is NOT_RECORDED:
        return Counts([], [f"no row for {name}"], _listed(beside))
    wrong, not_recorded, right = [], [], []
    for key, want in row.items():
        got = moved(before, after, key)
        if want is NOT_RECORDED:
            not_recorded.append(f"{key} {got:+d} in this run")
        elif isinstance(want, AtMost):
            if 1 <= got <= want.most:
                right.append(f"{key} {got:+d}")
            else:
                wrong.append(f"{key} {got:+d} (want +1..+{want.most})")
        elif got != want:
            wrong.append(f"{key} {got:+d} (want {want:+d})")
        else:
            right.append(f"{key} {got:+d}")
    excused = table.also.get(name, set())
    if table.strays:
        wrong += [f"unexpected {key} {delta:+d}" for key, delta in beside.items()
                  if key not in excused and not is_weather(table, key, delta)]
    detail = ", ".join(right) if right else "no counter of its own"
    if beside:
        detail += f" (beside it {_listed(beside)})"
    return Counts(wrong, not_recorded, detail)


def paste_line(table, name, counter, before, after):
    """The case's row as this run saw it, to paste into its table: its own counters, the rest as a comment."""
    row = table.exact.get(name, NOT_RECORDED)
    if row is NOT_RECORDED:   # {} is a row too: nothing of this case is exact
        row = {counter: NOT_RECORDED}
    own = ", ".join(f'"{key}": {want if isinstance(want, AtMost) else moved(before, after, key)}'
                    for key, want in row.items())
    bounded = _listed({key: moved(before, after, key)
                      for key, want in row.items() if isinstance(want, AtMost)})
    beside = _listed(moved_beside(table, name, before, after))
    return (f'"{name}": {{{own}}},  # {table.driver}' + (f"; {bounded} in this run" if bounded else "")
            + (f"; beside it {beside}" if beside else ""))


def fired(reply):
    """The number in the `fault` command's "fault <kind> remaining <r> fired <n>", or None."""
    words = (reply or "").split()
    if "fired" in words[:-1]:
        number = words[words.index("fired") + 1]
        return int(number) if number.isdigit() else None
    return None


def gave_up_address(table, name, before, after):
    """Whether the device's address went and came back in between: the stack ends its connections then, by design.

    A lease that ran out ends them one by one and counts each (tcp_address_lost). A link that went down (the PHY's
    first negotiation after a chip reset can flap) ends all of them uncounted, and what shows is the lease asked for
    anew. That count alone says nothing: a renewal moves it, and so does the radio's question for the lease it holds
    after every restart of its chip, with the address kept. So it counts only where the recovery resets the PHY."""
    return (moved(before, after, "net.tcp_address_lost") > 0
            or name in table.resets and moved(before, after, "net.dhcp_leases_acquired") > 0)


# ---- The connection that lives through it ---------------------------------------------------------------------------


class CheckedStream:
    """The checked stream through the device's echo port, sent and checked in a thread of its own.

    A block every PACE while less than WINDOW is under way: enough that every fault meets it, too little to be load.
    `step` is one turn without waiting; the thread repeats it, the self-test calls it on its own clock.
    """

    BLOCK = 1024
    WINDOW = 4096
    PACE = 0.02

    def __init__(self, host, port, connect=socket.create_connection, threaded=True):
        self.address = (host, port)
        self.connect = connect
        self.threaded = threaded
        self.sock = None
        self.thread = None
        self.stopping = threading.Event()
        self.finishing = False
        self.shut = False
        self.sent = 0
        self.received = 0
        self.sent_before_fault = 0
        self.wrong_at = None      # the stream offset of the first byte that is not the stream's
        self.ended = None         # how the connection ended before it was finished
        # everything back, and the device closed its side with nothing behind it
        self.complete = False
        self.next_send = 0.0
        self.waiting_since = 0.0  # when the oldest unanswered wait for the echo began
        self.longest_wait = 0.0
        self.slab = checked_stream.slab(self.BLOCK)

    def open(self, timeout=8.0):
        """Connect and see the stream come back once. Raises OSError when it does not."""
        self.sock = self.connect(self.address, timeout)
        self.sock.setblocking(False)
        if self.threaded:
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()
        if not self._wait(lambda: self.received > 0 or self.over(), timeout) or self.over():
            raise OSError(
                f"the checked stream did not come back before the fault ({self.ended or 'silence'})")

    def over(self):
        return self.complete or self.wrong_at is not None or self.ended is not None

    def mark(self):
        """The fault is about to be armed: bytes have to leave after this."""
        self.sent_before_fault = self.sent

    def finish(self, bound):
        """Send no more, wait at most `bound` for what is under way, then for the device's end of the connection."""
        self.finishing = True
        self._wait(self.over, bound)
        self.close()

    def close(self):
        self.stopping.set()
        if self.thread is not None:
            self.thread.join()
            self.thread = None
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def _wait(self, condition, bound):
        give_up = time.monotonic() + bound
        while not condition():
            if time.monotonic() >= give_up:
                return False
            time.sleep(0.02)
        return True

    def _run(self):
        while not self.stopping.is_set() and not self.over():
            if not self.step():
                self.stopping.wait(0.002)

    def step(self):
        """One turn: take what has come, send what is due. Returns whether anything moved."""
        if self.over():
            return False
        now = time.monotonic()
        try:
            took = self._take(now)
            gave = self._give(now)
        except OSError as error:
            self.ended = type(error).__name__
            return False
        return took or gave

    def _take(self, now):
        try:
            data = self.sock.recv(65536)
        except (BlockingIOError, InterruptedError):
            return False
        if not data:
            if self.shut and self.received == self.sent:
                self.complete = True
            else:
                self.ended = "end of stream"
            return True
        wrong = checked_stream.first_wrong(data, self.received)
        # Bytes behind the last one sent are wrong however well they continue the stream.
        surplus = self.sent - self.received
        if wrong < 0 and len(data) > surplus:
            wrong = surplus
        if wrong >= 0:
            self.wrong_at = self.received + wrong
        self.received += len(data)
        self.longest_wait = max(self.longest_wait, now - self.waiting_since)
        self.waiting_since = now
        return True

    def _give(self, now):
        if self.finishing:
            if self.received == self.sent and not self.shut:
                self.sock.shutdown(socket.SHUT_WR)
                self.shut = True
                return True
            return False
        if now < self.next_send or self.sent - self.received > self.WINDOW - self.BLOCK:
            return False
        try:
            count = self.sock.send(checked_stream.cut(
                self.slab, self.sent, self.BLOCK))
        except (BlockingIOError, InterruptedError):
            return False
        if self.sent == self.received:
            self.waiting_since = now
        self.sent += count
        self.next_send = now + self.PACE
        return True

    def verdict(self, address_went, bound):
        """(ok, line). `address_went`: the device gave its address up, so its connections with it."""
        if self.wrong_at is not None:
            return False, f"the checked stream is wrong from byte {self.wrong_at} on"
        if self.ended is not None:
            line = f"the checked connection ended ({self.ended}) with {self.received} of {self.sent} B back"
            if address_went:
                return True, line + ", all of them right: the device gave its address up"
            return False, line + ", though the device kept its address"
        if not self.complete:
            missing = self.sent - self.received
            return False, (f"{missing} B of the checked stream did not come back within {bound:.0f}s of the recovery"
                           if missing else f"the device did not close the checked connection within {bound:.0f}s")
        if self.sent <= self.sent_before_fault:
            return False, "the checked stream sent nothing across the fault"
        return True, f"stream {self.received} B whole, longest wait {self.longest_wait:.1f}s"


# ---- Broadcast ------------------------------------------------------------------------------------------------------


def broadcast_address(host, device=None, addresses=None):
    """The broadcast address of the network this host shares with `host`, or None (routed, IPv6, no such interface).

    `device` and `addresses` (what `ip -o -4 addr show dev <device>` prints) are looked up when not given."""
    try:
        wanted = ipaddress.IPv4Address(host)
    except ValueError:
        return None
    device = device or devlib.route_device(host)
    if device is None:
        return None
    if addresses is None:
        try:
            addresses = subprocess.run(["ip", "-o", "-4", "addr", "show", "dev", device], capture_output=True,
                                       text=True, timeout=5.0, check=False).stdout
        except (OSError, subprocess.SubprocessError):
            return None
    for line in addresses.splitlines():
        words = line.split()
        if "inet" in words[:-1]:
            # The prefix's own: `ip addr add` names one (brd) only when asked, and it is the same address.
            network = ipaddress.ip_interface(
                words[words.index("inet") + 1]).network
            if wanted in network and network.prefixlen <= 30:
                return str(network.broadcast_address)
    return None


class EchoProbe:
    """Numbered datagrams to the device's UDP echo port and when each came back.

    `ask` sends one to the device's address, `call` one to the broadcast address; the device answers both from its own
    address (Udp.hpp: a request sent to a group or to the broadcast address), so the answer's way back is the same and
    only the way there differs."""

    def __init__(self, host, broadcast, port, sock=None):
        self.port = port
        self.host = host
        self.broadcast = broadcast
        self.sock = sock or socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.sock.setblocking(False)
        self.tag = os.urandom(8)
        self.numbers = itertools.count()
        self.answered = {}   # number -> when

    def _send(self, to):
        number = next(self.numbers)
        try:
            self.sock.sendto(
                self.tag + number.to_bytes(4, "big"), (to, self.port))
        except OSError:
            pass   # the host's own network is in the way: unanswered, like any other
        return number

    def ask(self):
        return self._send(self.host)

    def call(self):
        return self._send(self.broadcast)

    def collect(self):
        while True:
            try:
                data, source = self.sock.recvfrom(2048)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                continue   # an ICMP error for an earlier datagram
            if source[0] == self.host and len(data) == len(self.tag) + 4 and data.startswith(self.tag):
                self.answered.setdefault(int.from_bytes(
                    data[-4:], "big"), time.monotonic())

    def share(self, count=10, spacing=0.2, wait=1.0):
        """How many of `count` broadcasts come back."""
        numbers = []
        for _ in range(count):
            numbers.append(self.call())
            time.sleep(spacing)
        time.sleep(wait)
        self.collect()
        return sum(1 for number in numbers if number in self.answered)

    def first(self, numbers):
        """When the first of these was answered, or None."""
        return min((self.answered[number] for number in numbers if number in self.answered), default=None)

    def close(self):
        self.sock.close()
