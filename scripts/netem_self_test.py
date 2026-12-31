#!/usr/bin/env python3
"""lossy-link's helper (tools/netem_helper.c) against real packets: only the board's address is impaired, and the
interface is as before whatever ended the lease.

    ./scripts/netem_self_test.py [helper source]

Needs no root and touches no interface of this machine: it builds the helper, then runs itself in a user and network
namespace (`unshare -rn`), where a veth pair is the wire and its far end, in a second network namespace, has two
addresses: the board's and another host's. Without a compiler, libcap or such a namespace it says so and passes.

Delays are read from the kernel's receive stamps, as a median: a busy machine moves them by microseconds, netem by 10
to 30 ms.
"""
import os
import pathlib
import random
import select
import signal
import socket
import statistics
import struct
import subprocess
import sys
import tempfile
import time

SOURCE = pathlib.Path(__file__).resolve().parent.parent / \
    "tools" / "netem_helper.c"
BOARD, OTHER, PORT = "10.9.0.2", "10.9.0.3", 9
DATAGRAMS = 4000
SO_TIMESTAMPNS = 35     # asm-generic/socket.h; Python has no name for it


def run(*command):
    return subprocess.run(command, capture_output=True, text=True, check=False)


def qdiscs():
    return run("tc", "qdisc", "show", "dev", "host0").stdout + run("tc", "filter", "show", "dev", "host0").stdout


class Wire:
    """host0, here, and the far end's two addresses, in a namespace only this process's sockets are in."""

    def __init__(self):
        here = os.open("/proc/self/ns/net", os.O_RDONLY)
        os.unshare(os.CLONE_NEWNET)
        far = os.open("/proc/self/ns/net", os.O_RDONLY)
        os.setns(here)
        namespace = f"/proc/{os.getpid()}/fd/{far}"
        for command in (f"ip link add host0 type veth peer name far0 netns {namespace}",
                        "ip addr add 10.9.0.1/24 brd 10.9.0.255 dev host0", "ip link set host0 up",
                        *(f"tc qdisc {what}" for kind in ("netem", "prio", "fq")
                          for what in (f"add dev host0 root {kind}", "del dev host0 root"))):
            self.setup(command)
        os.setns(far)
        for command in (f"ip addr add {BOARD}/24 dev far0", f"ip addr add {OTHER}/24 dev far0", "ip link set far0 up"):
            self.setup(command)
        self.receivers = {address: self.receiver(
            address) for address in (BOARD, OTHER)}
        os.setns(here)
        self.sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    @staticmethod
    def setup(command):
        done = run(*command.split())
        if done.returncode != 0:
            print(
                f"netem_self_test: no '{command}' here ({done.stderr.strip()}) - skipped")
            sys.exit(0)

    @staticmethod
    def receiver(address):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
        s.bind((address, PORT))
        return s

    def measure(self):
        """{address: (datagrams lost, median delay in ms)} of DATAGRAMS to each, sent in turns. 100 of each at a time:
        that fits the receivers' buffers, and netem's 1000. One that comes late is read with the next hundred."""
        delays = {BOARD: [], OTHER: []}
        for left in range(DATAGRAMS - 100, -1, -100):
            for _ in range(100):
                for address in delays:
                    self.sender.sendto(struct.pack(
                        "q", time.time_ns()), (address, PORT))
            while ready := select.select(self.receivers.values(), [], [], 0.05 if left else 0.5)[0]:
                for s in ready:
                    data, ancillary, _, _ = s.recvmsg(64, 64)
                    seconds, nanoseconds = struct.unpack("qq", ancillary[0][2])
                    delays[s.getsockname()[0]].append(
                        seconds * 10**9 + nanoseconds - struct.unpack("q", data)[0])
        return {address: (DATAGRAMS - len(got), statistics.median(got or [0]) / 1e6) for address, got in delays.items()}


class Lease:
    """The helper at work, or its refusal (`said`)."""

    def __init__(self, helper, *arguments):
        self.process = subprocess.Popen([helper, *arguments], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True,
                                        start_new_session=True)
        self.ready = self.process.stdout.readline() == "ready\n"

    def guard(self):
        pid = self.process.pid
        return int(pathlib.Path(f"/proc/{pid}/task/{pid}/children").read_text(encoding="ascii"))

    def end(self):
        """Closes the pipe and waits until each of its processes is gone: they hold stdout. (status, stderr)"""
        _, said = self.process.communicate()
        return self.process.returncode, said


def in_namespace(helper):
    """Every check, inside `unshare -rn`. Exit status 0, or 1 with a line a failure."""
    wire, failures = Wire(), []

    def expect(what, got, wanted):
        if got != wanted:
            failures.append(f"{what}: {got!r}, expected {wanted!r}")

    def expect_clean(when):
        for address, (lost, delay) in wire.measure().items():
            expect(f"{when}: {address} lost of {DATAGRAMS}", lost, 0)
            expect(f"{when}: {address} delayed ({delay:.3f} ms)",
                   delay > 5, False)

    untouched = qdiscs()
    expect_clean("before")
    lease = Lease(helper, "host0", "5", BOARD)
    expect("the lease begins", lease.ready, True)
    held = wire.measure()
    lost, delay = held[BOARD]
    # 200 of 4000 are 5 %; the standard deviation is 14
    expect(
        f"the board loses about 5 % ({lost} of {DATAGRAMS})", 100 < lost < 300, True)
    expect(f"the board's are delayed ({delay:.3f} ms)", 5 < delay < 40, True)
    lost, delay = held[OTHER]
    expect("the other host loses under the lease", lost, 0)
    expect(
        f"the other host's are delayed under the lease ({delay:.3f} ms)", delay > 5, False)

    expect("the others' band is an fq", any(line.startswith("qdisc fq ") and " parent 4b56:1 " in line
                                            for line in qdiscs().splitlines()), True)

    second = Lease(helper, "host0", "20", OTHER)
    expect("a second lease on the interface",
           (second.ready, second.end()[0]), (False, 1))
    expect("... leaves the first one", "loss 5%" in qdiscs(), True)
    expect("the pipe closed: status, stderr", lease.end(), (0, ""))
    expect("... and the interface", qdiscs(), untouched)
    expect_clean("after")

    def ended(how, kill, *command):
        lease = Lease(*command or (helper, "host0", "5", BOARD))
        expect(f"{how}: the lease had begun",
               (lease.ready, qdiscs() != untouched), (True, True))
        kill(lease)
        # ... by themselves, with the pipe to them still open: the end of their stdout
        expect(f"{how}: its processes are gone", bool(
            select.select([lease.process.stdout], [], [], 20)[0]), True)
        expect(f"{how}: the interface", qdiscs(), untouched)
        lease.end()

    def terminate_both(lease):
        os.kill(lease.guard(), signal.SIGTERM)
        lease.process.terminate()

    ended("the helper and its guard terminated", terminate_both)
    ended("the helper killed", lambda lease: lease.process.kill())
    ended("its process group killed", lambda lease: os.killpg(
        lease.process.pid, signal.SIGKILL))

    # Killed while it still installs: a tc it had started may add the root behind its death. One in twenty left it when
    # the guard did not wait for that tc.
    moments = random.Random(5)
    for _ in range(40):
        lease = subprocess.Popen(
            [helper, "host0", "5", BOARD], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        time.sleep(moments.uniform(0, 0.04))
        lease.kill()
        lease.communicate()
        if qdiscs() != untouched:
            failures.append(
                "the helper killed while it installed: the qdisc stays")
            run("tc", "qdisc", "del", "dev", "host0", "root")

    ended("its caller killed", lambda lease: lease.process.kill(),
          "sh", "-c", f"{helper} host0 5 {BOARD}; :")

    lease = Lease(helper, "host0", "5", BOARD)
    os.kill(lease.guard(), signal.SIGKILL)
    expect("the guard killed: status, stderr", lease.end(), (0, ""))
    expect("the guard killed: the interface", qdiscs(), untouched)

    # Both at once: the helper is stopped, so that it cannot see the guard's end before its own.
    lease = Lease(helper, "host0", "5", BOARD)
    guard = lease.guard()
    lease.process.send_signal(signal.SIGSTOP)
    os.kill(guard, signal.SIGKILL)
    lease.process.kill()
    lease.end()
    expect("both killed: that leaves the qdisc", qdiscs() != untouched, True)
    lease = Lease(helper, "host0", "5", BOARD)
    expect("... which the next lease takes over",
           (lease.ready, lease.end()), (True, (0, "")))
    expect("... and away", qdiscs(), untouched)

    run("tc", "qdisc", "add", "dev", "host0", "root",
        "handle", "1:", "pfifo", "limit", "77")
    foreign = qdiscs()
    lease = Lease(helper, "host0", "5", BOARD)
    expect("somebody else's root: refused",
           (lease.ready, lease.end()[0]), (False, 1))
    expect("... and left alone",
           ("limit 77p" in foreign, qdiscs()), (True, foreign))
    run("tc", "qdisc", "del", "dev", "host0", "root")

    # The interface under another name: the same one for a second lease, and for the end of the first.
    run("ip", "link", "property", "add", "dev", "host0", "altname", "host0alias")
    lease = Lease(helper, "host0", "5", BOARD)
    second = Lease(helper, "host0alias", "20", OTHER)
    expect("a second lease by the interface's other name",
           (second.ready, second.end()[0]), (False, 1))
    lease.end()
    run("ip", "link", "property", "del", "dev", "host0", "altname", "host0alias")
    lease = Lease(helper, "host0", "5", BOARD)
    run("ip", "link", "set", "host0", "name", "host1")
    renamed = (lease.ready, lease.end()[0])
    run("ip", "link", "set", "host1", "name", "host0")
    expect("the interface renamed under a lease: said", renamed, (True, 1))
    expect("... and its qdisc gone all the same", qdiscs(), untouched)

    for arguments in (["5"], ["5", "0.0.0.0"], ["5", "127.0.0.1"], ["5", "224.0.0.251"], ["5", "239.255.255.250"],
                      ["5", "255.255.255.255"], ["5", "10.9.0.255"], [
                          "5", "fd00::1"], ["5", "10.9.0.0/24"],
                      ["5", "10.9.0"], ["5", ""], ["5%", BOARD], [
                          "20.1", BOARD], ["100", BOARD],
                      ["-1", BOARD], ["nan", BOARD], ["5", BOARD, "x"]):
        lease = Lease(helper, "host0", *arguments)
        expect(f"refused: {arguments}",
               (lease.ready, lease.end()[0]), (False, 2))
    expect("after the refusals", qdiscs(), untouched)

    lease = Lease(helper, "host0", "5", BOARD)
    run("ip", "link", "del", "host0")
    status, said = lease.end()
    expect("the interface gone under a lease: said, and nobody sent to delete anything",
           (lease.ready, status, "went away" in said, "sudo tc" in said), (True, 1, True, False))

    for line in failures:
        print(f"netem_self_test: {line}")
    (lost, delay), (other_lost, other_delay) = held[BOARD], held[OTHER]
    print(f"netem_self_test: {'FAILED' if failures else 'ok'} (under the lease the board's address lost {lost} of "
          f"{DATAGRAMS}, delayed by {delay:.1f} ms; the other one {other_lost}, {other_delay:.3f} ms)")
    return 1 if failures else 0


def main():
    if sys.argv[1:2] == ["--in-namespace"]:
        return in_namespace(sys.argv[2])
    source = pathlib.Path(sys.argv[1]) if sys.argv[1:] else SOURCE
    libcap = subprocess.run(["sh", "-c", "echo '#include <sys/capability.h>' | cc -E -xc -"], capture_output=True,
                            check=False)
    for missing, probe in (("no cc with libcap's headers", libcap), ("no tc", run("sh", "-c", "tc -V")),
                           ("no user and network namespace", run("sh", "-c", "unshare -rn true"))):
        if probe.returncode != 0:
            print(f"netem_self_test: {missing} here - skipped")
            return 0
    with tempfile.TemporaryDirectory(prefix="netem_self_test_") as directory:
        helper = f"{directory}/helper"
        built = run("cc", "-O2", "-Wall", "-Wextra", "-Werror",
                    "-o", helper, str(source), "-lcap")
        if built.returncode != 0:
            print(f"netem_self_test: {source} does not build:\n{built.stderr}")
            return 1
        return subprocess.run(["unshare", "-rn", sys.executable, "-B", __file__, "--in-namespace", helper],
                              check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
