#!/usr/bin/env python3
"""Count the errors clangd reports on this tree's headers.

docs/WORKFLOW.md said for a long time that "clangd diagnostics in this tree are
frequently wrong ... Trust the compiler, not the editor squiggles." That was
true, and it was a data problem rather than a clangd problem - so it needed a
number attached before and after, not an opinion.

The stack is header-only. That means the *compiler* never sees a header on its
own: main.cpp includes HWConfig.hpp first, which brings
`Kvasir::Chip::part` (from the chip package's macros), and only then pulls in the chip and service
headers that consume it. clangd has no such luxury - it opens one header and
compiles it standalone with `-x c++-header`, so anything the include order was
carrying is simply absent, and the first failure cascades into `-ferror-limit`
noise that has nothing to do with the file you are looking at.

`clangd --check` reproduces exactly what the editor and the LSP tool do, so its
diagnostics are the honest metric. Its own "All checks completed, N errors"
line is NOT: that counter counts every message clangd logged at error level,
and most of those are `tweak: DefineOutline ==> FAIL`, a refactoring-
availability probe that fails on every inline definition in a header-only
stack. Address.hpp reported 64 "errors" that way while parsing perfectly
cleanly. So this counts the `[diag_name] Line N:` diagnostics and ignores the
summary:

    ./clangd_check.py                     # the standard header list
    ./clangd_check.py --json              # machine readable
    ./clangd_check.py --save before.json
    ./clangd_check.py --diff before.json  # what the .clangd change bought
    ./clangd_check.py --show src/services/AdminCommands.hpp   # the diagnostics

A file that reports 0 is one where go-to-definition, hover and the diagnostics
Claude Code sees after an edit can be believed. A file with a three-digit count
is one where every squiggle is a guess.
"""

import argparse
import concurrent.futures
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

# The files worth measuring: everything this repo owns under src/, plus the Net
# stack's hot headers from the kvasir_devices checkout next to this one.
# Deliberately a fixed list and not a glob over the whole tree - the point is a
# number comparable between two runs, and a glob would move under us as files
# come and go.
NET = REPO.parent / "kvasir_devices" / "src" / "kvasir" / "Net"

NET_HEADERS = [
    "Tcp.hpp",
    "BufferArena.hpp",
    "Packet.hpp",
    "FrameWriter.hpp",
    "NetTraits.hpp",
    "Address.hpp",
    "Endian.hpp",
    "Checksum.hpp",
    "HostServices.hpp",
    "Counters.hpp",
]

# clangd's own summary line. Used only to prove the check ran to completion -
# see the note in the module docstring about why its number is not the metric.
COMPLETED = re.compile(r"All checks completed, (\d+) errors?")
# A real diagnostic: `E[12:34:56.789] [diag_name] Line 42: message`.
DIAG = re.compile(r"^E\[[\d:.]+\] \[(\w+)\] Line (\d+): (.*)$")
# clang stops at -ferror-limit, so a file that hits this has more diagnostics
# than were counted. It is flagged rather than guessed at.
TRUNCATED = "fatal_too_many_errors"


def header_list():
    files = sorted(p for p in (REPO / "src").rglob("*.hpp"))
    files += [NET / h for h in NET_HEADERS if (NET / h).is_file()]
    return files


def check(clangd, path, timeout):
    """Run clangd --check on one file.

    Returns (diagnostic count, diagnostics, truncated). The count is None when
    clangd could not complete the check at all.
    """
    try:
        proc = subprocess.run(
            # `--log=error` would hide the `All checks completed` summary,
            # which clangd emits at info level.
            [clangd, f"--check={path}", "--log=info"],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None, ["TIMEOUT"], False

    out = proc.stdout + proc.stderr
    diags = []
    truncated = False
    for line in out.splitlines():
        m = DIAG.match(line)
        if not m or "tweak:" in line:
            continue
        if m.group(1) == TRUNCATED:
            truncated = True
            continue
        diags.append(f"L{m.group(2)} [{m.group(1)}] {m.group(3)}")

    if COMPLETED.search(out) is None:
        # No summary line means clangd never got as far as checking - a crash,
        # or a timeout. Distinguish that from a genuine zero.
        return None, diags or ["clangd produced no summary line"], False
    return len(diags), diags, truncated


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true",
                    help="machine readable output")
    ap.add_argument("--save", metavar="FILE",
                    help="write the results for a later --diff")
    ap.add_argument("--diff", metavar="FILE",
                    help="compare against a saved run")
    ap.add_argument("--show", metavar="FILE",
                    help="print the diagnostics for one file")
    ap.add_argument("--jobs", type=int, default=4,
                    help="parallel clangd instances (default 4)")
    ap.add_argument("--timeout", type=int, default=300,
                    help="seconds per file (default 300)")
    ap.add_argument("--clangd", default="clangd")
    args = ap.parse_args()

    clangd = shutil.which(args.clangd)
    if clangd is None:
        sys.exit(f"{args.clangd} not found on PATH")

    if args.show:
        errors, diags, truncated = check(
            clangd, Path(args.show).resolve(), args.timeout)
        print(f"{args.show}: {errors} diagnostics"
              + (" (truncated by -ferror-limit)" if truncated else ""))
        for d in diags:
            print(f"  {d}")
        return 0

    files = header_list()
    results = {}
    truncated = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = {pool.submit(
            check, clangd, f, args.timeout): f for f in files}
        for fut in concurrent.futures.as_completed(futures):
            f = futures[fut]
            errors, _, was_truncated = fut.result()
            key = str(f.relative_to(REPO)) if f.is_relative_to(
                REPO) else str(f)
            results[key] = errors
            if was_truncated:
                truncated.append(key)
            if not args.json:
                shown = "FAILED" if errors is None else errors
                mark = "+" if was_truncated else " "
                print(f"  {shown:>7}{mark} {key}", flush=True)

    counted = [v for v in results.values() if v is not None]
    failed = [k for k, v in results.items() if v is None]
    summary = {
        "files": len(results),
        "clean": sum(1 for v in counted if v == 0),
        "total_errors": sum(counted),
        "truncated": sorted(truncated),
        "failed": failed,
    }

    if args.save:
        Path(args.save).write_text(json.dumps(
            {"summary": summary, "files": results}, indent=2))

    if args.json:
        json.dump({"summary": summary, "files": results}, sys.stdout, indent=2)
        print()
    else:
        print()
        print(f"{summary['clean']}/{summary['files']} files clean, "
              f"{summary['total_errors']} diagnostics total"
              + (f" (+ marks {len(truncated)} files capped by -ferror-limit,"
                 f" so the true total is higher)" if truncated else "")
              + (f", {len(failed)} could not be checked" if failed else ""))

    if args.diff:
        before = json.loads(Path(args.diff).read_text())
        print(f"\nvs {args.diff}:")
        for key in sorted(set(before["files"]) | set(results)):
            b, a = before["files"].get(key), results.get(key)
            if b != a:
                print(f"  {str(b):>7} -> {str(a):<7}  {key}")
        bs = before["summary"]
        print(
            f"  clean {bs['clean']}/{bs['files']} -> {summary['clean']}/{summary['files']}")
        print(f"  errors {bs['total_errors']} -> {summary['total_errors']}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
