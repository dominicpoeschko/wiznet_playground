#!/usr/bin/env python3
"""Attach the device's own log to whatever test is running.

    # from a shell (this is what run_all.sh does)
    mark=$(scripts/device_log.py --mark)
    ... run a suite ...
    scripts/device_log.py --report "$mark" --label services --on-failure

    # from Python
    from device_log import Capture
    with Capture("spi_wedge") as cap:
        ...
    if not ok:
        print(cap.summary())

WHY THIS EXISTS

On 2026-08-13 the admin port went unresponsive for over fifteen seconds
immediately after the `spi_wedge` fault case. The suite reported "could not arm
the fault: timed out" and that was the entire record: by the time anyone looked,
the device had recovered and the only witness - its own log - had scrolled past
in a terminal nobody was watching. Five attempts failed to reproduce it.

The device already writes everything it says to `build/rtt_log/<target>/*.rttlog`,
timestamped on both sides. Nothing read those files. So a stall that a test
DETECTED was still not a stall anyone could DIAGNOSE.

WHAT IT GIVES YOU

A test failure now carries the device's own account of the same seconds: the
lines it logged, and - the part that matters for a stall - the largest interval
during which it logged NOTHING. `Telemetry.hpp` prints a `loops/500ms` line
twice a second, so silence is not ambiguous. A gap of fifteen seconds in that
heartbeat is the stall, seen from inside.

Gaps are reported whether or not the test failed, because a device that went
quiet for two seconds during a test that passed is exactly the kind of thing
that is only noticed in hindsight.

DEGRADES QUIETLY. A `release` build logs nothing and has no rttlog; a run
without the printer attached has no new lines. Neither is an error - the report
says what it found and the test result stands on its own.
"""

from __future__ import annotations

import argparse
import csv
import io
import pathlib
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from unittest import mock

REPO = pathlib.Path(__file__).resolve().parent.parent
# BUILD_DIR mirrors devcheck.sh/devcycle.sh: a second toolchain tree (arm_gcc) runs its own printer,
# which writes under that tree - looking in build/ would attach the wrong (or a stale) log.
_BUILD = pathlib.Path(os.environ.get("BUILD_DIR", REPO / "build"))
LOG_ROOT = _BUILD / "rtt_log"
ARTIFACT_DIR = _BUILD / "test_logs"

# The device's telemetry heartbeat is every 500 ms, so anything above a couple
# of seconds means it stopped talking rather than merely had nothing to say.
# Deliberately not tuned finer: this is a "look at this" threshold, not a pass
# or fail one, and a noisy detector is one people stop reading.
DEFAULT_GAP_SECONDS = 2.0


def newest_log(target: str | None = None) -> pathlib.Path | None:
    """The rttlog the printer is currently writing to.

    Picked by modification time rather than by name so it follows the printer
    across a reflash, which starts a new file. Without a target, $DEVICE_LOG_TARGET
    (devcheck.sh sets it to the target it flashed) narrows it to that target's
    directory: with two boards logging at once the newest file of all is the
    other board's half the time (2026-11-24, both probes in use).
    """
    target = target or os.environ.get("DEVICE_LOG_TARGET") or None
    roots = [LOG_ROOT / target] if target else (
        [p for p in LOG_ROOT.iterdir() if p.is_dir()] if LOG_ROOT.is_dir() else [])
    candidates = [f for root in roots if root.is_dir()
                  for f in root.glob("*.rttlog")]
    return max(candidates, key=lambda f: f.stat().st_mtime, default=None)


def _parse_time(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


class Window:
    """The device's log over one span of wall-clock time."""

    def __init__(self, path: pathlib.Path | None, start: int, end: int | None = None):
        self.path = path
        self.start = start
        self.end = end if end is not None else (
            path.stat().st_size if path else 0)
        self.written = False    # settle(): whether the file grew meanwhile

    def settle(self, timeout: float = 20.0) -> "Window":
        """Wait until the log has what the device had said by now: a line stamped at or after this call.

        NOT optional, and it is the difference between a useful report and an
        empty one: the printer holds a line back for a moment (it sorts by the
        device's time and writes every 100 ms), so a report produced the
        instant a test fails would contain none of the seconds that matter.

        The firmware logs every 500 ms, so this is half a second. Not "until
        the file stands still": under that heartbeat it never does, and every
        call waited its time out - a soak took its live printer for a dead one
        in cycle 1 and went on without the log. `written` is False when nothing
        at all came for `timeout` seconds: nobody writes this file any more, or
        the device has stopped.
        """
        if self.path is None:
            return self
        called, size = time.time(), self.path.stat().st_size
        give_up = time.monotonic() + timeout
        while not (caught_up := self.newest() >= called) and time.monotonic() < give_up:
            time.sleep(0.2)
        self.end = self.path.stat().st_size
        self.written = caught_up or self.end > size
        return self

    def newest(self) -> float:
        """The time of the last line in the file, 0.0 without one."""
        with self.path.open("rb") as f:
            f.seek(max(0, self.path.stat().st_size - 8192))
            lines = f.read().decode("utf-8", errors="replace").splitlines()
        times = (_parse_time(line.partition(",")[0])
                 for line in reversed(lines))
        return next((when.timestamp() for when in times if when), 0.0)

    @property
    def raw(self) -> str:
        if self.path is None or self.end <= self.start:
            return ""
        with self.path.open("rb") as f:
            f.seek(self.start)
            return f.read(self.end - self.start).decode("utf-8", errors="replace")

    def rows(self) -> list[dict]:
        """Parsed log rows. The message field contains commas and quotes, so this
        goes through a real CSV reader rather than a split."""
        text = self.raw
        if not text:
            return []
        # The window starts mid-file, so there is no header to read - name the
        # columns explicitly and drop a first line that was cut in half.
        fields = ["recv_time_utc", "channel", "file", "line",
                  "function", "log_level", "uc_time", "message"]
        out = []
        for row in csv.DictReader(io.StringIO(text), fieldnames=fields):
            when = _parse_time((row.get("recv_time_utc") or "").strip())
            if when is None:
                continue                      # truncated first line, or the header
            row["_when"] = when
            out.append(row)
        return out

    def gaps(self, threshold: float = DEFAULT_GAP_SECONDS) -> list[tuple[float, dict, dict]]:
        """Every interval the device spent silent, longest first."""
        rows = self.rows()
        found = []
        for before, after in zip(rows, rows[1:]):
            seconds = (after["_when"] - before["_when"]).total_seconds()
            if seconds >= threshold:
                found.append((seconds, before, after))
        return sorted(found, key=lambda g: g[0], reverse=True)

    def save(self, label: str) -> pathlib.Path | None:
        if not self.raw:
            return None
        ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        safe = "".join(c if c.isalnum() or c in "-_." else "-" for c in label)
        path = ARTIFACT_DIR / f"{stamp}-{safe}.rttlog"
        path.write_text(self.raw)
        return path

    def summary(self, label: str, tail: int = 25, save: bool = True) -> str:
        rows = self.rows()
        if self.path is None:
            return f"  device log: none found under {LOG_ROOT} (is the printer running?)"
        if not rows:
            return (f"  device log: {self.path.name} produced no lines during '{label}' "
                    "- the printer may not be attached, or this build does not log")

        parts = [
            f"  device log: {len(rows)} lines during '{label}' ({self.path.name})"]

        for seconds, before, after in self.gaps()[:3]:
            parts.append(
                f"  {'!!' if seconds >= 5 else '..'} SILENT for {seconds:.1f}s "
                f"between {before['recv_time_utc']} and {after['recv_time_utc']}")
            parts.append(f"       last before: {before['file']}:{before['line']} "
                         f"{before['message'][:100]}")
            parts.append(f"       first after: {after['file']}:{after['line']} "
                         f"{after['message'][:100]}")

        interesting = [r for r in rows if r.get(
            "log_level") in ("error", "crit", "warn")]
        for row in interesting[:10]:
            parts.append(f"  !! {row['log_level']} {row['file']}:{row['line']} "
                         f"{row['message'][:140]}")

        for row in rows[-tail:]:
            parts.append(f"     {row['recv_time_utc']} {row['file']}:{row['line']} "
                         f"{row['message'][:140]}")

        if save:
            written = self.save(label)
            if written:
                parts.append(f"  full device log for this window: {written}")
        return "\n".join(parts)


class Capture:
    """Context manager form, for use inside a Python suite."""

    def __init__(self, label: str, target: str | None = None):
        self.label = label
        self.path = newest_log(target)
        self.start = self.path.stat().st_size if self.path else 0
        self.window: Window | None = None

    def __enter__(self) -> "Capture":
        return self

    def __exit__(self, *exc) -> bool:
        self.window = Window(self.path, self.start)
        return False

    def summary(self, tail: int = 25, save: bool = True) -> str:
        self.window = (self.window or Window(self.path, self.start)).settle()
        return self.window.summary(self.label, tail=tail, save=save)

    def silent_for(self) -> float:
        """The longest silence in this window, in seconds. 0.0 if none."""
        self.window = (self.window or Window(self.path, self.start)).settle()
        gaps = self.window.gaps()
        return gaps[0][0] if gaps else 0.0


class MadeUpPrinter:
    """For self-tests: the clock (nobody waits for it) and the log a printer writes meanwhile, a line every 500 ms
    until `dies`."""

    def __init__(self, path: pathlib.Path, dies: float = float("inf")):
        self.path, self.dies = path, dies
        self.now = self.written = 1_800_000_000.0
        path.write_text("")
        self.sleep(1.0)

    def time(self) -> float:
        return self.now

    monotonic = time

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        with self.path.open("a") as log:
            while self.written + 0.5 <= min(self.now, self.dies):
                self.written += 0.5
                stamp = datetime.fromtimestamp(self.written, timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%S.%f")[:-3]
                log.write(
                    f'{stamp}Z,0,"T.hpp",1,"f",info,1ns,"heartbeat","m"\n')


def self_test() -> int:
    """settle() against a printer that writes on, one that died and one that dies while it waits."""
    failures = []

    def expect(what, got, wanted):
        if got != wanted:
            failures.append(f"{what}: {got!r}, expected {wanted!r}")

    def settled(dies_after):
        """(what the report waited, whether the log is still written, whether it holds what was said by then)."""
        with tempfile.TemporaryDirectory() as tmp:
            printer = MadeUpPrinter(pathlib.Path(tmp) / "a.rttlog")
            with mock.patch.dict(globals(), time=printer, newest_log=lambda _target: printer.path):
                with Capture("test") as capture:
                    printer.sleep(5.2)
                called, printer.dies = printer.now, printer.now + dies_after
                capture.silent_for()
                window = capture.window
                return printer.now - called, window.written, window.rows()[-1]["_when"].timestamp() >= called

    waited, written, whole = settled(dies_after=1000.0)
    expect("a printer that writes on: the report waits for the next line, not for the end of the log",
           (waited < 1.0, written, whole), (True, True, True))
    expect("a printer that died", settled(dies_after=0.0)[1:], (False, False))
    expect("a device that says nothing more a second later: the printer was there",
           settled(dies_after=0.4)[1], True)
    for line in failures:
        print(f"device_log: {line}")
    print(f"device_log: {'FAILED' if failures else 'ok'} (self-test)")
    return 1 if failures else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mark", action="store_true",
                    help="print PATH:OFFSET for the live log, to pass to --report")
    ap.add_argument("--report", metavar="PATH:OFFSET",
                    help="summarise the log written since that mark")
    ap.add_argument("--label", default="test", help="what to call this window")
    ap.add_argument("--target", default=None,
                    help="rtt_log subdirectory (e.g. release_log)")
    ap.add_argument("--tail", type=int, default=25)
    ap.add_argument("--gaps-only", action="store_true",
                    help="report silences only; say nothing when there were none")
    ap.add_argument("--self-test", action="store_true",
                    help="check the waiting for the log against a made-up printer")
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    if args.mark:
        path = newest_log(args.target)
        print(f"{path}:{path.stat().st_size}" if path else ":0")
        return 0

    if not args.report:
        ap.print_help()
        return 2

    raw_path, _, offset = args.report.rpartition(":")
    path = pathlib.Path(raw_path) if raw_path and raw_path != "None" else None
    if path is not None and not path.exists():
        path = None
    window = Window(path, int(offset or 0)).settle()

    if args.gaps_only:
        gaps = window.gaps()
        if not gaps:
            return 0
        print(
            f"  device log: {args.label} - longest silence {gaps[0][0]:.1f}s")
        saved = window.save(args.label)
        if saved:
            print(f"  full device log for this window: {saved}")
        return 0

    print(window.summary(args.label, tail=args.tail))
    return 0


if __name__ == "__main__":
    sys.exit(main())
