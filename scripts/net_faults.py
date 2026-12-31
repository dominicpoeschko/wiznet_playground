#!/usr/bin/env python3
"""Fault-injection tests: prove the recovery code actually recovers.

The device carries a lot of recovery machinery - a 5 ms SPI soft recovery, a
250 ms command-queue watchdog, a SEND_OK timeout, an RX batch stall detector,
a bad-length ring flush. Every one of them was written because a real failure
happened once, and none of them runs during an ordinary test pass. That is the
worst combination there is: the code most likely to be wrong is the code least
likely to be executed before it matters.

So this suite breaks the device on purpose, from the admin port, and asserts
BOTH halves of a recovery:

  1. the device still works afterwards (echo round trip, byte-verified), and
  2. the specific recovery path RAN - its counter moved.

Half two is the point. A fault that never reached the code under test, or that
some unrelated bound swallowed first, leaves the device healthy and would look
like a pass. Requiring the counter to move is what makes this a test of the
recovery path rather than a test of the device's general robustness.

Two more, since a recovery can run and still be wrong (fault_judge.py has the
tables and the reasons):

  3. the counters moved by EXACTLY what one fault does, and no other driver
     counter moved, and
  4. a connection carrying the checked stream across the fault got every byte
     back, in order, once.

Needs a firmware built with `Traits::FaultInjection = true` (the wired traits
in ApplicationConfig.hpp). Against a build without it the device says so and
this suite reports SKIP, not PASS.

    ./scripts/net_faults.py 192.168.1.237
    ./scripts/net_faults.py 192.168.1.237 -t spi_wedge
    ./scripts/net_faults.py 192.168.1.237 --deltas run.jsonl   # every counter each case moved, one JSON line a case
                                                               # and one for the seconds behind it

`--deltas` also prints each case's row as this run saw it, to paste into fault_judge.py's tables. A count that stands
there as NOT_RECORDED makes its case a skip ("not recorded yet"), never a pass.

    ./scripts/net_faults.py --self-test      # net_faults_self_test.py: made-up devices and the boards' recorded counts
"""

from devlib import admin_strict as _admin
import fault_judge
import functools
import device_log
import net_metrics
import argparse
import json
import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# The admin port lives in devlib: this file used to carry its own copy of
# `admin()`, and the eight copies had drifted apart in ways that mattered.
# See devlib.py.


# This suite's own timeout, kept because it is not arbitrary - see devlib.
admin = functools.partial(_admin, timeout=15.0)
ECHO_PORT = 8080
UDP_ECHO_PORT = 9000

_COLOR = sys.stdout.isatty()


def _c(code, s):
    return f"\033[{code}m{s}\033[0m" if _COLOR else s


def green(s):
    return _c("32", s)


def red(s):
    return _c("31", s)


def yellow(s):
    return _c("33", s)


# Between two cases.
PAUSE_SECONDS = 5.0


def log(m):
    print(m, flush=True)


def metrics(host, retries=6):
    """Counter table as a dict. Retries, because some faults drop the very
    frames this fetch needs.

    tx_drop discards outbound frames indiscriminately - including the admin
    port's own reply - so a single-shot fetch timed out and the harness blamed
    the device for a failure it had itself injected. Retrying is the honest
    behaviour: the question is whether the device recovers, not whether every
    packet survived the fault we armed.
    """
    for tries_left in reversed(range(retries)):
        try:
            return net_metrics.table(admin(host, "metrics"))
        except OSError as error:
            if not tries_left:
                raise RuntimeError(
                    f"metrics unreachable after {retries} tries: {error}") from error
            time.sleep(2.0)


def echo_ok(host, payload=b"fault-probe-0123456789", timeout=8):
    """A byte-verified echo round trip. This is 'is the device working'."""
    try:
        with socket.create_connection((host, ECHO_PORT), timeout=timeout) as s:
            s.sendall(payload)
            got = b""
            while len(got) < len(payload):
                chunk = s.recv(4096)
                if not chunk:
                    return False
                got += chunk
            return got == payload
    except OSError:
        return False


def wait_until_serving(host, deadline_s=30.0):
    """Poll until the device echoes again. Returns how long it took, or None."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < deadline_s:
        if echo_ok(host):
            return time.monotonic() - t0
        time.sleep(0.25)
    return None


def traffic(host, seconds=1.5):
    """Keep the device busy so the armed fault has something to fire on."""
    end = time.monotonic() + seconds
    sent = 0
    try:
        with socket.create_connection((host, ECHO_PORT), timeout=5) as s:
            s.settimeout(1.0)
            block = bytes(1024)
            while time.monotonic() < end:
                try:
                    s.sendall(block)
                    sent += len(block)
                    s.recv(65536)
                except socket.timeout:
                    break
    except OSError:
        pass
    return sent


# ---------------------------------------------------------------------------
# One fault = one case. `counter` is the recovery counter that MUST move;
# `settle` is how long recovery may legitimately take.
# ---------------------------------------------------------------------------
# A count is EVENTS on every link driver (kvasir_devices docs/Net/FaultInjection.md,
# "What one count is"): `cmd_q_stall 1` is one stall held until the queue
# watchdog fires, `send_ok_lost 1` one completion withheld until the transmit
# deadline answers - the same on a slow loop and a fast one, in sanitize and
# release. They used to count looks (a poll pass, a status read) and had to
# span the deadline at the loop's speed; the notes below are why that broke.

# ---------------------------------------------------------------------------
# The three that live in the STACK rather than in a driver, so they are the
# same on every board and both lists carry them.
#
# All three were inert until 2026-08-20: declared in FaultKind, named in
# fault_names(), accepted by the admin port, reported as "armed" with a
# remaining count - and consumed by nothing at all, because the injector was a
# driver member and none of these three lives in a driver. `fault dhcp_expire 1`
# answered "fault armed" and sat at `fired 0` for ever. They are here so that
# cannot happen again quietly: each case FAILS if its counter does not move.
#
# dhcp_expire is the one worth having most. The lease-expiry path is the one
# the client got wrong twice - it kept the address, kept answering ARP for it
# and kept sourcing from it after the lease was gone - and reaching it honestly
# means waiting out a real lease, which is hours. Nothing in this repository
# waits hours, so before this it ran on hardware only by accident.
# Exit status for "nothing failed, but not everything could run here".
SKIPPED = 3

STACK_CASES = [
    ("pool_exhaust", "pool_exhaust 5", "net.packet_pool_exhausted", 30.0),
    # `drv.stage_drops`, not `drv.tx_drops`: the latter is not a counter this
    # firmware exports, so this case skipped on every run since it was written
    # and the staging-ring backpressure path was never actually asserted.
    # stage_packet() increments tx_stage_drops (exported as drv.stage_drops)
    # on exactly the push() the fault makes fail - verified on the board
    # 2026-08-21.
    ("stage_overflow", "stage_overflow 40", "drv.stage_drops", 30.0),
    ("dhcp_expire", "dhcp_expire 1", "net.dhcp_leases_acquired", 60.0),
]

CASES = [
    # (name, arm-argument, counter that proves recovery ran, settle seconds)
    # The wedge counter specifically, not the shared one it used to share with
    # inline FIFO overruns - which move on their own under load and would have
    # let this case pass without the wedge ever being recovered.
    ("spi_wedge", "spi_wedge 1", "drv.spi_wedges", 20.0),
    # One lost SEND_OK; the frame written behind the unconfirmed SEND goes with
    # it (two frames, one drv.send_timeouts). It waits for traffic to send.
    ("send_ok_lost", "send_ok_lost 1", "drv.send_timeouts", 30.0),
    ("rx_corrupt_len", "rx_corrupt_len 1", "drv.forced_flushes", 20.0),
    ("rx_stall", "rx_stall 1", "drv.rx_stalls", 40.0),
    # One stall, held until the 250 ms watchdog. When the count was poll passes
    # it was re-sized as the loop got cheaper (4000 lasted ~66 ms once a stalled
    # pass took ~16 us, TODO 000016; 40000 after that).
    ("cmd_q_stall", "cmd_q_stall 1", "drv.cmd_q_stalls", 40.0),
    ("tx_drop", "tx_drop 15", "drv.injected_drops", 45.0),
    ("rx_drop", "rx_drop 15", "net.tcp_retransmit_timeouts", 45.0),
] + STACK_CASES

# The radio's fault surface is its own: no SPI command queue, and - measured,
# not assumed - no way to stall RX from the driver either, because the
# low-level layer dispatches data frames during every other bus access (an
# rx_stall fault fired 20318 times on the bench while an echo completed
# mid-"stall"). What CAN be faulted is TX CREDIT: send_ok_lost makes drain_tx
# pretend the firmware granted none, one poll per count while frames are
# pending, and past TxStallTimeout (2 s of no progress) the driver answers
# with a full chip restart and rejoin - the recovery path that had never once
# run on hardware. The count is sized to SPAN that deadline at the ~6-8k
# polls/s the radio runs (16k crosses 2 s at the top rate) and to exhaust
# soon after, so the post-rejoin echo that proves recovery is not itself
# eaten by leftover count; the echo traffic below supplies the pending
# frames.
RADIO_CASES = [
    # 70000, not 20000, since 2026-11-04: the loop got cheaper (wiznet TODO
    # 000016) and the radio now polls ~25k/s (12630 loops/500ms idle), so
    # 20000 lasted ~0.8 s, the deadline was never reached, and this case
    # failed with "tx_credit_stalls did not move". 70000 spans 2 s at 25k/s
    # with ~40 % to spare and exhausts within seconds at the old rate.
    # 150000 since 2026-11-05: with the application's netMain in SRAM (TODO
    # 000018) the radio polls ~47k/s (23466 loops/500ms idle), 70000 lasted
    # ~1.5 s and the case failed the same way again. 150000 spans 3.2 s there.
    # Events since kvasir_devices counts them so: one count is one stall at the
    # 2 s bound, however fast the loop (the sizes above were all looks).
    ("send_ok_lost", "send_ok_lost 1", "drv.tx_credit_stalls", 60.0),
    ("tx_drop", "tx_drop 15", "drv.injected_drops", 45.0),
    # 60, not 15, on the radio only (2026-11-04): the count is FRAMES, and the
    # radio sits on a busy LAN whose broadcasts (~20-30 frames/s at the host)
    # use up part of it before the echo traffic arrives - and a lost host ACK
    # mid-stream is covered by the next cumulative one, so only a drop at a
    # pause draws the device's RTO. 15 failed "did not move" 2 of 5 on
    # wifi_sanitize; the wired and T1S lists sit on quiet isolated links.
    ("rx_drop", "rx_drop 60", "net.tcp_retransmit_timeouts", 45.0),
    # The restart of send_ok_lost once more, asked another question (run_broadcast_restart): does BROADCAST reach the
    # station on its new association? One came up that carried unicast and next to no broadcast, and with a lease held
    # nothing noticed for 102 s. The driver's own repair is the DHCP client's: 30 s of requests nobody answers
    # (NetTraits::dhcpSilence), then it joins again. So the bound is the stall (2 s), a join (3-4 s on the boards'
    # records), that window and another join, with room: 60 s.
    ("broadcast_restart", "send_ok_lost 1", "drv.chip_restarts", 60.0),
] + STACK_CASES


# The LAN8651's fault surface, added 2026-08-27 when the driver learned to
# consume more than tx_drop/rx_drop. Before that this board ran the WIRED list,
# so four cases skipped on counter names that do not exist here and
# `cmd_q_stall` FAILED with "fired 0" - the kind was armed, reported armed, and
# no driver code ever asked. A fault kind nothing consumes is worse than a
# missing one, because it reports success at being armed.
#
# Three kinds, three DIFFERENT watchdogs, which is the whole value: each is the
# only way its recovery path runs on hardware rather than in a comment.
#
#   cmd_q_stall   a request never completes -> 250 ms of it in flight, chip reset
#   spi_wedge     a chunk exchange is abandoned    -> 250 ms transaction watchdog
#   send_ok_lost  credit withheld from a staged frame -> 5 s transmit watchdog
#
# `send_ok_lost` is the interesting one: it reproduces the failure a board
# actually sat in for twenty-six minutes - bus fine, footers arriving, receive
# flowing, and a staged frame that never left while every counter read zero.
# The counts are sized to span each deadline and then exhaust, so the recovery
# the case is checking for is not itself eaten by leftover count.
T1S_CASES = [
    ("cmd_q_stall", "cmd_q_stall 1", "drv.cmd_q_stalls", 40.0),
    ("spi_wedge", "spi_wedge 1", "drv.txn_stalls", 40.0),
    # one stall at the 5 s deadline; drv.tx_stalls +1 (an episode counted 2 until
    # kvasir_devices fixed the double count)
    ("send_ok_lost", "send_ok_lost 1", "drv.tx_stalls", 60.0),
    # its own counter, as on the other drivers: stage_drops is the ring's backpressure alone
    ("tx_drop", "tx_drop 15", "drv.injected_drops", 45.0),
    ("rx_drop", "rx_drop 15", "net.tcp_retransmit_timeouts", 45.0),
] + STACK_CASES


# The CH390's fault surface (kvasir_devices/docs/Net/Ch390Raw.md, "What recovers what"). Every kind the driver consumes
# has its own bound and its own counter, and the driver is built so that the counter named here is the FIRST one the
# fault moves: a stalled queue is reported by the queue's watchdog (250 ms) before the chain it stalls is (300 ms), a
# transmit request that never clears by the transmit deadline (500 ms) and not as a stalled chain.
#
#   spi_wedge       a request's completion never comes  -> 5 ms soft resync, no chip reset
#   send_ok_lost    TCR.TXREQ reads as pending for ever -> 500 ms transmit deadline, chip re-initialised
#   rx_corrupt_len  a record length no frame can have   -> read-address reset, the ring is dropped
#   rx_stall        a receive turn is left open         -> 300 ms chain watchdog, chip re-initialised
#   cmd_q_stall     a request never completes           -> 250 ms of it in flight, chip re-initialised
#
# A re-initialisation here goes through the PHY's power-down and a fresh negotiation, so "the device is back" is
# seconds, not milliseconds - the settle times allow for it.
#
# EVERY COUNT HERE IS EVENTS, as on the other drivers now: Ch390Raw was first - it asks `armed()` while it waits
# and uses the count up where the deadline answers: `send_ok_lost 1` is one frame whose completion never shows,
# `cmd_q_stall 1` one stall held until the watchdog fires - the same in a sanitize image and a release one. The
# first board run still had them in passes (40000 each): send_ok_lost moved drv.tx_timeouts by 8, eight
# re-initialisations for one case.
CH390_CASES = [
    ("spi_wedge", "spi_wedge 1", "drv.spi_wedges", 20.0),
    ("send_ok_lost", "send_ok_lost 1", "drv.tx_timeouts", 60.0),
    ("rx_corrupt_len", "rx_corrupt_len 1", "drv.rx_pointer_resets", 20.0),
    ("rx_stall", "rx_stall 1", "drv.chain_stalls", 40.0),
    ("cmd_q_stall", "cmd_q_stall 1", "drv.cmd_q_stalls", 40.0),
    ("tx_drop", "tx_drop 15", "drv.injected_drops", 45.0),
    ("rx_drop", "rx_drop 15", "net.tcp_retransmit_timeouts", 45.0),
] + STACK_CASES


def select_cases(host):
    """The device's exported counters say which driver is on the other end: (cases, table, what was seen)."""
    try:
        exported = metrics(host)
    except Exception:  # noqa: BLE001 - selection falls back to the wired list
        return CASES, fault_judge.W5500, "wired (metrics unreadable - assuming the default)"
    if "drv.tx_credit_stalls" in exported:
        return RADIO_CASES, fault_judge.RADIO, "radio (drv.tx_credit_stalls exported)"
    if "drv.tx_stalls" in exported:
        return T1S_CASES, fault_judge.T1S, "t1s (drv.tx_stalls exported)"
    if "drv.rx_pointer_resets" in exported:
        return CH390_CASES, fault_judge.CH390, "ch390 (drv.rx_pointer_resets exported)"
    if "drv.frames_read" in exported:
        return CASES, fault_judge.LINUX, "none, the Linux process (drv.frames_read exported)"
    return CASES, fault_judge.W5500, "wired"


def arm_fault(host, arm, timeout=15.0):
    """Arm a fault: None when it is (or may be) armed, else run_case's result for a device that refused.

    Arming a fault can destroy its own confirmation: tx_drop drops the
    reply frame outright, send_ok_lost swallows the SEND_OK completion of
    the very segment carrying the reply, and rx_stall tears the admin
    connection down in the forced chip re-init. Which faults mute the
    reply is timing-dependent, so a lost reply is never treated as
    failure for ANY case - the counters and the device's own `fired` are the
    real assertion, and a genuinely un-armed fault fails there. Only an
    explicit refusal fails here. This also means the disarm ALWAYS runs; the
    old early return on an arm timeout left the fault live to poison the rest
    of the run.
    """
    try:
        reply = admin(host, f"fault {arm}", timeout=timeout)
    except Exception:  # noqa: BLE001 - the fault may be eating our packets
        return None
    if "not compiled in" in reply:
        return None, "firmware built without Traits::FaultInjection"
    if "armed" not in reply:
        return False, f"device refused to arm: {reply.strip().splitlines()[:1]}"
    return None


def disarm(host):
    """Always, even if the device is unhappy - a leftover armed fault would poison every later test in the run."""
    for _ in range(8):
        try:
            admin(host, "fault none")
            break
        except Exception:  # noqa: BLE001 - the fault may be eating our packets
            time.sleep(2.0)


LIVENESS = "net.frames_received"


def restarted(before, after):
    """Whether the device restarted between the two samples: `frames_received` only ever grows."""
    return after.get(LIVENESS, 0) < before.get(LIVENESS, 0)


def judge(host, name, arm, counter, table, before, after, others):
    """What the device's counters say of a case, and `others`: (ok, line) verdicts of what ran beside them.

    A fault is wrong when any of them is; not recorded yet when nothing is wrong and a count has no record."""
    # A restart between the two samples makes every delta meaningless: the
    # counters begin again at zero, so a recovery path that DID run reads as
    # one that never fired, and the message below then accuses the stack.
    # `frames_received` only ever grows, so a FALL in it is proof the device
    # restarted - the "prove the board did not reboot before trusting a
    # counter" rule from docs/WORKFLOW.md, applied where the counters are
    # actually compared. Seen 2026-08-21 on the wired board: an external
    # RUN-pin reset mid-suite turned a passing rx_stall (its log showed
    # "FAULT rx_stall", "RX batch stalled", "rx_stalls = 1") into "the fault
    # never reached the code under test".
    if restarted(before, after):
        return None, (f"skipped: the device restarted during the test ({LIVENESS} fell from "
                      f"{before.get(LIVENESS)} to {after.get(LIVENESS)}), so the counters "
                      "prove nothing either way - re-run this one")

    try:
        reply = admin(host, "fault")
    except Exception as e:  # noqa: BLE001
        reply = f"(state unreadable: {e})"
    moved = after.get(counter, 0) - before.get(counter, 0)
    if moved <= 0:
        return False, (f"{counter} did not move "
                       f"- the fault never reached the code under test ({reply.split()[:6]})")
    counts = fault_judge.judge_counts(table, name, before, after)
    wrong = list(counts.wrong)
    # `disarm` leaves the number standing. All of the count is used up by the time the device serves again: a fault
    # that takes every frame lets no echo through before it is over, the others fire at the next transaction.
    wanted, fired = int(arm.split()[1]), fault_judge.fired(reply)
    if fired != wanted:
        wrong.append(
            f"the device says the fault fired {fired} times, armed for {wanted}")
    wrong += [line for ok, line in others if not ok]
    if wrong:
        return False, "; ".join(wrong)
    good = "; ".join([f"{counter} +{moved}", f"fired {fired}", f"exact: {counts.detail}"]
                     + [line for _ok, line in others])
    if counts.not_recorded:
        row = fault_judge.paste_line(table, name, counter, before, after)
        return None, f"not recorded yet: {', '.join(counts.not_recorded)} - to paste: {row} [{good}]"
    return True, good


def difference(before, after):
    return {k: after[k] - before.get(k, 0) for k in sorted(after) if after[k] != before.get(k, 0)}


def case_begins(name, host):
    """The counters the case `name` compares with, and when they were read.

    What they moved since the case before it read its last ones is a record of --deltas too, `behind <that case>`: a
    recovery that goes on, or a second one, is no part of any case and would be seen by nobody."""
    global LAST_READING
    counters, now = metrics(host), time.monotonic()
    if LAST_READING and DELTAS is not None:
        behind, left, since = LAST_READING
        DELTAS.append({"case": f"behind {behind}", "seconds": round(now - since, 1),
                       "delta": difference(left, counters)})
    LAST_READING = name, counters, now
    return counters, now


def case_ended(name, arm, counter, table, before, began, after, extra):
    """Its record of --deltas. No row to paste out of a run the device restarted in: its counters began again."""
    global LAST_READING
    LAST_READING = name, after, time.monotonic()
    if DELTAS is None:
        return
    DELTAS.append({"case": name, "arm": arm, "counter": counter, "driver": table.driver,
                   "seconds": round(LAST_READING[2] - began, 1), **extra,
                   "row": None if restarted(before, after)
                   else fault_judge.paste_line(table, name, counter, before, after),
                   "delta": difference(before, after)})


def run_case(host, name, arm, counter, settle, table):
    # Wait for the device to be fully back BEFORE arming anything. The faults
    # that force a chip reset (rx_stall, cmd_q_stall) cost a full re-init -
    # link negotiation plus DHCP, ~10 s - and without this the next case's
    # very first metrics fetch timed out against a device that was still
    # coming up, reporting a failure that belonged to the previous test.
    if wait_until_serving(host, 45.0) is None:
        return False, "device was still not serving when this case started"
    before, began = case_begins(name, host)
    if counter not in before:
        return None, f"counter {counter} not exported by this firmware"

    stream = open_stream(host)
    try:
        stream.open()
        stream.mark()
        refused = arm_fault(host, arm)
        if refused is not None:
            return refused
        # Give the fault something to fire on, then let recovery happen.
        traffic(host, 2.0)
        took = wait_until_serving(host, settle)
        disarm(host)
        if took is None:
            return False, f"device did NOT recover within {settle:.0f}s"
        # What was under way is waited for as long as the recovery itself may take: after an outage both ends' timers
        # stand at up to its length again (RFC 6298 5.5, the back-off).
        stream.finish(settle)
    finally:
        stream.close()

    after = metrics(host)
    case_ended(name, arm, counter, table, before, began, after,
               {"recovered_s": round(took, 2), "stream_bytes": stream.received,
                "stream_longest_wait_s": round(stream.longest_wait, 2)})
    carried = stream.verdict(
        fault_judge.gave_up_address(table, name, before, after), settle)
    ok, detail = judge(host, name, arm, counter,
                       table, before, after, [carried])
    if ok is None and stream.wrong_at is not None:
        # A restart explains a connection that ended and counters that say nothing, not a wrong byte.
        return False, f"{carried[1]}; {detail}"
    return ok, detail if detail.startswith("skipped") else f"recovered in {took:.1f}s, {detail}"


def open_stream(host):
    return fault_judge.CheckedStream(host, ECHO_PORT)


def open_probe(host, broadcast):
    return fault_judge.EchoProbe(host, broadcast, UDP_ECHO_PORT)


# Broadcasts asked before the fault and after the recovery, and how many of the first the device has to hear for this
# network to say anything about the second.
BROADCASTS = 10
BROADCASTS_HEARD = 5


def run_broadcast_restart(host, name, arm, counter, settle, table):
    """The radio's chip restarted, then: how long until a broadcast reaches the station again, and do they go on.

    The question goes out by broadcast, the answer comes back by unicast (EchoProbe), and a unicast question beside
    it says when the station itself was back. Transmit is withheld from the arming to the restart, and the restart
    drops what was staged: an answer to a question sent after the arming left the device after the restart."""
    if wait_until_serving(host, 45.0) is None:
        return False, "device was still not serving when this case started"
    broadcast = fault_judge.broadcast_address(host)
    if broadcast is None:
        return None, "skipped: this host is not on the device's own IPv4 network, no broadcast of it gets there"
    before, began = case_begins(name, host)
    if counter not in before:
        return None, f"counter {counter} not exported by this firmware"
    probe = open_probe(host, broadcast)
    try:
        heard_before = probe.share(BROADCASTS)
        if heard_before < BROADCASTS_HEARD:
            return None, (f"skipped: {heard_before} of {BROADCASTS} broadcasts reached the device before the fault - "
                          "this network does not carry them, so it cannot say when they are back")
        armed_at = time.monotonic()
        # Not the reply's whole wait: it is withheld with everything else, and the clock runs.
        refused = arm_fault(host, arm, timeout=2.0)
        if refused is not None:
            return refused
        asked, called = [], []
        while probe.first(called) is None and time.monotonic() - armed_at < settle:
            asked.append(probe.ask())
            called.append(probe.call())
            time.sleep(0.5)
            probe.collect()
        unicast, back = probe.first(asked), probe.first(called)
        heard_after = probe.share(BROADCASTS) if back is not None else 0
    finally:
        probe.close()
        disarm(host)

    def since(when):
        return "never" if when is None else f"after {when - armed_at:.1f}s"

    if wait_until_serving(host, 45.0) is None:
        return False, f"device did NOT recover (unicast {since(unicast)}, broadcast {since(back)})"
    after = metrics(host)
    case_ended(name, arm, counter, table, before, began, after,
               {"unicast_back_s": None if unicast is None else round(unicast - armed_at, 1),
                "broadcast_back_s": None if back is None else round(back - armed_at, 1),
                "broadcasts_before": heard_before, "broadcasts_after": heard_after})
    line = (f"broadcast back {since(back)} (unicast {since(unicast)}), then {heard_after} of {BROADCASTS} "
            f"heard ({heard_before} before)")
    heard = back is not None and 2 * heard_after >= heard_before
    if back is None:
        line += f" - none within {settle:.0f}s of the chip restart: the association carries no broadcast"
    elif not heard:
        line += " - fewer than half: the association carries next to no broadcast"
    return judge(host, name, arm, counter, table, before, after, [(heard, line)])


# The cases that are not run_case's.
RUNNERS = {"broadcast_restart": run_broadcast_restart}


# Filled by the cases when --deltas is given: one record per case and per pause behind one, written at the end.
DELTAS = None
# (the case, the counters it read last, when)
LAST_READING = None


# how long the transfer goes on by itself: past the reboot, inside the wait for its end
REBOOT_PUSH_S = 40.0


def run_reboot_under_load(host):
    """Reboot the device while a bulk transfer is running."""
    import socket as _socket
    import threading

    before, _ = case_begins("reboot-under-load", host)
    outcome = {}

    def push():
        try:
            sock = _socket.create_connection((host, 8081), 5)   # sink port
            sock.settimeout(20)
            payload = b"x" * 1400
            sent = 0
            # By time, not by size: 40 MiB were gone after 0.4 s on a fast link, 2.6 s before the reboot. Then nothing was
            # under way, and the check behind it asked the process that was about to go.
            end = time.monotonic() + REBOOT_PUSH_S
            try:
                while time.monotonic() < end:
                    sock.sendall(payload)
                    sent += len(payload)
            except OSError as exc:
                # THE point of the test. A peer must learn that the far end has
                # gone - by reset, or by the connection closing - rather than
                # blocking for ever on a socket nobody will ever read again.
                outcome["ended"] = type(exc).__name__
            else:
                outcome["ended"] = "sent everything"
            outcome["bytes"] = sent
            sock.close()
        except OSError as exc:
            outcome["ended"] = f"never started: {exc}"

    worker = threading.Thread(target=push, daemon=True)
    worker.start()
    time.sleep(3.0)   # let the transfer get going

    if admin(host, "reboot") is None:
        return False, "the reboot command did not answer"

    worker.join(timeout=45)
    if worker.is_alive():
        return False, "the peer was left hanging - no reset, no close, 45s"

    saw = f"peer saw {outcome.get('ended')} after {outcome.get('bytes', 0) // 1024} KiB"
    if wait_until_serving(host, 120.0) is None:
        return False, f"{saw}, but the device never came back"
    if not restarted(before, metrics(host)):
        return False, f"{saw}, and the device did not restart ({LIVENESS} did not fall)"
    if not outcome.get("bytes") or outcome["ended"] == "sent everything":
        return False, f"{saw}: no transfer was under way when the device restarted"
    return True, f"{saw}; device back and serving"


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", nargs="?", default="192.168.1.237")
    ap.add_argument("--skip-reboot", action="store_true",
                    help="skip the reboot-under-load case")
    ap.add_argument("--deltas", metavar="FILE",
                    help="write every counter delta of each case to FILE (JSON lines) and print each case's row for "
                    "fault_judge.py's tables")
    ap.add_argument("--self-test", action="store_true",
                    help="the judgement against made-up devices and recorded counts; needs no device")
    ap.add_argument("-t", "--test", default="all",
                    choices=["all", *sorted({c[0] for c in CASES + RADIO_CASES + T1S_CASES + CH390_CASES})])
    args = ap.parse_args()
    if args.self_test:
        import net_faults_self_test
        return net_faults_self_test.run()
    global DELTAS
    if args.deltas:
        DELTAS = []

    log(f"fault injection against {args.host}\n")
    if not echo_ok(args.host):
        log(red("device is not serving before we start - aborting"))
        return 2

    driver_cases, table, which = select_cases(args.host)
    log(f"  driver: {which}\n")
    cases = driver_cases if args.test == "all" else [
        c for c in driver_cases if c[0] == args.test]
    if not cases:
        log(red(f"  case {args.test} does not exist for this driver"))
        return 2

    results = []
    for name, arm, counter, settle in cases:
        log(f"  {name} ...")
        # Per CASE, not per suite. This is the suite where a fifteen-second
        # stall appeared once and could not be diagnosed, and it is deliberately
        # breaking the device - so "what was the device doing" has to be
        # answerable for the exact case that failed, not for the whole run.
        with device_log.Capture(f"faults-{name}") as captured:
            try:
                ok, detail = RUNNERS.get(name, run_case)(
                    args.host, name, arm, counter, settle, table)
            except Exception as e:  # noqa: BLE001
                ok, detail = False, f"exception: {e}"
        results.append((name, ok, detail))
        tag = yellow("[SKIP]") if ok is None else (
            green("[PASS]") if ok else red("[FAIL]"))
        log(f"  {tag} {name:<16} {detail}")

        if ok is False:
            log(captured.summary(tail=30))
        else:
            # A fault case is SUPPOSED to make the device miss a beat, so a
            # short silence here is the test working. Only an outlier earns a
            # line in a passing run - the wedge recovery is specified in
            # milliseconds, so seconds of silence is news either way.
            silence = captured.silent_for()
            if silence >= 5.0:
                log(yellow(f"      note: device logged nothing for {silence:.1f}s "
                           f"during {name} (recovery is meant to be milliseconds)"))
        # What the fault leaves behind (a segment repeated a second and three
        # seconds later) is counted here, not in the next case.
        time.sleep(PAUSE_SECONDS)

    # The harshest recovery of all: the device disappears mid-transfer.
    #
    # Every case above breaks something INSIDE the device and watches it heal.
    # This breaks the device itself, while a bulk transfer is in flight, and
    # checks the two things that matter to whoever was talking to it: the peer
    # is not left hanging on a connection that will never speak again, and the
    # device comes back on its own. A reboot under load is a different path from
    # a reboot at idle - there are queued frames, an established connection and
    # a peer with unacknowledged data.
    if not args.skip_reboot:
        log("  reboot-under-load ...")
        try:
            ok, detail = run_reboot_under_load(args.host)
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"exception: {e}"
        results.append(("reboot-under-load", ok, detail))
        log(("  " + green("[PASS]") if ok else "  " + red("[FAIL]"))
            + f" {'reboot-under-load':<16} {detail}")

    if args.deltas:
        with open(args.deltas, "w") as out:
            for record in DELTAS:
                out.write(json.dumps(record) + "\n")
        log(
            f"\n  as counted in this run, for fault_judge.py's {table.driver} table:")
        for record in (case for case in DELTAS if "row" in case):
            log(f"        {record['row'] or '# ' + record['case'] + ': the device restarted, no counts'}")

    passed = sum(1 for _n, ok, _d in results if ok is True)
    failed = sum(1 for _n, ok, _d in results if ok is False)
    skipped = sum(1 for _n, ok, _d in results if ok is None)
    log(f"\n  --> {passed}/{len(results)} passed"
        + (yellow(f", {skipped} skipped") if skipped else "")
        + (red(f", {failed} failed") if failed else ""))
    # The last case may have forced a reset; give it the same grace every
    # other case gets before calling the device dead.
    if wait_until_serving(args.host, 45.0) is None:
        log(red("  device is NOT serving at the end of the run"))
        return 1
    log(green("  device is serving normally at the end of the run"))
    # A skip is not a pass - coverage was lost - but it is not a FAILURE
    # either: nothing was found wrong. Exit 3 says that, and run_all.sh shows
    # it as a skip. Returning 1 made a run where every fault behaved report
    # the same red as one where a recovery path was broken (2026-08-21).
    if failed:
        return 1
    return SKIPPED if skipped else 0


if __name__ == "__main__":
    sys.exit(main())
