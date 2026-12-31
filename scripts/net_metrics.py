#!/usr/bin/env python3
"""Read the device's stack metrics over the admin port (TCP 8083).

The device also logs its counters, but that needs a J-Link attached and a
running uc_log_printer. This reads them straight off the network, so a test can
assert on them:

    ./net_metrics.py 192.168.1.237                  # print everything
    ./net_metrics.py 192.168.1.237 --nonzero        # only what moved off zero
    ./net_metrics.py 192.168.1.237 --json           # machine readable
    ./net_metrics.py 192.168.1.237 --save before.json
    ./net_metrics.py 192.168.1.237 --diff before.json    # what changed since

Wire format is deliberately dull - `<name> <value>` per line, terminated by a
line reading `end`:

    net.frames_received 7170
    net.tcp_rx_window_closed 554
    drv.cmd_q_stalls 0
    end

`net.` is the protocol stack (Counters.hpp), `drv.` the link driver's health
block. An empty `net.` section means the firmware was built with
`Traits::Metrics = false`.
"""

import argparse
import json
import sys
import time
from unittest import mock

import devlib

DEFAULT_PORT = 8083


def table(reply):
    """{name: int} of a whole `metrics` reply; an OSError for part of one. Part of a table is no table: a counter that
    is not there reads as zero, so that a malfunction behind the cut goes unseen and an old count is charged to whoever
    asks next."""
    if not devlib.reply_complete(reply.encode()):
        raise devlib.ReplyCut(
            f"the counter table ended after {len(reply)} bytes, before its `end`")
    return {name: int(value) for name, value in devlib.parse(reply).items() if value.lstrip("-").isdigit()}


def fetch(host, port=DEFAULT_PORT, timeout=5.0):
    """The device's counter table, asked for once more when it does not come or not whole; then an OSError."""
    try:
        return table(devlib.admin_strict(host, "metrics", timeout, port))
    except OSError:
        time.sleep(1.0)
        return table(devlib.admin_strict(host, "metrics", timeout, port))


def self_test():
    """fetch() against a device that answers whole, in part, and not at all."""
    failures = []
    whole, part = "net.a 1\ndrv.b -2\nnet.version x\nend\n", "net.a 1\ndrv."

    def fetched(*replies):
        """(the table or the error's name, how often the device was asked) for a device that says `replies` in turn."""
        def answer(*_):
            asked.append(1)
            reply = replies[len(asked) - 1]
            if isinstance(reply, str):
                return reply
            raise reply
        asked = []
        with mock.patch.object(devlib, "admin_strict", answer), mock.patch.object(time, "sleep", lambda _seconds: None):
            try:
                return fetch("192.0.2.1"), len(asked)
            except OSError as error:
                return type(error).__name__, len(asked)

    counters, silent = {"net.a": 1, "drv.b": -2}, TimeoutError()
    for what, replies, wanted in (("a whole table", [whole], (counters, 1)),
                                  ("one that ends early, then a whole one",
                                   [part, whole], (counters, 2)),
                                  ("no answer, then a whole one", [
                                   silent, whole], (counters, 2)),
                                  ("two that end early", [
                                   part, part], ("ReplyCut", 2)),
                                  ("no answer twice", [silent, silent], ("TimeoutError", 2))):
        got = fetched(*replies)
        if got != wanted:
            failures.append(f"{what}: {got!r}, expected {wanted!r}")
    for line in failures:
        print(f"net_metrics: {line}")
    print(f"net_metrics: {'FAILED' if failures else 'ok'} (self-test)")
    return 1 if failures else 0


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("host", nargs="?")
    p.add_argument("port", nargs="?", type=int, default=DEFAULT_PORT)
    p.add_argument("--nonzero", action="store_true",
                   help="hide counters that are still zero")
    p.add_argument("--json", action="store_true", help="print as JSON")
    p.add_argument("--save", metavar="FILE", help="write the snapshot to FILE")
    p.add_argument("--diff", metavar="FILE",
                   help="show what changed since FILE")
    p.add_argument("--self-test", action="store_true",
                   help="check the reading of the table against made-up replies")
    args = p.parse_args()
    if args.self_test:
        return self_test()
    if not args.host:
        p.error("a device address, or --self-test")

    try:
        now = fetch(args.host, args.port)
    except OSError as e:
        print(
            f"could not read metrics from {args.host}:{args.port}: {e}", file=sys.stderr)
        return 1

    if not now:
        print("no metrics returned "
              "(built with Traits::Metrics = false, or nothing listening)", file=sys.stderr)
        return 2

    if args.save:
        with open(args.save, "w") as f:
            json.dump(now, f, indent=1, sort_keys=True)

    if args.diff:
        with open(args.diff) as f:
            before = json.load(f)
        rows = [(k, v - before.get(k, 0))
                for k, v in now.items() if v != before.get(k, 0)]
        if not rows:
            print("nothing changed")
            return 0
        width = max(len(k) for k, _ in rows)
        for k, d in rows:
            print(f"{k:<{width}}  {d:+d}")
        return 0

    rows = [(k, v) for k, v in now.items() if v != 0 or not args.nonzero]
    if args.json:
        print(json.dumps(dict(rows), indent=1, sort_keys=True))
        return 0
    if not rows:
        print("all counters zero")
        return 0
    width = max(len(k) for k, _ in rows)
    for k, v in rows:
        print(f"{k:<{width}}  {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
