#!/usr/bin/env bash
# The significant lines from a running suite, soak or battery - and nothing else.
#
#   ./scripts/testwatch.sh build/soak/latest.log          # follow a running log
#   ./scripts/testwatch.sh --once some-run.log            # summarise a finished one
#   ./scripts/testwatch.sh --pattern                      # print the regex only
#   ./scripts/testwatch.sh --run soak.log -- ./scripts/soak.py 10.43.0.67 --hours 6
#
# WHY THIS EXISTS
#
# On 2026-08-27 a six-hour soak was started behind a hand-written
# `grep -E "cycle .* (clean|FAILED)|^  [a-z-]+ +[0-9]+/[0-9]+ +FAIL"` filter.
# Not one of those alternatives matches anything this project prints. The real
# format is `  [FAIL] test  21/22`, so the filter was silent - and a silent
# filter is indistinguishable from a healthy run. Cycle 1 had five failures and
# eleven device reboots behind it, and none of that would have been reported.
#
# So the patterns live here, next to the formats they match, and they are
# checked against a real log by `--selftest` rather than guessed at the moment
# somebody needs them.
#
# THE RULE THIS ENCODES: a watch filter must match every TERMINAL state, not
# just the happy path. If the run crashed right now, would anything be emitted?
# For each pattern below the answer has to be yes.

# THE BRACES: the body below is one { ... } group ending in an exit, so bash
# parses it whole before it runs and an edit to this file during a run cannot
# reach the running copy (why: "THE BRACES" in scripts/devcheck.sh). Keep new
# code inside the braces.
{

    set -u
    HERE=$(cd "$(dirname "$0")" && pwd)

    # Every one of these is a line some script in this repo actually prints.
    #   [FAIL] / [PASS] / [SKIP]  net_*.py per-test verdicts (two-space indent)
    #   --> n/m passed            per-suite totals
    #   cycle N ... failure(s)    soak.py per-cycle summary
    #   metrics unreadable        soak.py refusing to read silence as health
    #   === cycle / =====         section headers worth keeping as context
    #   FAILED at step            devcheck.sh
    #   unreachable / came back   device liveness, from soak.py and devcheck.sh
    #   Traceback / Error         the harness itself dying, which is NOT a pass
    PATTERN='\[(FAIL|SKIP)\]|--> [0-9]+/[0-9]+|cycle [0-9]+ .*failure|metrics unreadable|^=== cycle|^=====|FAILED at step|device unreachable|did not come back|never came back|Traceback|^[A-Za-z]*Error'

    # What is worth seeing but not worth an alert - printed dim, never alerted on.
    CONTEXT='\[PASS\]'

    usage() { sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; }

    case "${1:-}" in
    --pattern)
        printf '%s\n' "$PATTERN"
        exit 0
        ;;
    --selftest)
        # Prove the patterns match this project's real output. A filter nobody has
        # tested against a real log is the bug this file exists to prevent.
        fail=0
        while IFS='|' read -r sample want; do
            [ -z "$sample" ] && continue
            if printf '%s\n' "$sample" | grep -qE "$PATTERN"; then got=match; else got=miss; fi
            if [ "$got" = "$want" ]; then
                printf '  ok    %-52s %s\n' "$sample" "$got"
            else
                printf '  FAIL  %-52s got %s want %s\n' "$sample" "$got" "$want"
                fail=1
            fi
        done <<'CASES'
  [FAIL] test              21/22      86s|match
  [SKIP] spi_wedge        counter not exported|match
  --> 21/24 passed|match
  cycle 1 5 failure(s) in 0h16m03s|match
  metrics unreadable after the cycle|match
FAILED at step 7: one or more device suites failed|match
=== cycle 3  2026-08-27T07:03:03+00:00 ===|match
Traceback (most recent call last):|match
  device unreachable - waited 90s|match
  [PASS] services          37/37      44s|miss
      tput 816 KiB received total|miss
CASES
        [ $fail -eq 0 ] && echo "testwatch: patterns match the formats this repo prints"
        exit $fail
        ;;
    --run)
        shift
        log=${1:?usage: --run <logfile> -- <command...>}
        shift
        [ "${1:-}" = "--" ] && shift
        mkdir -p "$(dirname "$log")"
        nohup "$@" >"$log" 2>&1 &
        echo "testwatch: pid $! -> $log"
        echo "testwatch: follow with  $0 $log"
        echo "testwatch: health with  $HERE/device_health.py --watch"
        exit 0
        ;;
    --once)
        shift
        sed 's/\x1b\[[0-9;]*m//g' "${1:?need a log}" | grep -E "$PATTERN"
        exit 0
        ;;
    -h | --help | "")
        usage
        exit 0
        ;;
    esac

    # Follow mode. `--line-buffered` on the grep and `-u` on the sed, or matches sit
    # in a pipe buffer and the whole point is lost.
    tail -f "$1" | sed -u 's/\x1b\[[0-9;]*m//g' | grep -E --line-buffered "$PATTERN"
    exit
}
