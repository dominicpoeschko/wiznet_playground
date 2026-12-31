#!/usr/bin/env python3
"""Every host suite, in a loop, for hours - with numbers at the end.

    ./scripts/soak.py 10.42.0.65 --hours 8
    ./scripts/soak.py 10.42.0.65 --hours 8 --skip raw,dhcp
    ./scripts/soak.py 10.42.0.65 --cycles 3 --quick
    ./scripts/soak.py --report build/soak/20260819_101500     # stats, no device

WHAT THIS IS FOR

The suites in docs/TESTING.md each answer "does it work NOW". Run once they
prove correctness; run for eight hours they prove something the single run
cannot: that the device is the same device at hour eight as it was at minute
one. A pool that leaks one slot per thousand connections, a fragment
reassembly buffer that never quite drains, a driver counter that creeps -
none of those are visible in a green ten-minute run, and all of them are
visible as a TREND across thirty of them.

So this harness is built around three things a pass/fail runner does not do:

  * It keeps every measurement, not just the verdict. A run that passes with
    18.9 Mbit/s upload and one that passes with 12.1 are both "PASS", and the
    difference between them is the entire point of a soak.
  * It attributes failures to a TEST, not to a suite. `raw` failing twice in
    thirty cycles is nearly useless; `raw/isn-predict` failing twice and
    `raw/syn-flood-silent` never failing is a lead.
  * It compares the first half of the run against the second. Absolute
    numbers on this board drift between sessions (see docs/WORKFLOW.md); a
    drift WITHIN one run, against the same firmware on the same link, does
    not have that excuse.

WHAT IT REFUSES TO DO

Count a skip as a pass. Every suite here already treats a SKIP as coverage
lost, and so does this: a soak that quietly stops exercising the raw-packet
tests after the helper is uninstalled would report thirty clean cycles.

Treat silence as health. If the metrics port stops answering, that is a
failure of the cycle, not an empty diff that reads as "nothing moved".

Blame the device for its own boot. The loop waits for the admin port before
each cycle, and a device that comes back within the grace period is late, not
dead.

OUTPUT

Everything lands in `build/soak/<timestamp>/`:

    config.json          what was run, against what, with which firmware
    results.jsonl        one record per suite run and per cycle - the raw data
    summary.txt          regenerated after every cycle; this is what to tail
    stats.json           the same statistics, machine readable
    cycle001/<suite>.log the full output of every suite run
    cycle001/faults.jsonl what each injected fault moved (net_faults.py --deltas)

No network's name or passphrase gets into any of them: on a radio board the run
needs `--wifi-credentials FILE` to know which words to leave out (redact.py).

`--report <dir>` recomputes the whole report from `results.jsonl`, so a run
that is still going (or one that was killed) can be analysed at any time from
another terminal.
"""

from __future__ import annotations
from devlib import admin as _admin
from devlib import ADMIN_PORT
import functools

import argparse
import contextlib
import io
import json
import os
import pathlib
import re
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from unittest import mock
from typing import Callable

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))

import device_log        # noqa: E402  - sibling script, not a package
import fault_excuses     # noqa: E402
import net_metrics       # noqa: E402
import net_portal        # noqa: E402
import net_limits        # noqa: E402
import net_soak          # noqa: E402
import redact            # noqa: E402
import weather           # noqa: E402
import wifi_settings     # noqa: E402

# The admin port lives in devlib: this file used to carry its own copy of
# `admin()`, and the eight copies had drifted apart in ways that mattered.
# See devlib.py.


# This suite's own timeout, kept because it is not arbitrary - see devlib.
admin = functools.partial(_admin, timeout=6.0)
RAW_HELPER = pathlib.Path("/usr/local/libexec/kvasir-rawsock")

# The counters that mean MALFUNCTION rather than bounded recovery. Same list
# as soak_runner.sh: these are the ones that must not move at all; what else
# moves is the weather list's to judge. `stage_lost` (every driver): frames
# sendTo was told were taken, dropped from the staging ring at a chip restart or
# a lost link - a soak has neither. `chip_errors` and `sync_losses` (TC6): the chip
# reported an internal error, or had reset itself.
FAULT_COUNTERS = re.compile(
    r"^drv\.(cmd_q_stalls|rx_stalls|socket_reopens|forced_flushes|link_timeouts"
    r"|chain_stalls|tx_timeouts|tx_address_resets|rx_pointer_resets|stage_lost"
    r"|chip_errors|sync_losses)$")

_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _c(code: str, s: str) -> str:
    return f"\033[{code}m{s}\033[0m" if _COLOR else s


def green(s): return _c("32", s)
def red(s): return _c("31", s)
def yellow(s): return _c("33", s)
def cyan(s): return _c("36", s)


def log(msg: str = "") -> None:
    print(msg, flush=True)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Talking to the device directly. Only three things are needed here: is it
# serving, what is it, and does it have fault injection compiled in.
# --------------------------------------------------------------------------
def await_device(host: str, seconds: float) -> bool:
    """Wait for the admin port to answer. True if it did."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if admin(host, "status", timeout=4.0):
            return True
        time.sleep(2.0)
    return False


def ask(host: str, command: str, timeout: float) -> str | None:
    """What the device answers at the start of a run, three times asked: suites that fall out here are missing in every
    cycle of the soak."""
    return next((said for said in (admin(host, command, timeout=timeout) for _ in range(3)) if said), None)


def device_identity(host: str) -> dict:
    """Whatever the device says about itself - build string, role, addresses.

    Recorded verbatim in config.json. A soak report that does not say which
    firmware produced it is an anecdote: the numbers here are only comparable
    against the same image, and the image is exactly the thing that changes
    between sessions.
    """
    out = {}
    for cmd in ("status", "version", "build"):
        text = ask(host, cmd, 8.0) if cmd == "status" else admin(host, cmd)
        if text:
            out[cmd] = _ANSI.sub("", text).strip()
    return out


def raw_available() -> bool:
    return (RAW_HELPER.exists() and os.access(RAW_HELPER, os.X_OK)) or os.geteuid() == 0


def default_iface(host: str) -> str | None:
    """The interface the device is on, from the route to it."""
    try:
        out = subprocess.run(["ip", "-4" if ":" not in host else "-6",
                              "route", "get", host],
                             capture_output=True, text=True, timeout=5).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return None
    return out[out.index("dev") + 1] if "dev" in out else None


# --------------------------------------------------------------------------
# The suite registry.
#
# Order is the one run_all.sh established and for the same reasons: `services`
# first because the things it checks fail silently, `raw` last because it
# injects floods and forged resets and any suite after it measures a device
# that has just been attacked.
# --------------------------------------------------------------------------
@dataclass
class Suite:
    name: str
    build: Callable[["Config"], list[str]]
    timeout: float                      # seconds; a hung suite must not eat the run
    needs_raw: bool = False
    needs_faults: bool = False
    # A suite that MAKES the malfunction counters move on purpose. Only the
    # fault-injection one does. It writes what each case moved, and the run is
    # judged by those: what the fault explains is excused, nothing else.
    injects_faults: bool = False
    # It reboots the board, and writes what that had counted until then (`--counters FILE`).
    reboots: bool = False
    # The images that have what the suite looks at (weather.backend_of); empty: all.
    backends: tuple[str, ...] = ()
    first_cycle_only: bool = False      # see `slaac` below
    default: bool = True
    note: str = ""


@dataclass
class Config:
    host: str
    iface: str | None
    quick: bool
    api: str
    soak_seconds: int
    speed_seconds: float


def _py(script: str, *args: str) -> list[str]:
    return [sys.executable, str(HERE / script), *args]


def _iface_args(cfg: Config) -> list[str]:
    return ["--iface", cfg.iface] if cfg.iface else []


SUITES: list[Suite] = [
    # First, as in run_all.sh: every suite after it measures through a bus and a
    # segment this one has vouched for.
    Suite("t1s", lambda c: _py("net_t1s.py", c.host, *(["--quick"] if c.quick else [])),
          timeout=600, backends=("t1s",),
          note="the 10BASE-T1S segment: PLCA, bus integrity, a lost coordinator"),

    Suite("services", lambda c: _py("net_services.py", c.host, *_iface_args(c),
                                    *(["--seconds", "8"] if c.quick else [])),
          timeout=420, reboots=True,
          note="mDNS, DNS, SNTP, PTP, slook - the ones that fail silently"),

    # Without `connect`, its own default: that case takes the board off this network.
    Suite("portal", lambda c: _py("net_portal.py", c.host),
          timeout=420, backends=("wifi",),
          note="the provisioning portal: a scan, the page, refused requests"),

    Suite("test", lambda c: _py("net_test.py", c.host, "-m", "all", "--api", c.api),
          timeout=1200,
          note="ping/ARP/TCP/UDP/multicast across both device APIs"),

    # The peaks are since the boot, and `services` boots the board: here they are
    # what ordinary traffic needed, before the suites that use the pool and the
    # arena up on purpose.
    Suite("limits", lambda c: _py("net_limits.py", c.host),
          timeout=60, note="stack, pool and arena peaks against their headroom"),

    # Dedicated throughput samples, one per direction, longer than the sweep's
    # 3 s. `-m all` clamps --seconds to 3 to stay quick, which is fine for
    # correctness and too short to trend: a 3 s sample on this link carries
    # seconds of ramp-up. These three are the numbers the drift analysis is
    # built on, so they are measured on their own, unloaded, every cycle.
    Suite("speed-upload", lambda c: _py("net_test.py", c.host, "-t", "-m", "upload",
                                        "--seconds", f"{c.speed_seconds:g}"),
          timeout=180, note="device RX ceiling"),
    Suite("speed-download", lambda c: _py("net_test.py", c.host, "-t", "-m", "download",
                                          "--seconds", f"{c.speed_seconds:g}"),
          timeout=180, note="device TX ceiling"),
    Suite("speed-echo", lambda c: _py("net_test.py", c.host, "-t", "-m", "echo",
                                      "--seconds", f"{c.speed_seconds:g}"),
          timeout=180, note="round-trip ceiling"),

    Suite("robustness", lambda c: _py("net_robustness.py", c.host, "--api", c.api,
                                      *(["--quick"] if c.quick else [])),
          timeout=1500, note="abuse, then a recovery check after each"),

    Suite("ipv6", lambda c: _py("net_ipv6.py", c.host), timeout=420),

    Suite("scenarios", lambda c: _py("net_scenarios.py", c.host, *_iface_args(c)),
          timeout=1800,
          note="the shapes real traffic takes; lossy-link needs the netem helper"),

    # The stack alone, twice more a cycle: before `faults` reboots the board, and
    # at the cycle's end. A stack that grows with the hours, or in one rare
    # path, is a soak's to find.
    Suite("stack-load", lambda c: _py("net_limits.py", c.host, "--stack-only"),
          timeout=60, note="stack headroom after services .. scenarios"),

    Suite("faults", lambda c: _py("net_faults.py", c.host),
          timeout=1800, needs_faults=True, injects_faults=True,
          note="driver fault injection - not compiled into every image"),

    Suite("dhcp", lambda c: _py("net_dhcp_server.py", c.host, *_iface_args(c)),
          timeout=900, needs_raw=True, note="the device's own DHCP servers"),

    # SLAAC's DAD probe can only be observed once per boot: the stack does not
    # re-read a router advertisement once it holds a global address, so from
    # cycle two onwards `slaac-dad` SKIPs and the suite goes red for a reason
    # that is not a defect. It runs in the first cycle - where it is a real
    # check on the freshly booted device - and is then retired for the run.
    # `--slaac-every-cycle` overrides this for a soak against a device that is
    # being power-cycled.
    Suite("slaac", lambda c: _py("net_slaac_ra.py", c.host, *_iface_args(c)),
          timeout=900, needs_raw=True, first_cycle_only=True,
          note="one-shot per boot: DAD cannot be observed twice"),

    Suite("mixed", lambda c: _py("net_soak.py", c.host, "--seconds", str(c.soak_seconds)),
          timeout=0, note="sustained mixed load with latency percentiles"),

    Suite("raw", lambda c: _py("net_rawtest.py", c.host),
          timeout=1800, needs_raw=True,
          note="injected packets and the security attacks - the last that loads the board"),

    Suite("stack-end", lambda c: _py("net_limits.py", c.host, "--stack-only"),
          timeout=60, note="stack headroom after faults' reboot .. raw"),
]

# run_all.sh's suites that no soak runs, and why.
NOT_IN_A_SOAK = {"wifi": "switch, ap and dhcp-client: they take this PC's WiFi off its network or the board off the "
                         "PC's, and a teardown that fails strands every suite after it"}

SUITES_BY_NAME = {s.name: s for s in SUITES}


# --------------------------------------------------------------------------
# Reading what a suite said.
#
# Every suite in this repo ends the same way - a `[PASS] name detail` line per
# test and a `--> N/M passed` tally - so one parser serves all of them. The
# alternative, importing each suite and calling it in-process, would couple
# this harness to twelve internal APIs and would lose the property that makes
# it trustworthy: a suite runs here exactly as it runs by hand.
# --------------------------------------------------------------------------
VERDICT_RE = re.compile(r"^\s*\[(PASS|FAIL|SKIP)\]\s+(\S+)\s*(.*)$")
TALLY_RE = re.compile(r"-->\s+(\d+)/(\d+)\s+passed")
MBIT_RE = re.compile(r"([\d.]+)\s*Mbit/s")
LOSS_RE = re.compile(r"loss\s+([\d.]+)\s*%")
FREE_RE = re.compile(r"([\d.]+)% free")
AGGREGATE_RE = re.compile(r"aggregate throughput:.*?\(([\d.]+)\s*Mbit/s\)")
SOAK_PCT_RE = re.compile(
    r"latency p50/p95/p99\s+([\d.]+)\s*/\s*([\d.]+)\s*/\s*([\d.]+)")
SOAK_MAX_RE = re.compile(r"latency max\s+([\d.]+)")
SOAK_ERR_RE = re.compile(r"connection errors\s+(\d+)")
SOAK_BULK_RE = re.compile(r"TCP bulk\s+([\d.]+)\s*MB")
SOAK_ACCEPT_RE = re.compile(r"new connections\s+(\d+)/(\d+)")


def parse_output(suite: str, text: str) -> dict:
    """Verdicts and measurements out of one suite's output.

    Measurements are keyed `<suite>/<test>.<what>` so they stay comparable
    across cycles and never collide between suites.
    """
    clean = _ANSI.sub("", text)
    tests: list[dict] = []
    metrics: dict[str, float] = {}
    aggregate: float | None = None

    for line in clean.splitlines():
        m = VERDICT_RE.match(line)
        if m:
            verdict, name, detail = m.group(1), m.group(2), m.group(3).strip()
            tests.append({"name": name, "verdict": verdict, "detail": detail})
            speed = MBIT_RE.search(detail)
            if speed:
                metrics[f"{suite}/{name}.mbit"] = float(speed.group(1))
            loss = LOSS_RE.search(detail)
            if loss:
                metrics[f"{suite}/{name}.loss_pct"] = float(loss.group(1))
            free = FREE_RE.search(detail)
            if free:
                metrics[f"{suite}/{name}.free_pct"] = float(free.group(1))
            continue
        agg = AGGREGATE_RE.search(line)
        if agg:
            aggregate = float(agg.group(1))

    # Single-mode runs (the speed-* suites) print no summary block, so the
    # `aggregate throughput` line IS the measurement. A multi-mode run prints
    # one per mode, and taking the last of those would file whichever mode
    # happened to run last under the suite's own name - a `test.mbit` series
    # that silently means "download" and would keep its name if the mode order
    # ever changed. So it is only used when the summary gave nothing.
    if aggregate is not None and not any(k.endswith(".mbit") for k in metrics):
        metrics[f"{suite}.mbit"] = aggregate

    pct = SOAK_PCT_RE.search(clean)
    if pct:
        metrics[f"{suite}.lat_p50_ms"] = float(pct.group(1))
        metrics[f"{suite}.lat_p95_ms"] = float(pct.group(2))
        metrics[f"{suite}.lat_p99_ms"] = float(pct.group(3))
    for regex, key in ((SOAK_MAX_RE, "lat_max_ms"),
                       (SOAK_ERR_RE, "conn_errors"),
                       (SOAK_BULK_RE, "tcp_bulk_mb")):
        m = regex.search(clean)
        if m:
            metrics[f"{suite}.{key}"] = float(m.group(1))
    acc = SOAK_ACCEPT_RE.search(clean)
    if acc and int(acc.group(2)):
        metrics[f"{suite}.accept_pct"] = 100.0 * \
            int(acc.group(1)) / int(acc.group(2))

    tally = None
    for m in TALLY_RE.finditer(clean):
        tally = {"passed": int(m.group(1)), "total": int(m.group(2))}
    return {"tests": tests, "metrics": metrics, "tally": tally}


# --------------------------------------------------------------------------
# Statistics.
# --------------------------------------------------------------------------
@functools.cache
def _weather_list() -> tuple:
    return tuple(weather.load())


def failing_counters(rec: dict, entries=None, today=None) -> dict:
    """Malfunction counters that moved during one suite run and should not have: every watched counter (weather.py -
    a `net.` or `drv.` name that says drop or repair) that went up and that the weather list (known/weather.txt) does
    not cover for the run's backend and suite, or covers with a smaller bound - {name: delta}.

    The fault-injection suite is judged case by case (`fault_cases`: what each injected fault moved, and what counted
    since the reboot that ends it). What the fault explains is excused (fault_excuses.py), the rest is as much a
    malfunction there as anywhere: {"name (fault case)": delta}. Its whole run's difference says nothing - the
    reboot sets every counter back.

    Empty for a run whose counters could not be read, or a fault run without its cases - both are reported
    separately (`faults_unjudged`) rather than dressed up as a clean window. A run without a
    backend (a record from before the weather list) is judged as `unknown`:
    only an entry for every board covers it.
    """
    known = _weather_list() if entries is None else entries
    backend = rec.get("backend") or "unknown"
    if rec.get("injects_faults"):
        cases = rec.get("fault_cases") or []
        deltas = {(c["case"], name): delta for c in cases for name,
                  delta in c["delta"].items()}
        bad = {f"{name} (fault {case})": deltas[case, name]
               for case, name in weather.judge_faults(known, backend, cases, today)}
        # A bus error no case has (outside them, or a run without its cases) is one all the same.
        whole = rec.get("counters", {})
        return bad | {name: whole[name] for name in weather.bus_errors(whole)
                      if not any(said.startswith(f"{name} ") for said in bad)}
    if not rec.get("counters_read", True):
        return {}
    # Only a counter that went UP (weather.judge). Of a run the board restarted in, what counted since (weather.moved);
    # a record from before that has the difference of two boots, negative for most.
    counters = rec.get("counters", {})
    return {name: counters[name] for name in weather.judge(known, backend, rec.get("suite", ""), counters, today,
                                                           seconds=rec.get("seconds"))}


def movement(rec: dict, name: str, delta: int) -> str:
    """What a line says of a counter that moved in a run: by how much, and of one that never moves on a healthy board
    (weather.NEVER) what it stood at before and after."""
    values = (rec.get("bus_errors") or {}).get(name.partition(" ")[0])
    if not values:
        return f"{name} {delta:+d}"
    old, new = values
    return f"{name} {delta:+d} ({old} -> {new}{', restarted in between' if rec.get('restarted') or new < old else ''})"


def faults_unjudged(rec: dict) -> bool:
    """A fault run whose cases' counters are not there: killed before it wrote them, never asked to, or none that
    could be compared."""
    return bool(rec.get("injects_faults")) and not rec.get("fault_cases")


RECEIVED = "net.frames_received"    # only ever grows: a fall is a restart


def _json(path: pathlib.Path) -> dict:
    """What a suite wrote, {} when it did not."""
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def read_fault_cases(path: pathlib.Path, before: dict, after: dict, seconds: float) -> list[dict] | None:
    """What net_faults.py --deltas wrote, and - its last case reboots the board - what counted since that boot as one
    more case, at most the whole suite's `seconds` long. A case the board restarted in is left out: its differences are
    of two boots (the suite skips it)."""
    try:
        cases = [json.loads(line)
                 for line in path.read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        return None
    cases = [c for c in cases if c["delta"].get(RECEIVED, 0) >= 0]
    if not cases:
        return None     # what counted since the reboot alone is no account of the faults
    if before and after and after.get(RECEIVED, 0) < before.get(RECEIVED, 0):
        cases.append({"case": fault_excuses.REBOOT, "arm": "",
                     "counter": "", "delta": after, "seconds": seconds})
    return cases


# run_all.sh's convention, and every suite script's: exit status 3 says "could not run whole here" - a case
# skipped because the image has no such thing (the radio's build has no DHCP server to switch, the CYW43 driver
# no staging ring to overflow). Coverage lost, and not a failure of the firmware.
INCOMPLETE_RC = 3
# How long behind a suite's end its counters are read.
LEFT_BEHIND_SECONDS = 2.0


def is_incomplete(rec: dict) -> bool:
    return bool(rec.get("incomplete", rec.get("rc") == INCOMPLETE_RC and not rec.get("timed_out")))


def is_failed(rec: dict) -> bool:
    return not rec.get("ok") and not is_incomplete(rec)


def unanswered(cycle: dict) -> bool:
    """A cycle that ran no suite: the board did not answer when it began."""
    return cycle.get("reason") == "device unreachable"


def is_whole(cycle: dict) -> bool:
    """A cycle that ran every suite of the plan: the board answered, and no stop came in between."""
    return not unanswered(cycle) and not cycle.get("cut")


def fallen(stats: dict) -> list[str]:
    """The throughputs whose second half is well below the first."""
    return [k for k, d in stats["metrics"].items()
            if k.endswith(".mbit") and d.get("n", 0) >= DRIFT_MIN_SAMPLES and d.get("drift_pct", 0) <= -15.0]


# A trend needs samples: "the second half against the first" of two cycles is one number against another, and on
# a radio link that is weather. Three a half, so that each median has something to be the median of.
DRIFT_MIN_SAMPLES = 6


def percentile(values: list[float], p: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    idx = min(len(ordered) - 1,
              max(0, int(round(p / 100.0 * (len(ordered) - 1)))))
    return ordered[idx]


def describe(values: list[float]) -> dict:
    """The shape of a measurement, not just its average.

    A mean alone hides exactly the failure a soak is looking for: a run that
    is fine for six hours and halves for the last two has a respectable mean
    and an obvious p05. `drift_pct` is the second half against the first,
    which is the only comparison in this file that is immune to the
    session-to-session baseline drift this board has.
    """
    if not values:
        return {}
    half = len(values) // 2
    first, second = values[:half], values[half:]
    out = {
        "n": len(values),
        "min": min(values),
        "p05": percentile(values, 5),
        "median": statistics.median(values),
        "mean": statistics.fmean(values),
        "p95": percentile(values, 95),
        "max": max(values),
        "stdev": statistics.stdev(values) if len(values) > 1 else 0.0,
    }
    if half and first and second:
        a, b = statistics.median(first), statistics.median(second)
        out["first_half"] = a
        out["second_half"] = b
        out["drift_pct"] = ((b - a) / a * 100.0) if a else 0.0
    return out


def compute_stats(records: list[dict]) -> dict:
    runs = [r for r in records if r["kind"] == "run"]
    cycles = [r for r in records if r["kind"] == "cycle"]
    events = [r for r in records if r["kind"] == "event"]

    per_suite: dict[str, dict] = {}
    for r in runs:
        s = per_suite.setdefault(r["suite"], {
            "runs": 0, "ok": 0, "failed": 0, "incomplete": 0, "timeouts": 0,
            "durations": [], "fail_cycles": [], "skipped_tests": 0})
        s["runs"] += 1
        s["durations"].append(r["duration"])
        if r.get("timed_out"):
            s["timeouts"] += 1
        if r["ok"]:
            s["ok"] += 1
        elif is_incomplete(r):
            s["incomplete"] += 1
        else:
            s["failed"] += 1
            s["fail_cycles"].append(r["cycle"])
        s["skipped_tests"] += sum(1 for t in r.get("tests", [])
                                  if t["verdict"] == "SKIP")
    for s in per_suite.values():
        s["pass_pct"] = 100.0 * s["ok"] / s["runs"] if s["runs"] else 0.0
        s["median_seconds"] = statistics.median(
            s["durations"]) if s["durations"] else 0.0
        s["total_seconds"] = sum(s["durations"])
        del s["durations"]

    # Per-test tallies. This is the table that turns "raw failed twice" into
    # "raw/isn-predict failed twice", which is the difference between a number
    # and a lead.
    per_test: dict[str, dict] = {}
    for r in runs:
        for t in r.get("tests", []):
            key = f"{r['suite']}/{t['name']}"
            e = per_test.setdefault(key, {
                "runs": 0, "pass": 0, "fail": 0, "skip": 0,
                "fail_cycles": [], "last_failure": None})
            e["runs"] += 1
            if t["verdict"] == "PASS":
                e["pass"] += 1
            elif t["verdict"] == "SKIP":
                e["skip"] += 1
            else:
                e["fail"] += 1
                e["fail_cycles"].append(r["cycle"])
                e["last_failure"] = t["detail"][:200]

    # What is skipped in every run is the image's (it has no such thing). What is skipped in SOME runs and not in
    # others changed while the soak ran - a device that did not answer a precondition, a counter that was not
    # there once - and that is a finding the word "skip" would hide.
    sometimes_skipped = sorted(
        [name for name, s in per_suite.items() if 0 < s["incomplete"]
         < s["runs"] and s["ok"]]
        + [key for key, e in per_test.items() if 0 < e["skip"] < e["runs"]])

    series: dict[str, list[float]] = {}
    for r in runs:
        for key, value in r.get("metrics", {}).items():
            series.setdefault(key, []).append(value)
    metrics = {k: describe(v) for k, v in sorted(series.items())}

    counters: dict[str, int] = {}
    for c in cycles:
        for name, delta in c.get("counters", {}).items():
            counters[name] = counters.get(name, 0) + delta

    # Attributed to the suite that was running, and only where the movement
    # was not the point of the suite. See failing_counters().
    fault_events = []
    injected = []
    for r in runs:
        for name, delta in failing_counters(r).items():
            fault_events.append({"cycle": r["cycle"], "suite": r["suite"], "counter": name, "delta": delta,
                                 "line": movement(r, name, delta)})
        for case in r.get("fault_cases") or []:
            for name, delta in case["delta"].items():
                if FAULT_COUNTERS.match(name) and delta > 0:
                    injected.append(
                        {"cycle": r["cycle"], "case": case["case"], "counter": name, "delta": delta})
    unread = sum(1 for r in runs if not r.get("counters_read", True))

    silences = sorted((r for r in runs if r.get("silence", 0) >= 2.0),
                      key=lambda r: r["silence"], reverse=True)

    cycles_ok = sum(1 for c in cycles if c["ok"])
    started = min((r["t_start"] for r in runs), default=0.0)
    ended = max((r["t_start"] + r["duration"] for r in runs), default=0.0)

    return {
        "generated": now_iso(),
        "wall_seconds": ended - started,
        "cycles": len(cycles),
        "cycles_ok": cycles_ok,
        "cycles_unanswered": sum(1 for c in cycles if unanswered(c)),
        "suite_runs": len(runs),
        "suite_failures": sum(1 for r in runs if is_failed(r)),
        "suite_incomplete": sum(1 for r in runs if is_incomplete(r)),
        "sometimes_skipped": sometimes_skipped,
        "per_suite": per_suite,
        "per_test": per_test,
        "metrics": metrics,
        "counter_totals": counters,
        "fault_events": fault_events,
        "injected_counter_events": injected,
        "counter_windows_unread": unread,
        "fault_runs_unjudged": sum(1 for r in runs if faults_unjudged(r)),
        "silences": [{"cycle": r["cycle"], "suite": r["suite"], "seconds": r["silence"]}
                     for r in silences[:10]],
        "events": events,
    }


def why_it_fails(stats: dict) -> list[str]:
    """The reasons of the verdict; none is a pass."""
    reasons = []
    if stats.get("cycles_unanswered"):
        reasons.append(
            f"the board did not answer in {stats['cycles_unanswered']} cycle(s)")
    if stats["suite_failures"]:
        reasons.append(f"{stats['suite_failures']} suite run(s) failed")
    if stats["fault_events"]:
        reasons.append(
            f"{len(stats['fault_events'])} malfunction counter movement(s)")
    if fallen(stats):
        reasons.append(
            f"throughput fell over the run: {', '.join(fallen(stats))}")
    if stats.get("sometimes_skipped"):
        reasons.append(
            f"skipped in some runs and not in others: {', '.join(stats['sometimes_skipped'])}")
    if not stats["cycles"]:
        reasons.append("no cycle completed")
    return reasons


def _fmt_hms(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m{seconds % 60:02d}s"


def render_report(stats: dict, colour: bool = True) -> str:
    """The whole run in one page of text."""
    def g(s): return green(s) if colour else s
    def r(s): return red(s) if colour else s
    def y(s): return yellow(s) if colour else s

    out: list[str] = []
    out.append("=" * 78)
    out.append(
        f"SOAK REPORT   {stats['generated']}   wall {_fmt_hms(stats['wall_seconds'])}")
    out.append("=" * 78)
    out.append(
        f"  cycles           {stats['cycles_ok']}/{stats['cycles']} clean")
    incomplete = stats.get("suite_incomplete", 0)
    out.append(f"  suite runs       {stats['suite_runs'] - stats['suite_failures'] - incomplete}"
               f"/{stats['suite_runs']} passed"
               + (y(f", {incomplete} could not run whole on this image") if incomplete else ""))

    out.append("")
    out.append(
        "  suite            runs   pass   fail   skip  timeout   pass%   median   total")
    out.append("  " + "-" * 74)
    for name, s in sorted(stats["per_suite"].items(),
                          key=lambda kv: (-kv[1]["failed"], -kv[1].get("incomplete", 0), kv[0])):
        tag = g if s["failed"] == 0 else r
        failed = tag("{:>6}".format(s["failed"]))
        skipped = (y if s.get("incomplete") else g)(
            "{:>6}".format(s.get("incomplete", 0)))
        out.append(f"  {name:<15} {s['runs']:>5} {s['ok']:>6} {failed} {skipped} "
                   f"{s['timeouts']:>8}  {s['pass_pct']:>6.1f}  "
                   f"{s['median_seconds']:>7.0f}s {_fmt_hms(s['total_seconds']):>8}")

    flaky = {k: v for k,
             v in stats["per_test"].items() if v["fail"] or v["skip"]}
    out.append("")
    if flaky:
        out.append(
            "  TESTS THAT DID NOT ALWAYS PASS (a skip is coverage lost, not a pass)")
        out.append("  " + "-" * 74)
        for key, v in sorted(flaky.items(), key=lambda kv: (-kv[1]["fail"], -kv[1]["skip"])):
            state = r(f"{v['fail']} fail") if v["fail"] else y(
                f"{v['skip']} skip")
            out.append(f"  {key:<38} {state} of {v['runs']} runs"
                       + (f"  cycles {v['fail_cycles'][:8]}" if v["fail_cycles"] else ""))
            if v["last_failure"]:
                out.append(f"      last: {v['last_failure']}")
    else:
        out.append(g("  every test passed in every cycle"))

    speed_keys = [k for k in stats["metrics"] if k.endswith(".mbit")]
    other_keys = [k for k in stats["metrics"] if not k.endswith(".mbit")]
    for title, keys in (("THROUGHPUT (Mbit/s)", speed_keys),
                        ("OTHER MEASUREMENTS", other_keys)):
        if not keys:
            continue
        out.append("")
        out.append(f"  {title}")
        out.append("  " + "-" * 74)
        out.append(f"  {'metric':<34} {'n':>3} {'min':>8} {'p05':>8} {'median':>8}"
                   f" {'p95':>8} {'max':>8}  drift")
        for key in keys:
            d = stats["metrics"][key]
            drift = d.get("drift_pct")
            if drift is None:
                drift_s = "     -"
            elif abs(drift) >= 15.0:
                drift_s = (r if drift < 0 else y)(f"{drift:+6.1f}%")
            else:
                drift_s = f"{drift:+6.1f}%"
            out.append(f"  {key:<34} {d['n']:>3} {d['min']:>8.2f} {d['p05']:>8.2f}"
                       f" {d['median']:>8.2f} {d['p95']:>8.2f} {d['max']:>8.2f}  {drift_s}")
        out.append("  (drift = median of the second half against the first)")

    if stats["fault_events"]:
        out.append("")
        out.append(r("  MALFUNCTION COUNTERS MOVED"))
        out.append("  " + "-" * 74)
        for e in stats["fault_events"]:
            out.append(f"  cycle {e['cycle']:>3}  {e.get('suite', '?'):<15} "
                       f"{e['line']}")
    if stats.get("injected_counter_events"):
        out.append("")
        out.append("  (the same counters moved inside the fault-injection suite "
                   f"{len(stats['injected_counter_events'])} time(s): what an injected fault "
                   "explains is not counted against the run, anything beyond it is listed above)")
    if stats.get("fault_runs_unjudged"):
        out.append("")
        out.append(y(f"  {stats['fault_runs_unjudged']} fault-injection run(s) left no counters per case "
                     "- what else moved in them was not judged"))
    if stats.get("counter_windows_unread"):
        out.append("")
        out.append(y(f"  {stats['counter_windows_unread']} suite run(s) had no readable "
                     "counter snapshot - those windows were not checked"))
    counters = {k: v for k, v in stats["counter_totals"].items()
                if v and not FAULT_COUNTERS.match(k) and k.startswith("drv.")}
    if counters:
        out.append("")
        out.append("  DRIVER COUNTERS OVER THE WHOLE RUN (recorded, not judged)")
        out.append("  " + "-" * 74)
        for k, v in sorted(counters.items(), key=lambda kv: -abs(kv[1])):
            out.append(f"  {k:<40} {v:+d}")

    if stats["silences"]:
        out.append("")
        out.append("  LONGEST DEVICE SILENCES (heartbeat is every 500 ms)")
        out.append("  " + "-" * 74)
        for s in stats["silences"]:
            tag = r if s["seconds"] >= 5 else y
            out.append(f"  cycle {s['cycle']:>3}  {s['suite']:<15} "
                       + tag(f"{s['seconds']:.1f}s silent"))

    if stats["events"]:
        out.append("")
        out.append("  EVENTS")
        out.append("  " + "-" * 74)
        for e in stats["events"][-20:]:
            out.append(f"  cycle {e.get('cycle', 0):>3}  {e['what']}")

    out.append("")
    reasons = why_it_fails(stats)
    if reasons:
        out.append(r("  VERDICT: FAIL - ") + "; ".join(reasons))
    else:
        out.append(g("  VERDICT: PASS - stable across "
                     f"{stats['cycles']} cycles / {_fmt_hms(stats['wall_seconds'])}"))
    out.append("=" * 78)
    return "\n".join(out)


# --------------------------------------------------------------------------
# The loop.
# --------------------------------------------------------------------------
class Soak:
    def __init__(self, args, cfg: Config, plan: list[Suite], outdir: pathlib.Path, redactor: redact.Redactor):
        self.redactor = redactor
        self.args = args
        self.cfg = cfg
        self.plan = plan
        self.outdir = outdir
        self.records: list[dict] = []
        self.jsonl = (outdir / "results.jsonl").open("a", buffering=1)
        self.stop = False
        self.child: subprocess.Popen | None = None
        # A stale rttlog with no printer attached makes every settle() wait out
        # its full timeout, which over a hundred suite runs is an hour of the
        # soak spent watching a file that will never grow. Decided once, here.
        self.device_log_live = self._device_log_live()
        # of the time between two readings of the counters, and the wait before the second; the self-test has its own
        self.clock, self.sleep = time.monotonic, time.sleep
        self.unwritten = 0      # suites in a row whose log nobody wrote
        # their last reading: what moves until the next run's first one is between two suites
        self.counters_last = {}
        # Which board's weather judges the counters (weather.py): set from the device's build line once it is read.
        self.backend = "unknown"

    def _device_log_live(self) -> bool:
        if self.args.no_device_log:
            return False
        path = device_log.newest_log()
        if path is None:
            log(yellow("device log: no rttlog found - suites run without it"))
            return False
        age = time.time() - path.stat().st_mtime
        if age > 120:
            log(yellow(f"device log: {path.name} last grew {age:.0f}s ago - "
                       "the printer is not attached, skipping log capture"))
            return False
        log(f"device log: attaching to {path.name}")
        return True

    def counters(self) -> dict:
        """The device's counter table, or {} if it could not be read."""
        try:
            return net_metrics.fetch(self.cfg.host)
        except OSError:
            return {}

    def learn_networks(self) -> None:
        """The networks a radio board heard are the neighbours': out of every log from here on."""
        if self.backend == "wifi":
            # None from a board that does not answer just now (a roam): the next suite asks again.
            self.redactor.learn(net_portal.scan_table(self.cfg.host)[0] or [])

    def record(self, rec: dict) -> None:
        self.records.append(rec)
        self.jsonl.write(json.dumps(rec) + "\n")

    def request_stop(self, *_) -> None:
        # Second interrupt kills the child hard; the first lets the running
        # suite finish so its measurements are not thrown away.
        if self.stop and self.child and self.child.poll() is None:
            self.child.kill()
            return
        self.stop = True
        log(yellow("\nstopping after the current suite - interrupt again to kill it"))

    def run_suite(self, suite: Suite, cycle: int, cycle_dir: pathlib.Path) -> dict:
        argv = suite.build(self.cfg)
        logfile = cycle_dir / f"{suite.name}.log"
        cases = cycle_dir / f"{suite.name}.jsonl"
        if suite.injects_faults:
            argv += ["--deltas", str(cases)]
        at_reboot = cycle_dir / f"{suite.name}.counters.json"
        if suite.reboots:
            argv += ["--counters", str(at_reboot)]
        timeout = suite.timeout or (self.cfg.soak_seconds + 180)
        started = time.time()
        counters_before, began = self.counters(), self.clock()
        capture = device_log.Capture(
            f"soak-c{cycle}-{suite.name}") if self.device_log_live else None

        timed_out = False
        with contextlib.ExitStack() as stack:
            fh = stack.enter_context(logfile.open("w"))
            if capture is not None:
                stack.enter_context(capture)
            fh.write(self.redactor(f"$ {' '.join(argv)}") + "\n\n")
            fh.flush()
            child = None
            copying = None
            try:
                child = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         cwd=str(REPO))
                self.child = child
                # Never raw into the file (redact.py). A thread, so that the timeout stays the child's.
                copying = threading.Thread(target=redact.copy, args=(
                    child.stdout, fh, self.redactor), daemon=True)
                copying.start()
                rc = child.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                if child is not None:
                    child.kill()
                    child.wait()
                rc = -9
            except OSError as e:
                rc = -1
                fh.write(f"\n[soak] could not run: {e}\n")
            finally:
                self.child = None
                if copying is not None:
                    # A grandchild that outlives a killed suite can hold the pipe open: what is there is there.
                    copying.join(timeout=10.0)
            if timed_out:
                fh.write(f"\n[soak] killed after {timeout:.0f}s timeout\n")
        duration = time.time() - started
        self.learn_networks()

        # The device's own account of the same seconds: a suite that passed while
        # the device said nothing for fifteen seconds is the failure that only
        # shows up in hindsight.
        silence = 0.0
        if capture is not None:
            with contextlib.suppress(OSError):
                silence = capture.silent_for()
            # Of a printer that died the file never grows again, and every
            # suite of every remaining cycle would wait 20 s for it. Three in a
            # row is not a device that hung once.
            self.unwritten = 0 if capture.window.written else self.unwritten + 1
            if self.unwritten == 3:
                self.device_log_live = False
                log(yellow("  device log: nothing was written to it during three suites "
                           "- dropping log capture for the rest of the run"))

        # Counters attributed to THIS suite rather than to the cycle.
        #
        # The cycle-wide version of this check fails every cycle that runs
        # `faults`, because fault injection passes by making cmd_q_stalls,
        # rx_stalls and forced_flushes move - that is what it injects and what
        # it asserts recovery from. Judged per suite - and inside the fault
        # suite per case - the same movement is expected where it was injected
        # and a malfunction anywhere else.
        # Read a moment behind the suite's end, so that what it leaves behind (a SYN-ACK repeated a second later) is
        # still its own.
        self.sleep(LEFT_BEHIND_SECONDS)
        counters_after = self.counters()
        seconds = round(self.clock() - began, 1)
        counters, restarted = weather.moved(counters_before, counters_after)
        counters_read = bool(counters_before and counters_after)
        # A bus error between two suites is no suite's traffic, and one all the same: the run behind it has it.
        since = self.counters_last or counters_before
        for name, count in weather.moved(since, counters_before)[0].items():
            if weather.NEVER.match(name):
                counters[name] = counters.get(name, 0) + count
        self.counters_last = counters_after or self.counters_last
        if suite.reboots and restarted:
            # Since its reboot is seconds of this suite; all its checks are what it wrote before it.
            until = _json(at_reboot)
            counters_read = counters_read and bool(until)
            for name, count in weather.moved(counters_before, until)[0].items():
                counters[name] = counters.get(name, 0) + count

        text = logfile.read_text(errors="replace")
        parsed = parse_output(suite.name, text)
        failed_tests = [t["name"]
                        for t in parsed["tests"] if t["verdict"] == "FAIL"]
        skipped_tests = [t["name"]
                         for t in parsed["tests"] if t["verdict"] == "SKIP"]

        rec = {
            "kind": "run", "cycle": cycle, "suite": suite.name,
            "when": now_iso(), "t_start": started, "duration": duration,
            "rc": rc, "ok": rc == 0, "timed_out": timed_out,
            "incomplete": rc == INCOMPLETE_RC and not timed_out,
            "tally": parsed["tally"], "tests": parsed["tests"],
            "metrics": parsed["metrics"], "silence": silence,
            "counters": counters,
            # the counters are those since the last boot (services: and until it)
            "restarted": restarted,
            "bus_errors": weather.old_and_new(since, counters_after),
            "seconds": seconds,       # between the two readings of the counters
            "counters_read": counters_read,
            "injects_faults": suite.injects_faults,
            "backend": self.backend,
            **({"fault_cases": read_fault_cases(cases, counters_before, counters_after, seconds)}
               if suite.injects_faults else {}),
            "log": str(logfile.relative_to(self.outdir)),
        }
        self.record(rec)

        tally = parsed["tally"]
        counts = f"{tally['passed']}/{tally['total']}" if tally else (
            "ok" if rc == 0 else "-")

        def short(key: str) -> str:
            # `test/echo/nocopy.mbit` -> `echo/nocopy`: the suite name is
            # already on the line, and the API half of the name is the half
            # that distinguishes one number from the next.
            stem = key.rsplit(".", 1)[0]
            prefix = f"{suite.name}/"
            return stem[len(prefix):] if stem.startswith(prefix) else stem

        speeds = " ".join(f"{short(k)}={v:.1f}" for k, v in parsed["metrics"].items()
                          if k.endswith(".mbit"))
        head = (green("  [pass]") if rc == 0
                else yellow("  [skip]") if is_incomplete(rec) else red("  [FAIL]"))
        extra = ""
        if timed_out:
            extra += red(f" TIMEOUT after {timeout:.0f}s")
        if failed_tests:
            extra += red(f" failed: {','.join(failed_tests[:4])}")
        if skipped_tests:
            extra += yellow(f" skipped: {','.join(skipped_tests[:4])}")
        if silence >= 2.0:
            extra += yellow(f" silent {silence:.1f}s")
        log(f"{head} {suite.name:<15} {counts:>7}  {duration:6.0f}s  "
            f"{cyan(speeds) if speeds else ''}{extra}")
        return rec

    def run(self) -> int:
        args, cfg = self.args, self.cfg
        deadline = time.time() + args.seconds if args.seconds else None
        cycle = 0
        while not self.stop:
            if deadline and time.time() >= deadline:
                break
            if args.cycles and cycle >= args.cycles:
                break
            cycle += 1
            cycle_dir = self.outdir / f"cycle{cycle:03d}"
            cycle_dir.mkdir(exist_ok=True)
            remaining = f", {_fmt_hms(deadline - time.time())} left" if deadline else ""
            log("")
            log(cyan(f"=== cycle {cycle}  {now_iso()}{remaining} ==="))

            if not await_device(cfg.host, args.boot_grace):
                self.record({"kind": "event", "cycle": cycle, "when": now_iso(),
                             "what": f"device did not answer the admin port within "
                                     f"{args.boot_grace:.0f}s"})
                log(red(
                    f"  cycle {cycle} device unreachable - waited {args.boot_grace:.0f}s"))
                self.record({"kind": "cycle", "cycle": cycle, "when": now_iso(),
                             "ok": False, "duration": 0.0, "counters": {},
                             "reason": "device unreachable"})
                self.write_report()
                if args.stop_on_fail:
                    return 1
                time.sleep(30)
                continue

            # The baseline for this cycle's counter diff. A MISSING baseline is
            # not a zero baseline: subtracting {} from the end-of-cycle table
            # turns every absolute counter into a delta, which reports a
            # malfunction that did not happen and buries the cycles that did.
            # So a failed snapshot disables the comparison and is itself the
            # first failure of the cycle.
            try:
                before = net_metrics.fetch(cfg.host)
            except OSError:
                before = {}

            cycle_started = time.time()
            cut = False
            wrong = []
            if not before:
                wrong.append("counters unreadable at its start")
                self.record({"kind": "event", "cycle": cycle, "when": now_iso(),
                             "what": "metrics unreadable at the start of the cycle "
                                     "- counters not compared"})
                log(red("  metrics unreadable at the start of the cycle "
                        "- counters not compared this cycle"))
            for suite in self.plan:
                if self.stop:
                    cut = True
                    break
                if suite.first_cycle_only and cycle > 1 and not args.slaac_every_cycle:
                    continue
                rec = self.run_suite(suite, cycle, cycle_dir)
                bad = failing_counters(rec)
                for name, delta in bad.items():
                    log(red(f"      malfunction counter moved during {suite.name}: "
                            f"{movement(rec, name, delta)}"))
                if is_failed(rec) or bad:
                    wrong.append(suite.name + (" failed" if is_failed(rec) else "")
                                 + "".join(f", {movement(rec, name, delta)}" for name, delta in bad.items()))
                    if args.stop_on_fail:
                        self.write_report()
                        return 1
                if args.pause:
                    time.sleep(args.pause)

            # Counters across the cycle. An UNREADABLE snapshot is a failure:
            # an empty diff and a dead device look identical, and only one of
            # them is good news.
            counters: dict[str, int] = {}
            try:
                after = net_metrics.fetch(cfg.host)
            except OSError:
                after = {}
            if not after:
                wrong.append("counters unreadable at its end")
                self.record({"kind": "event", "cycle": cycle, "when": now_iso(),
                             "what": "metrics unreadable after the cycle"})
                log(red("  metrics unreadable after the cycle"))
            elif before:
                # Cycle totals are RECORDED, not judged: the judgement already happened
                # per suite above, where a movement can be attributed to the
                # thing that caused it.
                # A cycle with a suite that reboots the board has no totals: those since the last boot are here.
                counters, _ = weather.moved(before, after)

            self.record({"kind": "cycle", "cycle": cycle, "when": now_iso(),
                         "ok": not wrong, "cut": cut, "duration": time.time() - cycle_started,
                         "counters": counters})
            log(cycle_line(cycle, wrong, time.time() - cycle_started))
            self.write_report()

        self.write_report()
        stats = compute_stats(self.records)
        log("")
        log(render_report(stats))
        log(f"\nfull results: {self.outdir}")
        return 0 if stats["cycles_ok"] == stats["cycles"] and not why_it_fails(stats) else 1

    def write_report(self) -> None:
        """Rewrite summary.txt and stats.json after every cycle.

        The point of doing it here rather than at the end is that an eight-hour
        run is watched, not waited for: `tail -f summary.txt` shows the current
        state of the statistics without stopping anything, and a run that is
        killed at hour seven still has a complete report on disk.
        """
        stats = compute_stats(self.records)
        (self.outdir / "stats.json").write_text(json.dumps(stats, indent=1, default=str))
        (self.outdir / "summary.txt").write_text(render_report(stats, colour=False) + "\n")


# --------------------------------------------------------------------------
def cycle_line(cycle: int, wrong: list[str], seconds: float) -> str:
    """The last line of a cycle, with all that went wrong in it: the one soak_all.py passes on."""
    return (f"  cycle {cycle} " + (red(f"{len(wrong)} failure(s)") if wrong else green("clean"))
            + f" in {_fmt_hms(seconds)}" + (": " + "; ".join(wrong) if wrong else ""))


def build_plan(args, cfg: Config) -> list[Suite]:
    """Which suites will run, and why the others will not.

    Every exclusion is PRINTED. A soak silently running eight of twelve suites
    reports the same green as one running twelve, and the missing four are
    exactly the ones nobody notices.
    """
    wanted = [s.strip() for s in args.only.split(
        ",") if s.strip()] if args.only else None
    skipped = {s.strip() for s in args.skip.split(",") if s.strip()}
    unknown = [n for n in (wanted or []) + list(skipped)
               if n not in SUITES_BY_NAME]
    if unknown:
        log(red(f"unknown suite(s): {', '.join(unknown)}"))
        log(f"known: {', '.join(SUITES_BY_NAME)}")
        sys.exit(2)

    have_raw = raw_available()
    # Asked, not assumed: the wired traits compile fault injection in and the
    # radio's do not, so "not compiled in" is a property of the image under
    # test rather than a failure. A device that is not answering at all is
    # reported as such - it is about to be the run's first problem anyway.
    status = ask(cfg.host, "status", 4.0)
    backend = weather.backend_of(status)
    faults = status and ask(cfg.host, "fault", 8.0)

    plan = []
    for suite in SUITES:
        if wanted is not None and suite.name not in wanted:
            continue
        if suite.name in skipped:
            log(f"  skipping {suite.name} (--skip)")
            continue
        if suite.backends and backend not in suite.backends:
            log(f"  skipping {suite.name}: only the {'/'.join(suite.backends)} image has it "
                f"(this one: {backend or 'unknown'})")
            continue
        if suite.needs_raw and not have_raw:
            log(yellow(f"  skipping {suite.name}: no {RAW_HELPER} "
                       "- run 'sudo ./scripts/enable_raw_tests.sh' once"))
            continue
        if suite.needs_faults and (not faults or "not compiled in" in faults):
            log(yellow(f"  skipping {suite.name}: "
                       + ("fault injection is not compiled into this image" if faults
                          else "the device is not answering the admin port")))
            continue
        plan.append(suite)
    if backend in NOT_IN_A_SOAK:
        log(f"  not part of a soak - {NOT_IN_A_SOAK[backend]}")
    return plan


def self_test() -> int:
    """The statistics and the verdict against made-up runs: what fails a soak, and what only costs coverage."""
    failures = []

    def expect(what, got, wanted):
        if got != wanted:
            failures.append(f"{what}: {got!r}, expected {wanted!r}")

    def run(cycle, suite, rc=0, tests=(), metrics=None, counters=None, injects=False, backend="ch390", cases=None):
        return {"kind": "run", "cycle": cycle, "suite": suite, "when": "x", "t_start": 100.0 * cycle,
                "duration": 10.0, "rc": rc, "ok": rc == 0, "timed_out": False,
                "incomplete": rc == INCOMPLETE_RC,
                "tests": [{"name": name, "verdict": verdict, "detail": ""} for name, verdict in tests],
                "metrics": metrics or {}, "counters": counters or {}, "counters_read": True,
                "injects_faults": injects, "backend": backend, "fault_cases": cases}

    def cycles(count):
        return [{"kind": "cycle", "cycle": c, "ok": True, "duration": 10.0} for c in range(1, count + 1)]

    def verdict(records):
        lines = [line for line in render_report(compute_stats(records), colour=False).splitlines()
                 if "VERDICT" in line]
        return lines[0].strip() if lines else ""

    clean = [run(1, "test"), run(2, "test")] + cycles(2)
    expect("two clean cycles pass", verdict(
        clean).startswith("VERDICT: PASS"), True)

    # A suite the image cannot run whole: every run of it says so. Coverage lost, no failure.
    image = [run(c, "dhcp", rc=3) for c in (1, 2)] + [run(c, "test")
                                                      for c in (1, 2)] + cycles(2)
    stats = compute_stats(image)
    expect("a suite that is incomplete in every run fails nothing",
           stats["suite_failures"], 0)
    expect("... and is counted as incomplete", stats["suite_incomplete"], 2)
    expect("... the verdict", verdict(image).startswith("VERDICT: PASS"), True)
    expect("a suite that failed is a failure", compute_stats(
        [run(1, "test", rc=1)] + cycles(1))["suite_failures"], 1)
    expect("... the verdict", verdict(
        [run(1, "test", rc=1)] + cycles(1)).startswith("VERDICT: FAIL"), True)

    expect("the mixed load of a board whose window stayed closed, and the slowest healthy one (MB in 123 s)",
           [len(net_soak.starved(carried * 1e6, 123.0)) for carried in (0.4, 46.7)], [1, 0])
    build = "up 5\nbuild rp2350_template(0.1.0+84b378c.dirty 2026-12-23 01:50:06 {}/size Clang-23.1.7)\n"
    expect("the pool's refusals that `limits` allows: the radio's two", [
        net_limits.refusals_allowed(build.format(image)) for image in (
            "wifi_sanitize", "wifi_release_log", "sanitize", "t1s_sanitize", "ch390_sanitize", "dual_sanitize")]
           + [net_limits.refusals_allowed(None)], [2, 2, 0, 0, 0, 0, 0])

    def limits(image, refused, *options, stack=9, pool=9):
        """The exit status of net_limits.py for a board (None: the program on a PC) that refused so many packets, used
        so much stack and had so many of 32 packets out at once."""
        says = {"status": f"{build.format(image) if image else 'build host_build' + chr(10)}stack_used {stack}\n"
                "stack_capacity 224056\n",
                "metrics": f"net.packet_pool_exhausted {refused}\npool.small_peak {pool}\npool.small_slots 32\n"}
        net_limits.results.clear()
        with (mock.patch.object(net_limits, "admin", lambda _, command: says[command]),
              mock.patch.object(
                  sys, "argv", ["net_limits.py", "board", *options]),
              contextlib.redirect_stdout(io.StringIO())):
            return net_limits.main()

    expect("... in the whole program", [limits(*case) for case in (
        ("wifi_sanitize", 2), ("wifi_sanitize",
                               3), ("sanitize", 0), ("sanitize", 1),
        ("sanitize", 1, "--allow-exhausted", "1"), ("wifi_sanitize", 1, "--allow-exhausted", "0"))], [0, 1, 0, 1, 0, 1])
    expect("the stack's ceiling: the highest measured fits, a tenth more does not, on the radio and on a wired board", [
        limits(image, 0, stack=used) for image, used in (
            ("wifi_sanitize", 43760), ("wifi_sanitize",
                                       48001), ("ch390_sanitize", 33096), ("t1s_sanitize", 36001),
            ("dual_sanitize", 43760))] + [limits("sanitize", 0, "--stack-ceiling", "40000", stack=36001)],
           [0, 1, 0, 1, 1, 0])
    expect("... and none for the application as a Linux process, whose build line names no image",
           [net_limits.stack_ceiling("up 5\nbuild host_build\n"), net_limits.stack_ceiling(
               build.format("sanitize"))],
           [None, 36000])
    expect("a full pool is a finding on a board, not in a program a busy PC gives no time to; a refusal always is",
           [limits("sanitize", 0, pool=31), limits("sanitize", 0, pool=32), limits(None, 0, pool=32),
            limits(None, 1, pool=32)], [0, 1, 0, 1])
    said = parse_output("mixed", "\n".join(map(net_soak.line, (
        net_soak.reconnects([]), net_soak.udp_loss("t1s", 29312, 27349)))))
    expect("what else it judges is in the record, with its number", (
        [(test["name"], test["verdict"]) for test in said["tests"]], said["metrics"]),
        ([("reconnects", "PASS"), ("udp-loss", "FAIL")], {"mixed/udp-loss.loss_pct": 6.7}))

    # Incomplete in one cycle and whole in the next: something changed while it ran.
    flapping = [run(1, "faults", rc=3, tests=[("tx_drop", "SKIP")]),
                run(2, "faults", tests=[("tx_drop", "PASS")])]
    expect("a case skipped in some runs only is named",
           compute_stats(flapping + cycles(2))["sometimes_skipped"], ["faults", "faults/tx_drop"])
    expect("... and fails the soak", "skipped in some runs" in verdict(
        flapping + cycles(2)), True)
    always = [run(c, "faults", rc=3, tests=[("stage_overflow", "SKIP")])
              for c in (1, 2)]
    expect("a case skipped in every run is the image's",
           compute_stats(always + cycles(2))["sometimes_skipped"], [])

    # A trend needs samples.
    def speeds(values):
        return [run(c + 1, "test", metrics={"test/echo.mbit": v}) for c, v in enumerate(values)]

    expect("two samples are no trend", verdict(
        speeds([10.0, 5.0]) + cycles(2)).startswith("VERDICT: PASS"), True)
    expect("six are", "throughput fell" in verdict(
        speeds([10.0, 10.0, 10.0, 5.0, 5.0, 5.0]) + cycles(6)), True)
    expect("six that hold are none",
           verdict(speeds([10.0, 10.0, 10.0, 9.5, 9.6, 9.7]) + cycles(6)).startswith("VERDICT: PASS"), True)

    expect("a cycle's last line names what went wrong", [cycle_line(3, wrong, 1073.0) for wrong in (
        [], ["test failed", "mixed, drv.rx_stalls +1, net.tcp_paws_dropped +2"])],
        ["  cycle 3 clean in 0h17m53s",
         "  cycle 3 2 failure(s) in 0h17m53s: test failed; mixed, drv.rx_stalls +1, net.tcp_paws_dropped +2"])

    # A malfunction counter that went up is one; one that a reboot set back is not.
    up = run(1, "mixed", counters={"drv.rx_pointer_resets": 2})
    down = run(1, "services", counters={"drv.rx_pointer_resets": -2})
    expect("a malfunction counter that went up",
           failing_counters(up), {"drv.rx_pointer_resets": 2})
    expect("one that a reboot set back", failing_counters(down), {})
    expect("... the verdict", "malfunction counter" in verdict(
        [up, down] + cycles(1)), True)
    expect("... counted once", len(compute_stats(
        [up, down] + cycles(1))["fault_events"]), 1)

    # The board's bus errors (weather.NEVER): any increase fails the run, whatever the weather list or an injected fault
    # says, with what the counter stood at in the line; one between two suites is the later run's.
    dma, adc = "board.dma_bus_errors", "board.adc_bus_errors"
    with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
        soak = Soak(argparse.Namespace(no_device_log=True), Config(host="", iface=None, quick=False, api="both",
                    soak_seconds=1, speed_seconds=1.0), [], pathlib.Path(tmp), redact.Redactor())
        soak.sleep = lambda _seconds: None
        soak.counters = iter([{RECEIVED: received, dma: errors, adc: 0} for received, errors in (
            (10, 1), (20, 1), (30, 1), (40, 3), (50, 4), (60, 4), (5, 0), (9, 1))]).__next__
        ran = [soak.run_suite(Suite("test", lambda c: [sys.executable, "-c", ""], timeout=60), cycle, pathlib.Path(tmp))
               for cycle in range(1, 5)]
        soak.jsonl.close()
    expect("a bus error: none, two in a run, one between two runs, one after a reset nobody asked for",
           [[movement(rec, *moved)
             for moved in failing_counters(rec).items()] for rec in ran],
           [[], [f"{dma} +2 (1 -> 3)"], [f"{dma} +1 (3 -> 4)"], [f"{dma} +1 (4 -> 1, restarted in between)"]])
    expect("... fails the soak, with the values in its report", [said in verdict(ran + cycles(4)) + "\n".join(
        event["line"] for event in compute_stats(ran + cycles(4))["fault_events"]) for said in (
            "3 malfunction counter movement", "(1 -> 3)")], [True, True])
    every = [{"line": 1, "backend": "*", "suite": "*", "counter": dma, "bound": 9, "measured": date(2026, 12, 14),
              "expires": date(2027, 3, 14), "reason": "none is one"}]
    broken = {"case": "rx_stall", "arm": "rx_stall 1", "counter": "drv.rx_stalls",
              "delta": {"drv.rx_stalls": 1, dma: 1}}
    expect("... on no board's weather, in no fault case, nor in a fault run without its cases", [
        failing_counters(rec, every, date(2026, 12, 17)) for rec in (
            run(1, "mixed", counters={dma: 1}), run(
                1, "faults", injects=True, cases=[broken], counters={dma: 1}),
            run(1, "faults", injects=True, cases=None, counters={dma: 1, "drv.rx_stalls": 1}))],
           [{dma: 1}, {f"{dma} (fault rx_stall)": 1}, {dma: 1}])

    # A suite that reboots the board: its record holds what counted since the boot and until it, and says so.
    foreign_frames = "net.frames_dropped_not_for_us"
    readings = [{RECEIVED: 9000, "net.tcp_dup_acks": 3,
                 foreign_frames: 2}, {RECEIVED: 40, foreign_frames: 6}]
    until = {RECEIVED: 9500, "net.tcp_dup_acks": 5, foreign_frames: 2}
    boots = iter(readings * 2)
    done = []
    with tempfile.TemporaryDirectory() as tmp:
        made_up = argparse.Namespace(no_device_log=True)
        soak = Soak(made_up, Config(host="", iface=None, quick=False, api="both", soak_seconds=1, speed_seconds=1.0),
                    [], pathlib.Path(tmp), redact.Redactor())
        soak.counters = lambda: done.append("read") or next(boots)
        soak.clock = iter([1000.0, 1022.3] * 2).__next__
        soak.sleep = done.append
        rec, silent = (soak.run_suite(Suite("services", lambda c, code=code: [sys.executable, "-c", code], timeout=60,
                                            reboots=True), cycle, pathlib.Path(tmp))
                       for cycle, code in enumerate((f"import sys; open(sys.argv[2], 'w').write('{json.dumps(until)}')",
                                                     "import os, sys; os.remove(sys.argv[2])"), 1))
        soak.jsonl.close()
    expect("a suite that rebooted the board: what counted since and until", (rec["counters"], rec.get("restarted")),
           ({RECEIVED: 540, "net.tcp_dup_acks": 2, foreign_frames: 6}, True))
    expect("... whose counters nobody read before the reboot", (rec["counters_read"], silent["counters_read"]),
           (True, False))
    expect("... read a moment behind it, for what it left behind",
           done, ["read", LEFT_BEHIND_SECONDS, "read"] * 2)
    expect("the suites that reboot the board on purpose", [
           s.name for s in SUITES if s.reboots], ["services"])
    # Other hosts' frames are counted all the time between the two readings, and held to it.
    expect("... and in what time", rec.get("seconds"), 22.3)
    foreign = "net.frames_dropped_ethertype"
    rate = [{"line": 1, "backend": "wifi", "suite": "*", "counter": foreign, "bound": "1.6/s",
             "measured": date(2026, 12, 17), "expires": date(2026, 12, 17), "reason": "x"}]
    expect("a rate of the weather is held to that time, not to the suite's", [list(failing_counters(
        {"backend": "wifi", "suite": "portal", "duration": 2.6,
            "seconds": seconds, "counters": {foreign: 23}}, rate,
        date(2026, 12, 17))) for seconds in (22.3, 12.0)], [[], [foreign]])

    # The device log is with every suite as long as somebody writes it, however many there are.
    def logged_suites(printer_lives):
        with tempfile.TemporaryDirectory() as tmp:
            printer = device_log.MadeUpPrinter(pathlib.Path(tmp) / "a.rttlog")
            soak = Soak(argparse.Namespace(no_device_log=True), Config(host="", iface=None, quick=False, api="both",
                        soak_seconds=1, speed_seconds=1.0), [], pathlib.Path(tmp), redact.Redactor())
            soak.device_log_live, soak.counters, soak.sleep = True, lambda: {
                RECEIVED: 1}, printer.sleep
            printer.dies = float("inf") if printer_lives else printer.now
            # The suites' own waiting on the child is real; the log's is the printer's clock.
            with mock.patch.multiple(device_log, time=printer, newest_log=lambda _target: printer.path), \
                    mock.patch.object(time, "monotonic", printer.monotonic), contextlib.redirect_stdout(io.StringIO()):
                for _ in range(4):
                    soak.run_suite(Suite("test", lambda c: [sys.executable, "-c", ""], timeout=None), 1,
                                   pathlib.Path(tmp))
            soak.jsonl.close()
            return soak.device_log_live

    expect("a printer that writes is kept, one that wrote nothing during three suites is dropped",
           (logged_suites(True), logged_suites(False)), (True, False))

    # The weather: a watched counter the list covers for the board and suite, within its bound, is no malfunction;
    # past it, on another board, or a counter no entry names, it is. One that is no drop or repair is not judged.
    today = date(2026, 12, 17)
    entries = [{"line": 1, "backend": "ch390", "suite": "mixed", "counter": "drv.rx_overflow_frames", "bound": 190,
                "measured": date(2026, 12, 14), "expires": date(2027, 3, 14), "reason": "weather"}]
    weathered = run(1, "mixed", counters={
                    "drv.rx_overflow_frames": 166, "net.tcp_segments_sent": 9000})
    expect("weather within its bound", failing_counters(
        weathered, entries, today), {})
    expect("past it", failing_counters(run(1, "mixed", counters={"drv.rx_overflow_frames": 191}), entries, today),
           {"drv.rx_overflow_frames": 191})
    expect("another board's weather", failing_counters(
        run(1, "mixed", counters={"drv.rx_overflow_frames": 1}, backend="t1s"), entries, today),
        {"drv.rx_overflow_frames": 1})
    expect("a net. counter no entry names", failing_counters(
        run(1, "mixed", counters={"net.tcp_retransmit_timeouts": 1}), entries, today),
        {"net.tcp_retransmit_timeouts": 1})

    # The fault suite, case by case: what the fault explains is excused, anything beyond it is a malfunction there too.
    def fault(delta, case="rx_stall", counter="drv.rx_stalls", arm="rx_stall 1"):
        return {"case": case, "arm": arm, "counter": counter, "delta": delta}

    def judged(*cases):
        return failing_counters(run(1, "faults", injects=True, backend="wired", cases=list(cases)), entries, today)

    stalled = {"drv.rx_stalls": 1, "drv.stage_lost": 4,
               "net.tcp_retransmit_timeouts": 3, "net.frames_sent": 900}
    expect("a fault's own counter and its recovery", judged(fault(stalled)), {})
    expect("a second stall in the same case", judged(fault({**stalled, "drv.rx_stalls": 2})),
           {"drv.rx_stalls (fault rx_stall)": 2})
    expect("a malfunction beside the injected one", judged(fault({**stalled, "net.frames_dropped_checksum": 1})),
           {"net.frames_dropped_checksum (fault rx_stall)": 1})
    beside = [run(1, "faults", injects=True, cases=[
                  fault({**stalled, "drv.socket_reopens": 1})])]
    expect("... fails the soak", "1 malfunction counter movement" in verdict(
        beside + cycles(1)), True)
    expect("a fault run without its cases is not called clean, nor one whose file of them is empty",
           [compute_stats([run(1, "faults", injects=True, cases=none)] + cycles(1))["fault_runs_unjudged"]
            for none in (None, [])], [1, 1])
    dead = [{"kind": "cycle", "cycle": c, "ok": False,
             "duration": 0.0, "reason": "device unreachable"} for c in (2, 3)]
    expect("a board that stopped answering", "did not answer in 2 cycle(s)" in verdict(
        [run(1, "test")] + cycles(1) + dead), True)
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "faults.jsonl"
        expect("no file of cases", read_fault_cases(path, {}, {}, 90.0), None)
        path.write_text(json.dumps(fault({RECEIVED: 90, "drv.rx_stalls": 1})) + "\n"
                        + json.dumps(fault({RECEIVED: -5000, "drv.link_timeouts": 1}, case="cmd_q_stall")) + "\n")
        read = read_fault_cases(path, {RECEIVED: 9000}, {
                                RECEIVED: 40, "net.neighbor_parked_dropped": 1}, 90.0)
        expect("the cases, less the one the board restarted in, and what counted since the last boot",
               [c["case"] for c in read], ["rx_stall", fault_excuses.REBOOT])
        expect("... explained", judged(*read), {})
        expect("... and no driver fault after the boot",
               judged(*read_fault_cases(path,
                      {RECEIVED: 9000}, {RECEIVED: 40, "drv.link_timeouts": 1}, 90.0)),
               {f"drv.link_timeouts (fault {fault_excuses.REBOOT})": 1})
        path.write_text(json.dumps({"case": "behind rx_stall", "seconds": 5.0,
                                    "delta": {RECEIVED: 9, "drv.rx_stalls": 1}}) + "\n")
        expect("what moved in the pause behind a case is a finding, that case's own counter too",
               judged(*read_fault_cases(path,
                      {RECEIVED: 9000}, {RECEIVED: 9900}, 90.0)),
               {"drv.rx_stalls (fault behind rx_stall)": 1})
        path.write_text(json.dumps(
            fault({RECEIVED: 90, "drv.rx_stalls": 1})) + "\n")
        expect("a suite that did not reboot has no such case",
               len(read_fault_cases(path, {RECEIVED: 9000}, {RECEIVED: 9900}, 90.0)), 1)

        # One suite run for real, against a device that is not there: the child's words reach the file redacted.
        redactor = redact.Redactor()
        redactor.learn(["Old Mill Lane"])
        made_up = argparse.Namespace(no_device_log=True)
        cfg = Config(host="", iface=None, quick=False, api="both",
                     soak_seconds=1, speed_seconds=1.0)
        soak = Soak(made_up, cfg, [], pathlib.Path(tmp), redactor)
        soak.counters, soak.sleep = lambda: {RECEIVED: 1}, done.append
        # A radio board that does not answer for a moment after the suite: no list of networks, and no end of the soak.
        soak.backend = "wifi"
        child = "import sys; print('  [PASS] stack-headroom  35.3% free, need 25%'); print('at Old Mill Lane'); " \
                "open(sys.argv[2], 'w').write('')"
        with mock.patch.object(net_portal, "scan_table", lambda host: (None, {})):
            rec = soak.run_suite(Suite("faults", lambda c: [sys.executable, "-c", child], timeout=60,
                                       injects_faults=True), 1, pathlib.Path(tmp))
        soak.jsonl.close()
        expect("a suite run", (rec["ok"], rec["fault_cases"], rec["metrics"]),
               (True, None, {"faults/stack-headroom.free_pct": 35.3}))
        written = (pathlib.Path(tmp) / "faults.log").read_text()
        expect("... its log names no network", ("Old Mill" in written,
               f"at {redact.NETWORK}" in written), (False, True))

    order = [s.name for s in SUITES]
    expect("the peaks are read before a suite uses the pools up or reboots the board",
           [order.index("test") < order.index("limits") < order.index("robustness"),
            order.index("scenarios") +
            1 == order.index("stack-load") == order.index("faults") - 1,
            order[-2:]], [True, True, ["raw", "stack-end"]])

    def plan(*answers):
        """The suites of a T1S image whose admin calls are answered in turn (a None: not), and what is said."""
        with mock.patch.dict(globals(), admin=lambda _host, _command, timeout=0: answers[next(calls)],
                             raw_available=lambda: True), contextlib.redirect_stdout(io.StringIO()) as said:
            calls = iter(range(len(answers)))
            return [s.name for s in build_plan(argparse.Namespace(only="", skip=""), cfg)], said.getvalue()

    build = "build x t1s_sanitize/Os y\n"
    whole, _ = plan(build, "fault none")
    expect("a question that gets lost costs no suite", plan(
        None, None, build, None, "fault none")[0], whole)
    without, said = plan(build, None, None, None)
    expect("a board that does not say whether it injects faults: its suite is left out, and not for the image's sake",
           ("faults" in without, "not answering the admin port" in said, "not compiled" in said), (False, True, False))

    # Which suites an image gets, from its build line.
    global admin
    real = admin
    try:
        plans = {}
        for image in ("t1s_sanitize", "wifi_sanitize", "sanitize"):
            def admin(host, command, timeout=0, image=image): return f"build x {image}/Os y\n"  # noqa: E731
            with contextlib.redirect_stdout(io.StringIO()) as said:
                plans[image] = [s.name for s in build_plan(
                    argparse.Namespace(only="", skip=""), cfg)]
            plans[image + " said"] = said.getvalue()
    finally:
        admin = real
    expect("the segment's suite and the portal where the image has them",
           {image: sorted({"t1s", "portal"} & set(plan))
            for image, plan in plans.items() if "said" not in image},
           {"t1s_sanitize": ["t1s"], "wifi_sanitize": ["portal"], "sanitize": []})
    expect("... and why not elsewhere",
           "skipping portal: only the wifi image has it" in plans["sanitize said"], True)
    expect("... and what of the radio's battery is no soak's",
           "dhcp-client" in plans["wifi_sanitize said"], True)

    for line in failures:
        print(f"soak: {line}")
    print(f"soak: {'FAILED' if failures else 'ok'} (self-test)")
    return 1 if failures else 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", nargs="?", help="device address")
    ap.add_argument("--hours", type=float,
                    help="how long to keep cycling; the cycle in progress when the "
                         "deadline passes is finished rather than cut short, so a "
                         "run can overshoot by up to one cycle")
    ap.add_argument("--seconds", type=float,
                    help="the same deadline, in seconds")
    ap.add_argument("--cycles", type=int, help="stop after N cycles instead")
    ap.add_argument("--only", default="", help="comma separated suite names")
    ap.add_argument("--skip", default="", help="comma separated suite names")
    ap.add_argument("--list", action="store_true",
                    help="list the suites and exit")
    ap.add_argument("--dry-run", action="store_true",
                    help="show the plan and the commands, run nothing")
    ap.add_argument("--quick", action="store_true",
                    help="shorter waits inside the suites")
    ap.add_argument("--api", default="both", choices=("copy", "nocopy", "both", "asis"),
                    help="device API mode for the suites that can switch it")
    ap.add_argument("--iface", default=None, help="interface the device is on")
    ap.add_argument("--wifi-credentials", metavar="FILE", default=None,
                    help="the networks of a radio board: their names and passphrases are left out of every log "
                         "(needed for a radio image)")
    ap.add_argument("--mixed-seconds", type=int, default=120, dest="mixed_seconds",
                    help="duration of the mixed-load step inside each cycle")
    ap.add_argument("--speed-seconds", type=float, default=10.0, dest="speed_seconds",
                    help="duration of each dedicated throughput measurement")
    ap.add_argument("--pause", type=float, default=0.0,
                    help="seconds to idle between suites")
    ap.add_argument("--boot-grace", type=float, default=90.0, dest="boot_grace",
                    help="how long to wait for the admin port at the start of a cycle")
    ap.add_argument("--stop-on-fail", action="store_true",
                    help="end the run at the first failure instead of continuing")
    ap.add_argument("--slaac-every-cycle", action="store_true",
                    help="run the SLAAC suite every cycle (only useful if the device "
                         "is power-cycled between them)")
    ap.add_argument("--no-device-log", action="store_true",
                    help="do not attach the device's rttlog to each suite")
    ap.add_argument("--outdir", default=None, help="where to write the run")
    ap.add_argument("--report", metavar="DIR",
                    help="recompute the report from an existing run and exit")
    ap.add_argument("--self-test", action="store_true",
                    help="check the statistics and the verdict against made-up runs and exit")
    args = ap.parse_args()

    if args.self_test:
        return self_test()

    if args.list:
        for s in SUITES:
            flags = []
            if s.needs_raw:
                flags.append("needs raw helper")
            if s.needs_faults:
                flags.append("needs fault injection")
            if s.first_cycle_only:
                flags.append("first cycle only")
            if s.backends:
                flags.append(f"{'/'.join(s.backends)} only")
            log(f"  {s.name:<15} {s.note}" +
                (f"  [{', '.join(flags)}]" if flags else ""))
        return 0

    if args.report:
        path = pathlib.Path(args.report)
        jsonl = path if path.is_file() else path / "results.jsonl"
        if not jsonl.exists():
            log(red(f"no results.jsonl under {path}"))
            return 2
        records = [json.loads(line)
                   for line in jsonl.read_text().splitlines() if line.strip()]
        log(render_report(compute_stats(records)))
        return 0

    if not args.host:
        ap.error("a device address is required (or --report DIR / --list)")

    seconds = args.seconds
    if args.hours:
        seconds = args.hours * 3600.0
    if not seconds and not args.cycles:
        seconds = 3600.0
    args.seconds = seconds

    cfg = Config(host=args.host,
                 iface=args.iface or default_iface(args.host),
                 quick=args.quick,
                 api=args.api,
                 soak_seconds=args.mixed_seconds,
                 speed_seconds=args.speed_seconds)

    log(cyan(f"soak: {cfg.host} via {cfg.iface or 'unknown interface'}, "
             + (f"{_fmt_hms(seconds)}" if seconds else f"{args.cycles} cycles")))
    plan = build_plan(args, cfg)
    if not plan:
        log(red("no suites left to run"))
        return 2
    log(f"  plan: {' -> '.join(s.name for s in plan)}")

    if args.dry_run:
        for s in plan:
            log(f"  {s.name:<15} {' '.join(s.build(cfg))}")
        return 0

    identity = device_identity(cfg.host)
    if not identity:
        log(red(f"{cfg.host} is not answering on the admin port - nothing to soak"))
        return 2
    backend = weather.backend_of(identity.get("status", "")) or "unknown"
    redactor = redact.Redactor()
    if args.wifi_credentials:
        try:
            redactor = redact.Redactor.of_file(args.wifi_credentials)
        except wifi_settings.CredentialsError as error:
            log(red(f"  {error}"))
            return 2
    elif backend == "wifi":
        log(red("a radio board's logs name its networks: --wifi-credentials FILE says which words to leave out"))
        return 2

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    outdir = pathlib.Path(
        args.outdir) if args.outdir else REPO / "build" / "soak" / stamp
    outdir.mkdir(parents=True, exist_ok=True)
    (outdir / "config.json").write_text(json.dumps({
        "started": now_iso(),
        "host": cfg.host, "iface": cfg.iface,
        "plan": [s.name for s in plan],
        "args": vars(args),
        "device": {name: redactor(text) for name, text in identity.items()},
        "git": subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(REPO),
                              capture_output=True, text=True).stdout.strip(),
    }, indent=1))
    log(f"  writing to {outdir}")
    for line in redactor(identity.get("status", "")).splitlines()[:4]:
        log(f"  device: {line}")

    soak = Soak(args, cfg, plan, outdir, redactor)
    soak.backend = backend
    soak.learn_networks()
    log(
        f"  counters judged by the weather of: {soak.backend} (known/weather.txt)")
    signal.signal(signal.SIGINT, soak.request_stop)
    signal.signal(signal.SIGTERM, soak.request_stop)
    try:
        return soak.run()
    finally:
        soak.jsonl.close()


if __name__ == "__main__":
    sys.exit(main())
