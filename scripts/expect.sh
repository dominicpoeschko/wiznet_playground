#!/usr/bin/env bash
# Which failures are already known, and which are new.
#
#   ./scripts/expect.sh check  build/soak/<run>                  # a soak: its baseline from the image it ran
#   ./scripts/expect.sh check  run.log scripts/known/t1s.txt     # a log (or a directory of *.log) and a baseline
#   ./scripts/expect.sh record run.log                           # what to paste into a baseline
#   ./scripts/expect.sh self-test                                # no log: the reading against made-up ones
#   options: --today YYYY-MM-DD   the day the expiry dates are judged against (default: today; a day of the
#                                 calendar, or the call is refused)
#
# WHY THIS EXISTS
#
# A soak on 2026-08-27 had three standing failures per cycle. Keeping that
# number in one's head is not a system: cycle 1 showed four and cycle 2 showed
# three, and the drop was read as "the extra one was transient" when in fact a
# first-cycle-only suite had dropped out of the count and the extra failure was
# still there every cycle. Fifteen cycles of that and a new failure appearing as
# the fourth is invisible.
#
# A known failure should be a reviewed, written-down decision with a reason -
# not something a person is expected to remember. So the baseline is a file with
# a comment beside every entry, and this prints only what deviates from it:
# NEW failures (act on these) and entries whose case now RUNS (update the baseline).
#
# A baseline is a debt, not a pass, and a debt has a date. An entry is
#
#     <fail|skip> <test>  expires=YYYY-MM-DD  # the reason
#
# and excuses its case up to and including that day. After it, or without a date
# or a reason, it excuses nothing: the case is NEW again, and the entry is said
# (EXPIRED, NO EXPIRY, NO REASON). A skip that is never re-run is how
# `prefixes-do-not-clobber` skipped on every board for three months, its baseline
# entry outliving the fix that made it pass.
#
# The date is at most 90 days after the day of the check: a debt is decided
# again within a quarter, and expires=2099-01-01 would be the habit again
# (TOO FAR). A date that is no day of the calendar (2026-13-45) is NOT A DATE.
# `record` writes the placeholder `# TODO: why is this expected?` beside every
# entry; it is no reason - a recorded baseline excuses nothing until a person
# has written down why.
#
# A soak directory is read whole: every *.log under it, and its results.jsonl for
# a suite run that failed with no test line to say so (`fail <suite>`).
#
# The exit status is 1 for a NEW failure or a baseline entry that excuses nothing,
# 2 for a usage error or nothing to read, else 0.

set -u
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# The furthest an entry's expiry may lie after the day of the check.
HORIZON_DAYS=90
# What `record` writes where the reason goes: no reason.
PLACEHOLDER='TODO: why is this expected?'
RED=$'\033[31m'
GREEN=$'\033[32m'
YELLOW=$'\033[33m'
DIM=$'\033[2m'
OFF=$'\033[0m'

# The logs a LOG argument names: the file, or every *.log under a directory (a soak's cycleNNN/<suite>.log).
logs_of() {
    if [[ -d $1 ]]; then
        find "$1" -name '*.log' -type f | sort
    else
        printf '%s\n' "$1"
    fi
}

# Whether a LOG argument names a file that can be read. A mistyped path, or a directory without a log, reads
# nothing - and what read nothing has no deviations to say.
has_logs() {
    local file
    while IFS= read -r file; do
        [[ -f $file && -r $file ]] && return 0
    done < <(logs_of "$1")
    return 1
}

# The suite runs of a soak directory that failed with no test line to say so (its results.jsonl, soak.py's record a
# run): a suite that timed out, died, or judged the run as a whole - `FAIL: TCP throughput collapsed over the run` is
# mixed's only line. `fail <suite>`, as soak.py's own line of the run names it; a run that could not run whole on the
# image (exit status 3 and no timeout: soak.py's INCOMPLETE_RC) is no failure, as for soak.py. With `pass`, the suites
# of the runs that passed: an entry for a suite runs now as one for a test does.
suite_runs() {
    [[ -d $1 && -f $1/results.jsonl ]] || return 0
    python3 -c '
import json, sys
for line in open(sys.argv[1], errors="replace"):
    try:
        run = json.loads(line)
    except ValueError:
        continue
    if not isinstance(run, dict) or run.get("kind") != "run":
        continue
    if sys.argv[2] == "pass":
        if run.get("ok"):
            print(run.get("suite", "?"))
        continue
    if run.get("ok") or (run.get("rc") == 3 and not run.get("timed_out")):
        continue
    told = any(test.get("verdict") in ("FAIL", "SKIP") for test in run.get("tests") or [])
    if run.get("timed_out") or not told:
        print("fail", run.get("suite", "?"))' "$1/results.jsonl" "$2"
}

# Pull failing/skipping test names out of any log this repo produces. Two
# shapes: per-test `[FAIL] name`, and soak.py's line a suite run with its lists,
# `[FAIL] <suite>  34/35  69s  failed: a,b  skipped: c,d`. With `pass`, the
# tests that passed instead (`[PASS] name`).
extract() {
    local what=${2:-failed} file
    {
        while IFS= read -r file; do
            # Stop at the ALL SUITES roll-up. Those lines are `[FAIL] faults` - the
            # SUITE, not a test - and they only restate per-test failures already
            # counted above. Including them makes every known per-test failure look
            # like two, and adds a baseline entry that can never be fixed on its own.
            # Per file: a soak's every suite log has its own.
            sed 's/\x1b\[[0-9;]*m//g' "$file" | sed '/===== ALL SUITES/,$d' | awk -v what="$what" '
                what == "pass" && /\[PASS\][[:space:]]+[a-z0-9_.\/-]+/ {
                    for(i=1;i<=NF;i++) if($i=="[PASS]"){ print $(i+1); break }
                }
                what == "pass" { next }
                /\[FAIL\][[:space:]]+[a-z0-9_.\/-]+/ {
                    for(i=1;i<=NF;i++) if($i=="[FAIL]"){ print "fail " $(i+1); break }
                }
                /\[SKIP\][[:space:]]+[a-z0-9_.\/-]+/ {
                    for(i=1;i<=NF;i++) if($i=="[SKIP]"){ print "skip " $(i+1); break }
                }
                # The lists only on the line soak.py prints a run (suite, tally, seconds): elsewhere "failed:" and
                # "skipped:" are words of a message - `[SKIP] tx_drop  skipped: the device restarted`, `connection
                # failed: [Errno 104]` - and the word after them no test.
                {
                    listed = $0 ~ /^[[:space:]]*\[(FAIL|skip|pass)\][[:space:]]+[^[:space:]]+[[:space:]]+/ &&
                        $3 ~ /^([0-9]+\/[0-9]+|ok|-)$/ && $4 ~ /^[0-9]+s$/
                }
                listed && /failed:/ {
                    for(i=1;i<=NF;i++) if($i=="failed:"){
                        n=split($(i+1),a,","); for(j=1;j<=n;j++) print "fail " a[j]; break
                    }
                }
                listed && /skipped:/ {
                    for(i=1;i<=NF;i++) if($i=="skipped:"){
                        n=split($(i+1),a,","); for(j=1;j<=n;j++) print "skip " a[j]; break
                    }
                }'
        done < <(logs_of "$1")
        suite_runs "$1" "$what"
    } | sort -u
}

# The entries of a baseline, one a line: `<kind> <test> <expires> <yes|no: a reason>`, the expiry `-` when there is
# none and `!<what is written>` when it is no day of the calendar. The placeholder `record` writes is no reason.
entries() {
    awk -v placeholder="$PLACEHOLDER" '
        # YYYY-MM-DD and a day that exists: no 2026-13-45, no 2026-04-31, 29 February in leap years only
        function a_day(d,    year, month, day, last) {
            if (d !~ /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]$/) return 0
            year = substr(d, 1, 4) + 0; month = substr(d, 6, 2) + 0; day = substr(d, 9, 2) + 0
            if (month < 1 || month > 12) return 0
            last = month == 2 ? 28 : month == 4 || month == 6 || month == 9 || month == 11 ? 30 : 31
            if (month == 2 && (year % 4 == 0 && year % 100 != 0 || year % 400 == 0)) last = 29
            return day >= 1 && day <= last
        }
        /^[[:space:]]*(#|$)/ { next }
        {
            line = $0; reason = ""
            hash = index(line, "#")
            if (hash) { reason = substr(line, hash + 1); line = substr(line, 1, hash - 1) }
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", reason)
            if (reason == placeholder) reason = ""
            $0 = line
            expires = "-"
            for (i = 3; i <= NF; i++) if ($i ~ /^expires=/) expires = substr($i, 9)
            if (expires != "-" && !a_day(expires)) expires = "!" expires
            print $1, $2, expires, (reason == "" ? "no" : "yes")
        }' "$1"
}

# Whether $1 is a day of the calendar, YYYY-MM-DD: what date reads it as, written back the same way.
is_day() {
    [[ $(date -d "$1" +%F 2>/dev/null) == "$1" ]]
}

# The baseline of a soak directory: the image its device reported (config.json, `build ... <image>/<opt> ...`),
# less the variant - known/<backend>.txt, known/wired.txt for the W5500 images that have no prefix.
soak_baseline() {
    local image backend
    [[ -f $1/config.json ]] || return 1
    image=$(python3 -c '
import json, re, sys
status = json.load(open(sys.argv[1])).get("device", {}).get("status", "")
named = re.search(r"^build .*\s([A-Za-z0-9_]+)/[A-Za-z0-9_]+\s", status, re.M)
print(named.group(1) if named else "")' "$1/config.json") || return 1
    [[ -n $image ]] || return 1
    backend=$(printf '%s\n' "$image" | sed -E 's/(^|_)(debug|release|release_log|sanitize)$//')
    printf '%s/known/%s.txt\n' "$HERE" "${backend:-wired}"
}

check() {
    local log=$1 baseline=$2 today=$3
    has_logs "$log" || {
        echo "expect.sh: nothing to read in $log (no such file, or a directory without a *.log)" >&2
        return 2
    }
    [ -f "$baseline" ] || {
        echo "expect.sh: no baseline at $baseline" >&2
        echo "  create one:  $0 record $log > $baseline" >&2
        return 2
    }
    local all latest excused expired distant no_day undated unreasoned seen passed new gone now
    all=$(entries "$baseline")
    # dates compare as text once they are days of the calendar (a `!` or `-` is none)
    latest=$(date -d "$today +$HORIZON_DAYS days" +%F)
    excused=$(awk -v today="$today" -v latest="$latest" '
        NF && $3 ~ /^[0-9]/ && $3 >= today && $3 <= latest && $4 == "yes" { print $1, $2 }' <<<"$all" | sort -u)
    expired=$(awk -v today="$today" 'NF && $3 ~ /^[0-9]/ && $3 < today { print $1, $2, "(expired " $3 ")" }' <<<"$all")
    distant=$(awk -v latest="$latest" 'NF && $3 ~ /^[0-9]/ && $3 > latest { print $1, $2, "(expires " $3 ")" }' \
        <<<"$all")
    no_day=$(awk 'NF && $3 ~ /^!/ { print $1, $2, "(expires=" substr($3, 2) ")" }' <<<"$all")
    undated=$(awk 'NF && $3 == "-" { print $1, $2 }' <<<"$all")
    unreasoned=$(awk 'NF && $4 == "no" { print $1, $2 }' <<<"$all")
    seen=$(extract "$log")
    passed=$(extract "$log" pass)

    new=$(comm -13 <(printf '%s\n' "$excused") <(printf '%s\n' "$seen") | grep . || true)
    # Every entry whose case passed somewhere in what was read and failed or skipped nowhere: it runs now.
    now=$(awk -v ran="$(tr '\n' ' ' <<<"$passed")" -v bad="$(awk '{ print $2 }' <<<"$seen" | tr '\n' ' ')" '
        BEGIN { n = split(ran, a, " "); for (i = 1; i <= n; i++) passed[a[i]] = 1
                n = split(bad, a, " "); for (i = 1; i <= n; i++) failed[a[i]] = 1 }
        ($2 in passed) && !($2 in failed) { print $1, $2 }' <<<"$all" | sort -u)
    gone=$(comm -23 <(printf '%s\n' "$excused") <(printf '%s\n' "$seen") | comm -23 - <(printf '%s\n' "$now") |
        grep . || true)

    local rc=0
    if [ -n "$new" ]; then
        echo "${RED}NEW - not in the baseline, or its entry excuses nothing:${OFF}"
        printf '%s\n' "$new" | sed 's/^/  /'
        rc=1
    fi
    said() { # <colour> <heading> <entries>: the heading and the entries, when there are any
        [ -n "$3" ] || return 1
        echo "$1$2${OFF}"
        printf '%s\n' "$3" | sed 's/^/  /'
    }
    said "$RED" "EXPIRED - the date is past; re-run the case, fix it, or decide again with a new date:" \
        "$expired" && rc=1
    said "$RED" "TOO FAR - expires more than $HORIZON_DAYS days after $today (after $latest); decide again sooner:" \
        "$distant" && rc=1
    said "$RED" "NOT A DATE - expires= names no day of the calendar (YYYY-MM-DD):" "$no_day" && rc=1
    said "$RED" "NO EXPIRY - an entry needs expires=YYYY-MM-DD:" "$undated" && rc=1
    said "$RED" "NO REASON - an entry needs a # comment saying why (\"$PLACEHOLDER\" is none):" "$unreasoned" && rc=1
    if [ -n "$now" ]; then
        echo "${GREEN}RUNS NOW - passed in what was read, failed or skipped nowhere: delete the entry${OFF}"
        printf '%s\n' "$now" | sed 's/^/  /'
    fi
    if [ -n "$gone" ]; then
        # "NOT SEEN", not "FIXED", and the difference matters.
        #
        # A baseline entry missing from a log means one of two things: the test
        # started passing, or the test never ran - because the log covers only
        # some suites, or the device died before reaching it. Calling both
        # "fixed" invites someone to delete an entry for a test nobody has
        # exercised, which is how a known failure quietly stops being known.
        # A pass in the log is the one that says which (RUNS NOW, above).
        echo "${YELLOW}NOT SEEN in this log:${OFF}"
        printf '%s\n' "$gone" | sed 's/^/  /'
        echo "  ${DIM}Neither failed nor passed here: run its suite before removing the entry.${OFF}"
    fi
    local n
    n=$(printf '%s\n' "$excused" | grep -c . || true)
    [ $rc -eq 0 ] && [ -z "$now$gone" ] && echo "${GREEN}no deviations${OFF} ${DIM}($n known, still outstanding)${OFF}"
    return $rc
}

# The reading against made-up logs and baselines, on a fixed day: exit 0, or 1 with a line a failure.
self_test() {
    local failures=0 out rc
    # not local: the trap runs after this function is gone
    dir=$(mktemp -d)
    trap 'rm -rf "$dir"' EXIT
    expect_in() { # <what> <text> <wanted line>
        if ! grep -qxF -- "$3" <<<"$2"; then
            echo "expect.sh: $1: no line '$3' in:" && sed 's/^/    /' <<<"$2"
            failures=$((failures + 1))
        fi
    }
    expect_not_in() {
        if grep -qF -- "$3" <<<"$2"; then
            echo "expect.sh: $1: '$3' should not be there:" && sed 's/^/    /' <<<"$2"
            failures=$((failures + 1))
        fi
    }
    expect_rc() {
        if [ "$2" != "$3" ]; then
            echo "expect.sh: $1: exit status $2, expected $3"
            failures=$((failures + 1))
        fi
    }
    # The entries under one heading of check's output, by the heading's first two words, sorted and on one line.
    section() {
        awk -v head="$1" '/^[A-Z]/ { on = ($1 " " $2 == head); next } on && /^  [a-z]/ { sub(/^  /, ""); print }' \
            <<<"$2" | sort | paste -sd '|'
    }
    expect_section() { # <heading> <output> <entries, |-separated, sorted>
        if [ "$(section "$1" "$2")" != "$3" ]; then
            echo "expect.sh: under $1: '$(section "$1" "$2")', expected '$3'"
            failures=$((failures + 1))
        fi
    }

    mkdir -p "$dir/soak/cycle001" "$dir/soak/cycle002" "$dir/known"
    # a battery: colours as the suites print them, the roll-up of ALL SUITES that is not read
    printf '%s\n' $'  [\033[31mFAIL\033[0m] still-broken    reason' \
        $'  [\033[33mSKIP\033[0m] expired-skip   no prefix' \
        $'  [\033[32mPASS\033[0m] fixed-skip      works now' '  [PASS] still-broken-elsewhere  ok' \
        '  [FAIL] undated-fail' '  [FAIL] reasonless' '===== ALL SUITES' '  [FAIL] slaac' \
        >"$dir/soak/cycle001/slaac.log"
    printf '%s\n' '  [FAIL] still-broken-elsewhere   once' >"$dir/soak/cycle002/dhcp.log"
    cat >"$dir/known/t1s.txt" <<'EOF'
# a baseline
fail still-broken            expires=2026-12-31  # known, still failing: no deviation
skip expired-skip            expires=2026-12-02  # the day before: excuses nothing
skip fixed-skip              expires=2027-01-01  # its case passes now
fail still-broken-elsewhere  expires=2027-01-01  # passed in one cycle, failed in the other: still known
fail never-ran               expires=2026-12-03  # the last day it excuses: not seen
fail undated-fail                                # no date
fail reasonless              expires=2027-01-01
EOF
    check "$dir/soak" "$dir/known/t1s.txt" 2026-12-03 >"$dir/out"
    rc=$?
    out=$(sed 's/\x1b\[[0-9;]*m//g' "$dir/out")
    expect_rc 'a baseline with debts' "$rc" 1
    # an expired entry, one without a date and one without a reason excuse nothing; a known failure still failing
    # and one that failed in one log of the directory are no deviation; the roll-up of ALL SUITES is not read
    expect_section 'NEW -' "$out" 'fail reasonless|fail undated-fail|skip expired-skip'
    expect_section 'EXPIRED -' "$out" 'skip expired-skip (expired 2026-12-02)'
    expect_section 'NO EXPIRY' "$out" 'fail undated-fail'
    expect_section 'NO REASON' "$out" 'fail reasonless'
    expect_section 'RUNS NOW' "$out" 'skip fixed-skip'
    expect_section 'NOT SEEN' "$out" 'fail never-ran'
    # the sections, in order: what fails, what the baseline owes, what runs now, what was not seen
    [ "$(grep -E '^[A-Z]' <<<"$out" | awk '{print $1}' | tr '\n' ' ')" = 'NEW EXPIRED NO NO RUNS NOT ' ] || {
        echo "expect.sh: the sections: $(grep -E '^[A-Z]' <<<"$out" | awk '{print $1}' | tr '\n' ' ')"
        failures=$((failures + 1))
    }

    # a soak's own baseline, by the image its device reported
    local build='build rp2350_template(0.1.0+abc 2026-12-02 15:53:53'
    printf '{"device": {"status": "ipv4 10.43.0.2\\n%s t1s_sanitize/size Clang)\\nend"}}' "$build" \
        >"$dir/soak/config.json"
    local here=$HERE
    HERE=$dir
    expect_in 'the baseline of a soak' "$(soak_baseline "$dir/soak")" "$dir/known/t1s.txt"
    printf '{"device": {"status": "%s release_log/size Clang)\\nend"}}' "$build" >"$dir/soak/config.json"
    expect_in 'the wired image has no prefix' "$(soak_baseline "$dir/soak")" "$dir/known/wired.txt"
    HERE=$here

    # a clean battery against a baseline that is all in order
    printf '%s\n' 'fail still-broken  expires=2026-12-31  # known' >"$dir/known/clean.txt"
    check "$dir/soak/cycle001/slaac.log" "$dir/known/clean.txt" 2026-12-31 >"$dir/out"
    rc=$?
    out=$(sed 's/\x1b\[[0-9;]*m//g' "$dir/out")
    expect_rc 'still within its date' "$rc" 1 # the battery has an undated-fail and an expired-skip of its own
    expect_not_in 'still within its date' "$out" 'still-broken'
    out=$(check "$dir/soak/cycle001/slaac.log" "$dir/known/clean.txt" 2027-01-01 | sed 's/\x1b\[[0-9;]*m//g')
    expect_in 'a day after its date' "$out" '  fail still-broken (expired 2026-12-31)'
    printf '%s\n' '  [FAIL] still-broken' '  [PASS] other' >"$dir/clean.log"
    check "$dir/clean.log" "$dir/known/clean.txt" 2026-12-03 >"$dir/out"
    rc=$?
    out=$(sed 's/\x1b\[[0-9;]*m//g' "$dir/out")
    expect_rc 'no deviations' "$rc" 0
    expect_in 'no deviations' "$out" 'no deviations (1 known, still outstanding)'
    # an expiry alone is a debt: the case did not run, nothing else is wrong
    printf '%s\n' 'fail not-run-here  expires=2026-12-01  # known' >"$dir/known/lapsed.txt"
    printf '%s\n' '  [PASS] other' >"$dir/other.log"
    check "$dir/other.log" "$dir/known/lapsed.txt" 2026-12-03 >"$dir/out"
    rc=$?
    out=$(sed 's/\x1b\[[0-9;]*m//g' "$dir/out")
    expect_rc 'an expired entry alone' "$rc" 1
    expect_section 'EXPIRED -' "$out" 'fail not-run-here (expired 2026-12-01)'
    # a baseline of comments only (known/ch390.txt)
    printf '%s\n' '# Empty until the first clean battery on the board.' >"$dir/known/empty.txt"
    printf '%s\n' '  [PASS] other' >"$dir/clean.log"
    check "$dir/clean.log" "$dir/known/empty.txt" 2026-12-03 >"$dir/out"
    rc=$?
    out=$(sed 's/\x1b\[[0-9;]*m//g' "$dir/out")
    expect_rc 'an empty baseline' "$rc" 0
    expect_in 'an empty baseline' "$out" 'no deviations (0 known, still outstanding)'

    # what read nothing says nothing: a mistyped log, a directory without one
    check "$dir/no-such.log" "$dir/known/empty.txt" 2026-12-03 >/dev/null 2>&1
    expect_rc 'a log that is not there' "$?" 2
    mkdir -p "$dir/empty-soak"
    check "$dir/empty-soak" "$dir/known/empty.txt" 2026-12-03 >/dev/null 2>&1
    expect_rc 'a directory without a log' "$?" 2

    # "failed:" and "skipped:" in a message name no test (the lines as the suites print them); the lists on the line
    # soak.py prints a run do
    mkdir -p "$dir/words"
    printf '%s\n' '  [SKIP] tx_drop          skipped: the device restarted during the test - re-run this one' \
        '        upload verification connection failed: [Errno 104] Connection reset by peer' \
        '    skipped: dhcpd not compiled in (set Traits::DhcpServerControl = true)' >"$dir/words/faults.log"
    printf '%s\n' '  [FAIL] full-duplex        connect failed: ConnectionRefusedError' >"$dir/words/scenarios.log"
    [ "$(extract "$dir/words" | paste -sd '|')" = 'fail full-duplex|skip tx_drop' ] || {
        echo "expect.sh: words of a message read as tests: '$(extract "$dir/words" | paste -sd '|')'"
        failures=$((failures + 1))
    }
    printf '%s\n' $'  [\033[31mFAIL\033[0m] services   34/35   69s   \033[31mfailed: sntp/sample,dns/answer\033[0m' \
        $'  [\033[31mFAIL\033[0m] faults       8/9  217s   \033[33mskipped: tx_drop\033[0m' \
        $'  [\033[32mpass\033[0m] slaac         ok   40s   \033[33mskipped: ra-contents\033[0m' >"$dir/soak.out"
    [ "$(extract "$dir/soak.out" | paste -sd '|')" = \
        'fail dns/answer|fail faults|fail services|fail sntp/sample|skip ra-contents|skip tx_drop' ] || {
        echo "expect.sh: the lists of soak.py's lines: '$(extract "$dir/soak.out" | paste -sd '|')'"
        failures=$((failures + 1))
    }

    # a soak's suite runs that failed with no test line (results.jsonl): a suite of its own; one a test line
    # explains, or that could not run whole on the image, not
    mkdir -p "$dir/suites/cycle001"
    printf '%s\n' '  FAIL: TCP throughput collapsed over the run' >"$dir/suites/cycle001/mixed.log"
    printf '%s\n' '  [SKIP] tx_drop  skipped: the device restarted' >"$dir/suites/cycle001/faults.log"
    printf '%s\n' '  [FAIL] slow-reader  no answer' >"$dir/suites/cycle001/scenarios.log"
    printf '%s\n' '    [skip] dhcpd not compiled in' >"$dir/suites/cycle001/dhcp.log"
    # (a timed-out run fails as a suite whatever its tests said or its exit status; a line that is no JSON is passed
    # over)
    printf '%s\n' '{"kind": "run", "suite": "mixed", "rc": 1, "ok": false, "tests": []}' \
        '{"kind": "run", "suite": "faults", "rc": 1, "ok": false, "tests": [{"name": "tx_drop", "verdict": "SKIP"}]}' \
        '{"kind": "run", "suite": "scenarios", "ok": false, "timed_out": true, "tests": [{"verdict": "FAIL"}]}' \
        '{"kind": "run", "suite": "dhcp", "rc": 3, "ok": false, "tests": []}' \
        '{"kind": "run", "suite": "raw", "rc": 3, "ok": false, "timed_out": true, "tests": []}' \
        '{"kind": "run", "suite": "services", "rc": 0, "ok": true, "tests": []}' '{"kind": "cycle"}' 'not JSON' \
        >"$dir/suites/results.jsonl"
    [ "$(extract "$dir/suites" | paste -sd '|')" = \
        'fail mixed|fail raw|fail scenarios|fail slow-reader|skip tx_drop' ] || {
        echo "expect.sh: a soak's suite runs: '$(extract "$dir/suites" | paste -sd '|')'"
        failures=$((failures + 1))
    }
    printf '%s\n' 'skip tx_drop  expires=2026-12-31  # known' 'fail services  expires=2026-12-31  # once' \
        'fail dhcp  expires=2026-12-31  # never whole' >"$dir/known/suites.txt"
    out=$(check "$dir/suites" "$dir/known/suites.txt" 2026-12-03 | sed 's/\x1b\[[0-9;]*m//g')
    expect_section 'NEW -' "$out" 'fail mixed|fail raw|fail scenarios|fail slow-reader'
    # a suite's entry runs now when the suite passed (services); one that could not run whole did not (dhcp)
    expect_section 'RUNS NOW' "$out" 'fail services'
    expect_section 'NOT SEEN' "$out" 'fail dhcp'

    # what `record` writes is no reason: a recorded baseline excuses nothing until someone says why
    printf '%s\n' '  [FAIL] still-broken' '  [PASS] other' >"$dir/recorded.log"
    bash "${BASH_SOURCE[0]}" record "$dir/recorded.log" --today 2026-12-03 >"$dir/known/recorded.txt"
    expect_in 'record writes the placeholder' "$(grep -v '^#' "$dir/known/recorded.txt")" \
        "fail still-broken  expires=2026-12-31  # $PLACEHOLDER"
    check "$dir/recorded.log" "$dir/known/recorded.txt" 2026-12-03 >"$dir/out"
    rc=$?
    out=$(sed 's/\x1b\[[0-9;]*m//g' "$dir/out")
    expect_rc 'a recorded baseline' "$rc" 1
    expect_section 'NEW -' "$out" 'fail still-broken'
    expect_section 'NO REASON' "$out" 'fail still-broken'
    # ...but a reason written after it is one
    printf '%s\n' "fail still-broken  expires=2026-12-31  # $PLACEHOLDER the v6 pool, see TODO.md" \
        >"$dir/known/answered.txt"
    out=$(check "$dir/recorded.log" "$dir/known/answered.txt" 2026-12-03 | sed 's/\x1b\[[0-9;]*m//g')
    expect_in 'a reason after the placeholder' "$out" 'no deviations (1 known, still outstanding)'

    # an expiry at most 90 days after the day of the check (2026-12-03: 2027-03-03); a date that is no day of the
    # calendar is none, a leap day is one
    printf '%s\n' '  [FAIL] at-the-horizon' '  [FAIL] past-the-horizon' '  [FAIL] month-13' '  [FAIL] april-31' \
        '  [FAIL] feb-29-2027' '  [FAIL] feb-29-2028' '  [FAIL] feb-29-2024' '  [FAIL] no-number' '  [FAIL] day-0' \
        '  [FAIL] feb-29-2100' '  [FAIL] feb-29-2000' '  [FAIL] thirteenth-month' '  [FAIL] month-0' >"$dir/dates.log"
    printf '%s\n' 'fail at-the-horizon    expires=2027-03-03  # the 90th day: still excused' \
        'fail past-the-horizon  expires=2027-03-04  # the 91st: too far' \
        'fail month-13          expires=2026-13-45  # no such month' \
        'fail april-31          expires=2026-04-31  # no such day' \
        'fail feb-29-2027       expires=2027-02-29  # no leap year' \
        'fail feb-29-2028       expires=2028-02-29  # a day, but too far' \
        'fail feb-29-2024       expires=2024-02-29  # a day, and past' \
        'fail no-number         expires=soon        # no date at all' \
        'fail day-0             expires=2026-12-00  # no day 0' \
        'fail feb-29-2100       expires=2100-02-29  # a hundred years leap only by 400' \
        'fail feb-29-2000       expires=2000-02-29  # ...which 2000 is: a day, and past' \
        'fail thirteenth-month  expires=2026-13-01  # a day of no month' \
        'fail month-0           expires=2026-00-10  # no month 0' >"$dir/known/dates.txt"
    check "$dir/dates.log" "$dir/known/dates.txt" 2026-12-03 >"$dir/out"
    rc=$?
    out=$(sed 's/\x1b\[[0-9;]*m//g' "$dir/out")
    expect_rc 'expiry dates' "$rc" 1
    expect_section 'NEW -' "$out" "$(printf '%s|' 'fail april-31' 'fail day-0' 'fail feb-29-2000' 'fail feb-29-2024' \
        'fail feb-29-2027' 'fail feb-29-2028' 'fail feb-29-2100' 'fail month-0' 'fail month-13' \
        'fail no-number' 'fail past-the-horizon' 'fail thirteenth-month' | sed 's/|$//')"
    expect_section 'TOO FAR' "$out" 'fail feb-29-2028 (expires 2028-02-29)|fail past-the-horizon (expires 2027-03-04)'
    expect_section 'NOT A' "$out" "$(printf '%s|' 'fail april-31 (expires=2026-04-31)' 'fail day-0 (expires=2026-12-00)' \
        'fail feb-29-2027 (expires=2027-02-29)' 'fail feb-29-2100 (expires=2100-02-29)' \
        'fail month-0 (expires=2026-00-10)' 'fail month-13 (expires=2026-13-45)' \
        'fail no-number (expires=soon)' 'fail thirteenth-month (expires=2026-13-01)' | sed 's/|$//')"
    expect_section 'EXPIRED -' "$out" 'fail feb-29-2000 (expired 2000-02-29)|fail feb-29-2024 (expired 2024-02-29)'
    expect_section 'NO EXPIRY' "$out" ''
    [ "$(grep -E '^[A-Z]' <<<"$out" | awk '{print $1}' | tr '\n' ' ')" = 'NEW EXPIRED TOO NOT ' ] || {
        echo "expect.sh: the sections of the dates: $(grep -E '^[A-Z]' <<<"$out" | awk '{print $1}' | tr '\n' ' ')"
        failures=$((failures + 1))
    }

    # each of the two alone is a debt the baseline owes, as an expired entry is
    printf '%s\n' 'fail not-run-here  expires=2027-06-01  # known' >"$dir/known/distant.txt"
    check "$dir/other.log" "$dir/known/distant.txt" 2026-12-03 >/dev/null
    expect_rc 'an entry too far ahead alone' "$?" 1
    printf '%s\n' 'fail not-run-here  expires=2026-02-30  # known' >"$dir/known/no-day.txt"
    check "$dir/other.log" "$dir/known/no-day.txt" 2026-12-03 >/dev/null
    expect_rc 'an entry with no day alone' "$?" 1

    # --today is a day of the calendar too, or the call is refused
    local day
    for day in 2026-13-45 2026-02-30 2026-1-5 tomorrow ''; do
        bash "${BASH_SOURCE[0]}" check "$dir/clean.log" "$dir/known/clean.txt" --today "$day" >/dev/null 2>&1
        expect_rc "--today '$day'" "$?" 2
    done
    # a leap day is judged: still-broken's entry expired on 2026-12-31
    bash "${BASH_SOURCE[0]}" check "$dir/clean.log" "$dir/known/clean.txt" --today 2028-02-29 >/dev/null 2>&1
    expect_rc '--today a leap day' "$?" 1

    echo "expect.sh: $([ $failures -eq 0 ] && echo ok || echo "FAILED ($failures)")"
    [ $failures -eq 0 ]
}

today=$(date +%F)
args=()
while [[ $# -gt 0 ]]; do
    case "$1" in
    --today)
        today=${2-}
        is_day "$today" || {
            echo "expect.sh: --today takes a day of the calendar, YYYY-MM-DD, not '$today'" >&2
            exit 2
        }
        shift 2
        ;;
    *)
        args+=("$1")
        shift
        ;;
    esac
done
set -- "${args[@]+"${args[@]}"}"
mode=${1:-}

case "$mode" in
self-test)
    self_test
    exit
    ;;
record)
    log=${2:?need a log}
    has_logs "$log" || {
        echo "expect.sh: nothing to read in $log (no such file, or a directory without a *.log)" >&2
        exit 2
    }
    echo "# Known failures and skips. One per line, with the REASON - an entry"
    echo "# without one is a habit, not a decision - and the day it expires, at"
    echo "# most $HORIZON_DAYS days ahead. Replace every '$PLACEHOLDER' with the"
    echo "# reason: until then the entry excuses nothing. Delete an entry when it is"
    echo "# fixed; expect.sh will tell you when that happens."
    extract "$log" | sed "s/\$/  expires=$(date -d "$today +28 days" +%F)  # $PLACEHOLDER/"
    ;;
check)
    log=${2:?need a log, or a soak directory}
    baseline=${3:-}
    if [[ -z $baseline ]] && has_logs "$log"; then
        baseline=$(soak_baseline "$log") || {
            echo "expect.sh: name the baseline (scripts/known/<board>.txt); only a soak directory says its image" >&2
            exit 2
        }
    fi
    check "$log" "$baseline" "$today"
    exit
    ;;
*)
    sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
