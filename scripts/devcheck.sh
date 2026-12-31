#!/usr/bin/env bash
# The whole cycle, in one command: host checks, build, flash through the target's
# log printer, PROVE the device is running what was just built, run the device suites,
# read what the device logged.
#
# The host checks are docs + unit tests + fuzz replay, run through
# ./scripts/run_host_checks.sh - see kvasir_devices docs/Net/Testing.md.
#
#   ./scripts/devcheck.sh                       # release_log, everything
#   ./scripts/devcheck.sh wifi_release_log      # a different target
#   ./scripts/devcheck.sh wifi_release_log --wifi-credentials ~/.config/kvasir/wiznet_wifi.conf  # its networks
#   ./scripts/devcheck.sh release_log --skip-host
#   ./scripts/devcheck.sh release_log --only services,faults
#   ./scripts/devcheck.sh release_log --quick
#   ./scripts/devcheck.sh release_log --no-sanitize   # skip the UBSan pass
#   ./scripts/devcheck.sh release_log --jlink <nickname, serial or ip:address>   # not the tree's probe
#   ./scripts/devcheck.sh self-test             # this script's own checks: a made-up tree, no board
#
# WHY THIS EXISTS
#
# Every step here already existed as its own command, and the cycle was run by
# hand. That is exactly how the same mistake kept happening: a flash fails,
# `devcycle.sh` correctly prints FLASH FAILED and exits non-zero, the exit code
# is not looked at, `run_all.sh` runs against the PREVIOUS image still in
# flash, and five green suites certify a binary that was never programmed.
#
# The docs warn about it and a memory warns about it, and it happened anyway.
# So the warning is now a script: every step checks its exit code, and the
# device has to prove its identity before a single test runs.
#
# THE PROOF. `status` on the admin port reports `build`, which carries the
# build timestamp and therefore changes on every build. The expected value is
# read out of the .elf that was just linked, and the device has to report that
# exact string. Nothing else is accepted - not "the flash command exited 0",
# not "the device answers", not "the version looks about right".
#
# THE PROBE is the one the tree names for the target (CMakeLists.txt, `just set-probe`), or --jlink's for this call.
# devcycle.sh flashes through the target's printer (kvasir_bench.py cycle), and that printer - with its log file -
# outlives the flash. So nothing here stops or kills a printer, another session's board is refused (exit 4;
# --take-over), and "the device's log since the flash" is read from the printer's history behind kvasir_bench's flash
# mark, never from "the files touched since".
#
# The flash itself is still devcycle.sh: one copy of that logic, which is what
# stops the two drifting apart. Everything around it is here.
#
# WHAT THE DEVICE SAID IS ALWAYS READ. With the image flashed and its printer up, no failure ends the run before the
# device's own log was judged ("what the device reported": UB, an assertion, a panic, a fault, and device_health.py's
# account): a run that failed is the one whose panic matters. It then ends with every step that failed, by name.
#
# Exit status is 0 only if every step passed.
#
# THE BRACES. Everything below is one { ... } group ending in `exit`. bash
# reads a script as it runs it, so an edit to this file during a run - a
# battery takes 40 minutes, and the file is in the working tree - resumed the
# running copy at its old byte offset in the new text: every suite green, then
# "line 352: rintf: command not found" and exit 127 (2026-11-04). A group is
# parsed whole before any of it runs, and the `exit` keeps bash from reading
# the file again afterwards. The nested runs below start the file afresh, so
# they get the new text, whole. Keep new code inside the braces.
{

    set -u -o pipefail

    REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
    # BUILD_DIR overrides the build tree (default $REPO/build) so a second toolchain
    # configuration - e.g. the arm_gcc experiment of 2026-08-28 - gets the same
    # proof-of-identity cycle instead of a hand-run flash.
    BUILD_DIR=${BUILD_DIR:-$REPO/build}
    TARGET=${1:-release_log}
    shift || true

    HOST_TESTS=1
    SANITIZE_PASS=1
    SUITE_ARGS=()
    BENCH_ARGS=() # kvasir_bench's, for the flash
    while [[ $# -gt 0 ]]; do
        case "$1" in
        --skip-host)
            HOST_TESTS=0
            shift
            ;;
        --only)
            SUITE_ARGS+=(--only "$2")
            shift 2
            ;;
        --skip)
            SUITE_ARGS+=(--skip "$2")
            shift 2
            ;;
        --quick)
            SUITE_ARGS+=(--quick)
            # The fast inner loop skips the second flash-and-run: --quick exists
            # precisely to get an answer in minutes.
            SANITIZE_PASS=0
            shift
            ;;
        --no-sanitize)
            SANITIZE_PASS=0
            shift
            ;;
        --wifi-credentials)
            # mode 600 (scripts/wifi_settings.py): run_all.sh gives a radio board its networks from it before the
            # suites, and ap / dhcp-client join the board's access point with it. Handed on as it is, to the
            # sanitizer pass's devcheck too; never a value on a command line or in a log.
            SUITE_ARGS+=(--wifi-credentials "$2")
            shift 2
            ;;
        --jlink)
            BENCH_ARGS+=(--jlink "$2")
            shift 2
            ;;
        --take-over)
            BENCH_ARGS+=(--take-over)
            shift
            ;;
        *)
            echo "unknown argument: $1" >&2
            exit 2
            ;;
        esac
    done

    RED=$'\033[31m'
    GREEN=$'\033[32m'
    YELLOW=$'\033[33m'
    RESET=$'\033[0m'
    STEP=0

    step() {
        STEP=$((STEP + 1))
        printf '\n%s=== %d. %s ===%s\n' "$YELLOW" "$STEP" "$1" "$RESET"
    }

    # The steps that failed so far, as they are said at the end.
    FAILED_STEPS=()
    failed_step() {
        FAILED_STEPS+=("FAILED at step $STEP: $1")
    }

    # The end of a run in which a step failed: every one of them, and exit 1.
    end_failed() {
        local failure
        printf '\n' >&2
        for failure in "${FAILED_STEPS[@]}"; do
            printf '%s%s%s\n' "$RED" "$failure" "$RESET" >&2
        done
        exit 1
    }

    die() {
        failed_step "$1"
        end_failed
    }

    # What the device reported since the flash, as a step of its own. device_health.py's account (reboots, faults,
    # whether it still transmits) is for the reader; the verdict is device_verdict's.
    device_report() {
        step "what the device reported"
        BUILD_DIR=$BUILD_DIR python3 -B "$REPO/scripts/device_health.py" --target "$TARGET" \
            --since "$(($(date +%s) - flashed_at))s" | sed 's/^/  /'
        device_verdict "$TARGET" "$flashed_at" ||
            failed_step "the device reported a failure of its own - whatever the suites said"
    }

    # die, for a failure with the image on the board: its own report comes first.
    die_reported() {
        failed_step "$1"
        device_report
        end_failed
    }

    # What the device itself reported while the suites ran: 0 = nothing, 1 = something (printed).
    #
    #     device_verdict <target> <since: epoch seconds>
    #
    # Three kinds of line, in the device's WHOLE log since `since`:
    #   UB:                         a UBSan report (Kvasir_SDK ubsan.hpp) - the run goes on
    #   libc/libc++ assert(         the C++ library's hardening (a sanitize image has it in debug mode) - the run ENDS
    #   ended in a panic / a fault  the boot report of the run after one that died
    #
    # THE WHOLE LOG is the printer's own file under rtt_log/<target>/. Until 2026-11-15 this read build/test_logs/
    # only, which holds the windows run_all.sh saves: suites that failed or had a silence. A report inside a suite
    # that passed without a silence was never read. And it looked for `UB:` alone: on that day a `span::first` past
    # its end stopped a ch390_sanitize image in the raw suite's IGMP flood, the board was back two seconds later,
    # the suite's own "recovered" check passed and the battery was ALL GREEN - twice the wrong answer, because a
    # release image does not stop there, it writes past the buffer.
    #
    # THE PRINTER is not restarted by a flash, and its file goes on: "the files touched since the
    # flash" hold every run of that printer, so a UB line of an earlier run failed each clean run after it. So the
    # lines come from the printer's history behind the mark kvasir_bench set at the flash (kvasir-probe.sh
    # probe_log_since_flash). Only when no printer serves the target any more, or its history has dropped lines
    # since, the files are read - whole, and said: that can fail a clean run, never pass a bad one.
    REPORTS='UB:|libc/libc\+\+ assert\(|ended in a (panic|fault)'
    device_verdict() {
        local target=$1 since=$2 files hits out
        if out=$(probe_log_since_flash "$target" "$REPORTS") && [[ $(tail -n 1 <<<"$out") != *"no longer held"* ]]; then
            hits=$(sed '$d' <<<"$out" | sort -u | head -20)
            if [[ -n $hits ]]; then
                printf '%s  the device reported:%s\n' "$RED" "$RESET"
                printf '%s\n' "$hits" | cut -c1-400 | sed 's/^/    /'
                return 1
            fi
            printf '  %sno UB report, no assertion, no panic and no fault in the log of %s since the flash%s\n' \
                "$GREEN" "$target" "$RESET"
            return 0
        fi
        printf '  %sno printer holds the whole log of %s since the flash: its log files are read whole, and they hold\n' \
            "$YELLOW" "$target"
        printf '  the runs before this one too - a report found there may be an earlier run'"'"'s%s\n' "$RESET"
        files=$(find "$BUILD_DIR/rtt_log/$target" "$BUILD_DIR/test_logs" -name '*.rttlog' -newermt "@$since" 2>/dev/null)
        if [[ -z $files ]]; then
            # Only `release` carries no log strings; for every other variant no log is no printer, not no news
            # (2026-11-24: the printer devcycle.sh had started was gone after the day's first flash).
            if [[ $target == *release ]]; then
                printf '  no device log since the flash (a release image has no log strings): nothing to read\n'
                return 0
            fi
            printf '%s  no device log of %s since the flash: no printer wrote one, nothing was read%s\n' \
                "$RED" "$target" "$RESET"
            return 1
        fi
        # shellcheck disable=SC2086 # the file list is meant to split
        hits=$(grep -a -h -E "$REPORTS" $files | sort -u | head -20)
        if [[ -n $hits ]]; then
            printf '%s  the device reported:%s\n' "$RED" "$RESET"
            printf '%s\n' "$hits" | cut -c1-400 | sed 's/^/    /'
            return 1
        fi
        printf '  %sno UB report, no assertion, no panic and no fault in the log of %s%s\n' "$GREEN" "$target" "$RESET"
        return 0
    }

    # What reaches the board: kvasir-probe.sh and devcycle.sh, both through kvasir_bench.py.
    # shellcheck source-path=SCRIPTDIR/.. source=kvasir-probe.sh
    source "$REPO/kvasir-probe.sh"
    DEVCYCLE="$REPO/devcycle.sh"
    SETTLE=3

    # the_probe: says which probe the target's board is on; 1, with the reason, for a tree that names none.
    the_probe() {
        probe_cycle "$TARGET" ${BENCH_ARGS+"${BENCH_ARGS[@]}"} --dry-run
    }

    # flash_target: devcycle.sh, its exit code CHECKED; once more after a failure, because a probe that was busy a
    # moment ago is a transient and not worth failing a whole run over - but only twice, so a genuinely absent board
    # fails fast. A refusal (exit 4: another session's board) is no transient: asked once. Nothing is killed between
    # the attempts: the target's printer is what the next one flashes through, and it may be a window somebody watches.
    flash_target() {
        local attempt rc
        for attempt in 1 2; do
            "$DEVCYCLE" "$TARGET" ${BENCH_ARGS+"${BENCH_ARGS[@]}"} && return 0
            rc=$?
            [[ $rc -ne 4 ]] || return 1
            printf '  %sattempt %d failed, settling and retrying%s\n' "$YELLOW" "$attempt" "$RESET"
            sleep "$SETTLE"
        done
        return 1
    }

    # `devcheck.sh self-test`: the functions above against a made-up tree - no board, no probe, no printer; cmake,
    # kvasir_bench and devcycle.sh are stand-ins, and so are pkill and pgrep, which nothing here may call.
    # run_host_checks.sh runs it.
    # Which board a target's image runs on - where devcheck looks for it - and whose weather judges its counters
    # (scripts/known/weather.txt: the image's prefix, `wired` for the W5500 images that have none). Every image of
    # CMakeLists.txt has a case of its own (image_coverage.py lists them against these patterns); a target that has
    # none is refused before any step runs. The wired and dual images once had no case and fell into a catch-all that
    # sent every target nobody named to the W5500 board's address.
    board_of() { # TARGET -> "<board> <backend>"; status 1 and the reason on stderr for one that has no board here
        case "$1" in
        t1s_*) echo "t1s t1s" ;;
        wifi_*) echo "wifi wifi" ;;
        ch390_*) echo "ch390 ch390" ;;
        dual_debug | dual_release | dual_release_log | dual_sanitize) echo "w5500 dual" ;;
        debug | release | release_log | sanitize) echo "w5500 wired" ;;
        usb_tty_*)
            echo "devcheck: $1 carries no network stack: scripts/usb_tty_test.py is its test" >&2
            return 1
            ;;
        *)
            echo "devcheck: no board for target '$1': every image needs a case of its own in board_of" >&2
            return 1
            ;;
        esac
    }

    self_test() {
        local tmp failed=0 calls served history lost
        tmp=$(mktemp -d)
        # shellcheck disable=SC2064 # expanded now: tmp is this function's
        trap "rm -rf '$tmp'" EXIT
        BUILD_DIR=$tmp/build
        mkdir -p "$BUILD_DIR/rtt_log/wifi_sanitize" "$BUILD_DIR/rtt_log/sanitize" "$BUILD_DIR/rtt_log/release"
        printf -- '--device\nRP2350_M33_0\n--backend\nprobe\n--usb_probe\nany\n' >"$BUILD_DIR/wifi_sanitize.printer_args"
        printf -- '--device\nRP2350_M33_0\n--probe\nSome J-Link\n' >"$BUILD_DIR/sanitize.printer_args"
        printf -- '--device\nRP2350_M33_0\n' >"$BUILD_DIR/release.printer_args"
        calls=$tmp/calls
        RED='' GREEN='' YELLOW='' RESET='' SETTLE=0

        # the stand-ins: what kvasir_bench answers is set per case
        served=1 history='' lost=''
        kvasir_bench() {
            echo "kvasir_bench $*" >>"$calls"
            case "$1 ${2:-}" in
            "printer status")
                [[ $served -eq 1 ]] || {
                    echo "no uc_log_printer is running"
                    return 0
                }
                echo "pid 4242  probe usb          up     10 s  $(realpath "$BUILD_DIR")/rtt_log/wifi_sanitize"
                ;;
            "log "*)
                [[ -z $history ]] || printf '%s\n' "$history"
                echo "(0 matching lines from the printer's history, the last 0 shown$lost)"
                ;;
            *) return 1 ;;
            esac
        }
        pkill() { echo "pkill $*" >>"$calls"; }
        pgrep() {
            echo "pgrep $*" >>"$calls"
            return 1
        }
        DEVCYCLE=$tmp/devcycle
        printf '#!/bin/sh\necho "devcycle $*" >>"%s"\nexit 1\n' "$calls" >"$DEVCYCLE"
        chmod +x "$DEVCYCLE"

        check() { # NAME EXPECTED-STATUS COMMAND...: the status, and - with $want / $want_not - what it printed
            local name=$1 expected=$2 out rc
            shift 2
            out=$("$@" 2>&1)
            rc=$?
            if [[ $rc -ne $expected || (-n ${want:-} && $out != *"$want"*) || (-n ${want_not:-} && $out == *"$want_not"*) ]]; then
                printf 'FAILED %s: status %d (expected %d)%s%s\n%s\n' "$name" "$rc" "$expected" \
                    "${want:+, wanted \"$want\"}" "${want_not:+, not \"$want_not\"}" "$out"
                failed=$((failed + 1))
            fi
            want='' want_not=''
        }
        local want='' want_not='' since
        since=$(($(date +%s) - 60))

        # --- the verdict: the history behind the flash mark, not the file the printer keeps writing
        echo "12:00:01 C main UB: shift exponent 40 (an EARLIER run of this printer)" >"$BUILD_DIR/rtt_log/wifi_sanitize/a.rttlog"
        want='since the flash' check "probe: an earlier run's UB line in the file does not fail this run" 0 \
            device_verdict wifi_sanitize "$since"
        grep -q -- '^kvasir_bench log .* wifi_sanitize --since-mark --grep ' "$calls" ||
            {
                echo "FAILED probe: the verdict did not ask for the log since the mark"
                failed=$((failed + 1))
            }
        history='12:09:00 C main UB: load of misaligned address'
        want='load of misaligned address' want_not='EARLIER' check "probe: a UB line since the flash fails the run" 1 \
            device_verdict wifi_sanitize "$since"
        history='12:09:00 I boot the previous run ended in a panic'
        check "probe: a panic report since the flash fails the run" 1 device_verdict wifi_sanitize "$since"
        history='' lost=', 7 lines no longer held'
        want='read whole' check "probe: a history that dropped lines is not trusted, the files are read" 1 \
            device_verdict wifi_sanitize "$since"
        lost='' served=0
        want='EARLIER' check "probe: no printer serves the target, the files are read" 1 device_verdict wifi_sanitize "$since"
        echo "12:00:01 I main all fine" >"$BUILD_DIR/rtt_log/wifi_sanitize/a.rttlog"
        want='read whole' check "probe: no printer, clean files" 0 device_verdict wifi_sanitize "$since"
        served=1

        # --- the verdict of a target no printer serves (sanitize): the files since the flash, on whatever probe
        echo "12:00:01 C main UB: signed overflow" >"$BUILD_DIR/rtt_log/sanitize/b.rttlog"
        want='signed overflow' check "files: a UB line in the log fails the run" 1 device_verdict sanitize "$since"
        echo "12:00:01 I main libc/libc++ assert(span::first)" >"$BUILD_DIR/rtt_log/sanitize/b.rttlog"
        check "files: an assertion fails the run" 1 device_verdict sanitize "$since"
        echo "12:00:01 I main all fine" >"$BUILD_DIR/rtt_log/sanitize/b.rttlog"
        check "files: a clean log" 0 device_verdict sanitize "$since"
        check "files: a log older than the flash is no log" 1 device_verdict sanitize "$(($(date +%s) + 60))"
        want='a release image has no log strings' check "files: a release image has no log" 0 device_verdict release "$since"

        # --- the flash step, on a Kvasir probe and on a J-Link: two attempts, the call's options with each, one after a
        # refusal; no printer is killed or looked for by a pattern
        local attempts
        for TARGET in wifi_sanitize sanitize; do
            for attempts in 2 1; do
                : >"$calls"
                printf '#!/bin/sh\necho "devcycle $*" >>"%s"\nexit %d\n' "$calls" $((attempts == 1 ? 4 : 1)) >"$DEVCYCLE"
                BENCH_ARGS=(--jlink 'Other J-Link')
                check "$TARGET: a flash that fails $attempts time(s) fails" 1 flash_target
                BENCH_ARGS=()
                [[ $(cat "$calls") == "$(yes "devcycle $TARGET --jlink Other J-Link" | head -n $attempts)" ]] || {
                    echo "FAILED $TARGET: not $attempts flash attempt(s) and nothing else: $(cat "$calls")"
                    failed=$((failed + 1))
                }
            done
        done
        check "the printer that serves the target runs" 0 probe_printer_serves wifi_sanitize
        check "no printer serves the target" 1 probe_printer_serves sanitize

        # --- which probe: the tree's, the call's, or a refusal before a step runs
        TARGET=wifi_sanitize
        want='--backend probe --usb_probe any' check "a target on a Kvasir probe" 0 the_probe
        TARGET=sanitize
        want='--probe Some J-Link' check "a target on a J-Link" 0 the_probe
        TARGET=release
        want='names no J-Link for its board' check "a tree that names no J-Link" 1 the_probe
        BENCH_ARGS=(--jlink 'Other J-Link')
        want='--jlink Other J-Link' check "... and a call that names one" 0 the_probe
        BENCH_ARGS=()
        # devcycle.sh itself, the same tree: refused, and no program started (a program of its own, so the stand-ins are
        # on PATH here)
        : >"$calls"
        mkdir -p "$tmp/stand"
        for lost in pkill pgrep JLinkExe cmake python3; do
            printf '#!/bin/sh\necho "%s $*" >>"%s"\nexit 1\n' "$lost" "$calls" >"$tmp/stand/$lost"
        done
        lost=''
        chmod +x "$tmp/stand"/*
        want='refused: '"$BUILD_DIR"' names no J-Link' check "devcycle: no J-Link named" 1 \
            env PATH="$tmp/stand:$PATH" BUILD_DIR="$BUILD_DIR" bash "$REPO/devcycle.sh" release
        if [[ -s $calls ]]; then
            echo "FAILED devcycle: a cycle without a J-Link went on: $(cat "$calls")"
            failed=$((failed + 1))
        fi
        # ... and a call that names one: kvasir_bench.py gets every option of it (lost, the tree's probe is flashed)
        mkdir -p "$tmp/sdk/tools" "$tmp/sdk/uc_log/tools"
        : >"$tmp/sdk/uc_log/tools/uc_log_client.py"
        echo "KVASIR_ROOT:PATH=$tmp/sdk" >"$BUILD_DIR/CMakeCache.txt"
        echo 'import sys; print(*sys.argv[1:], sep="|")' >"$tmp/sdk/tools/kvasir_bench.py"
        want="cycle|$BUILD_DIR|release|--jlink|Other J-Link|--take-over" check "devcycle: the call's options" 0 \
            env BUILD_DIR="$BUILD_DIR" bash "$REPO/devcycle.sh" release --jlink 'Other J-Link' --take-over

        # --- every image has a board, or is refused before a step runs
        want='w5500 wired' check "board_of: the wired image" 0 board_of release_log
        want='w5500 dual' check "board_of: the dual image" 0 board_of dual_sanitize
        want='ch390 ch390' check "board_of: a CH390 image" 0 board_of ch390_release
        want='no network stack' check "board_of: usb_tty is no network image" 1 board_of usb_tty_debug
        want='no board for target' check "board_of: a prefix nobody named" 1 board_of ghost_release
        want='no board for target' check "board_of: a wired name with something behind it" 1 board_of release_log2
        want="no board for target 'ghost_release'" want_not='===' \
            check "an image without a board is refused before any step" 2 bash "${BASH_SOURCE[0]}" ghost_release

        # --- a whole run, this script in a made-up repository: no failure keeps the device's own report from being
        # read, and every step that failed is named and is in the exit status. Stand-ins on PATH for what builds,
        # and talks to the board; the board's log is what $tmp/device_log holds.
        local run=$tmp/repo bin=$tmp/bin tool image='(1.0+abc 12:00:00 sanitize/O2 clang)'
        mkdir -p "$run/scripts" "$run/build" "$bin"
        cp "${BASH_SOURCE[0]}" "$REPO/scripts/device_health.py" "$REPO/scripts/device_log.py" "$run/scripts/"
        cp "$REPO/kvasir-probe.sh" "$run/"
        printf 'demo%s' "$image" >"$run/build/sanitize.elf"
        printf 'demo%s' "${image/sanitize/release_log}" >"$run/build/release_log.elf"
        # the SDK its cache names: kvasir_bench.py knows of the printer devcycle.sh left, and that one's history
        cp "$BUILD_DIR/CMakeCache.txt" "$run/build/"
        {
            printf 'import os, re, sys\ntop = "%s"\nargs = sys.argv[1:]\n' "$tmp"
            printf 'if args[0] == "log":\n'
            printf '    hits = [line for line in open(top + "/device_log") if re.search(args[args.index("--grep") + 1], line)]\n'
            printf '    print(*hits, f"({len(hits)} matching lines from the history)", sep="")\n'
            printf 'elif os.path.exists(top + "/printer"):\n'
            printf '    for target in "sanitize", "release_log":\n'
            printf '        print("pid 4242 ", os.path.realpath(top + "/repo/build/rtt_log/" + target))\n'
        } >"$tmp/sdk/tools/kvasir_bench.py"
        for tool in cmake sleep; do printf '#!/bin/sh\n' >"$bin/$tool"; done
        printf '#!/bin/sh\necho "build $(cat "%s/device_build")"\n' "$tmp" >"$bin/nc"
        {
            printf '#!/bin/sh\ntouch "%s/printer"\nmkdir -p "%s/build/rtt_log/$1"\n' "$tmp" "$run"
            printf 'cp "%s/device_log" "%s/build/rtt_log/$1/r.rttlog"\necho "$*" >>"%s/flashes"\n' "$tmp" "$run" "$tmp"
            printf 'sed -i "s,[a-z_]*/O2,$1/O2," "%s/device_build"\n' "$tmp"
        } >"$run/devcycle.sh"
        printf '#!/bin/sh\necho "suites at $1"\nexit "$(cat "%s/suites_status")"\n' "$tmp" >"$run/scripts/run_all.sh"
        # find_board.py, asked only without DEVICE_IP: an address, or what answered instead
        printf 'import sys\nprint("asked for", *sys.argv[1:], file=sys.stderr)\n%s\n' \
            'said = open("'"$tmp"'/found").read()' >"$run/scripts/find_board.py"
        printf 'print(said, file=sys.stdout if said[0].isdigit() else sys.stderr)\nsys.exit(not said[0].isdigit())\n' \
            >>"$run/scripts/find_board.py"
        echo 192.0.2.9 >"$tmp/found"
        local address=192.0.2.1 words=(sanitize --no-sanitize)
        chmod +x "$bin"/* "$run/devcycle.sh" "$run/scripts/run_all.sh"

        # LINE is in what the run prints, !LINE is not
        whole_run() { # NAME EXPECTED-STATUS SUITES-STATUS DEVICE-BUILD LOG-MESSAGE LINE...
            local name=$1 expected=$2 out rc line
            echo "$3" >"$tmp/suites_status"
            echo "demo$4" >"$tmp/device_build"
            # a minute ahead: device_health.py reads what is younger than the flash, however slow this host is
            printf '%s,0,"m.cpp",1,"f",crit,1000000000ns,"%s","m"\n' \
                "$(date -u -d '+1 minute' +%Y-%m-%dT%H:%M:%SZ)" "$5" >"$tmp/device_log"
            shift 5
            out=$(env PATH="$bin:$PATH" BUILD_DIR="$run/build" DEVICE_IP="$address" \
                bash "$run/scripts/devcheck.sh" "${words[@]}" --skip-host 2>&1)
            rc=$?
            for line in "$@"; do
                if [[ $line == !* && $out == *"${line#!}"* || $line != !* && $out != *"$line"* ]]; then
                    rc="$rc, not as wanted: \"$line\""
                fi
            done
            [[ $rc == "$expected" ]] || {
                printf 'FAILED %s: status %s (expected %d)\n%s\n' "$name" "$rc" "$expected" "$out"
                failed=$((failed + 1))
            }
        }
        local suites='FAILED at step 7: one or more device suites failed'
        local device='FAILED at step 8: the device reported a failure of its own'
        whole_run "a run: all green" 0 0 "$image" "all fine" 'ALL GREEN' 'no transmit faults logged' '!FAILED'
        whole_run "a run: a suite fails and the device reported UB" 1 1 "$image" "UB: signed overflow" \
            "$suites" "$device" 'UB: signed overflow' 'no transmit faults logged' '!ALL GREEN'
        whole_run "a run: a suite fails, the device died and came back" 1 1 "$image" \
            "the previous run ended in a panic" "$suites" "$device" 'ended in a panic'
        whole_run "a run: a suite fails, the device reported nothing" 1 1 "$image" "all fine" \
            "$suites" 'no UB report, no assertion' '!at step 8' '!ALL GREEN'
        whole_run "a run: the suites pass, the device reported UB" 1 0 "$image" "UB: signed overflow" "$device" \
            '!at step 7' '!ALL GREEN'
        whole_run "a run: another image answers, and the device's log says why" 1 0 "${image/abc/old}" \
            "the previous run ended in a panic" 'FAILED at step 6: the device is NOT running' \
            'FAILED at step 7: the device reported' 'ended in a panic'

        # the image, its sanitizer pass, the image again: each flash goes to the probe the call names
        words=(release_log --jlink 'Other J-Link' --take-over)
        : >"$tmp/flashes"
        whole_run "a run with a J-Link named" 0 0 "$image" "all fine" 'ALL GREEN'
        local flashes
        flashes=$(printf '%s --jlink Other J-Link --take-over\n' release_log sanitize release_log)
        [[ $(cat "$tmp/flashes") == "$flashes" ]] || {
            echo "FAILED a run with a J-Link named: a flash without it: $(cat "$tmp/flashes")"
            failed=$((failed + 1))
        }
        words=(sanitize --no-sanitize)

        whole_run "a run with DEVICE_IP: nobody is looked for" 0 0 "$image" "all fine" 'suites at 192.0.2.1' '!asked for'
        address=''
        whole_run "a run without it: the board of the target is" 0 0 "$image" "all fine" \
            'asked for sanitize --wait 90' 'board at 192.0.2.9' 'suites at 192.0.2.9'
        echo 'two boards answer' >"$tmp/found"
        whole_run "a run that finds none, or two: stops, with what answered" 1 0 "$image" "all fine" \
            'two boards answer' 'FAILED at step 6: no address for the sanitize board' '!suites at' '!board at'

        if [[ $failed -ne 0 ]]; then
            printf 'devcheck.sh self-test: %d FAILED\n' "$failed"
            return 1
        fi
        printf 'devcheck.sh self-test: ok\n'
    }

    case "$TARGET" in
    self-test)
        self_test
        exit
        ;;
    esac
    # The board and the weather of the image; a target without a case is refused here, before anything has run.
    BOARD=$(board_of "$TARGET") || exit 2
    BACKEND=${BOARD#* }
    BOARD=${BOARD%% *}
    the_probe >/dev/null || exit 4

    # ---------------------------------------------------------------------------
    step "host checks"
    # ---------------------------------------------------------------------------
    # First, because they need no hardware and catch most mistakes in seconds.
    #
    # This used to be a copy of what run_unit.sh does - configure, build, run each
    # test_* binary - written here because there was nothing to call. There is now,
    # and the copy had already drifted: it ran the binaries directly rather than
    # through CTest, so a test CMake knew about but had never built simply did not
    # run, and it never checked the SDK path, so it picked up whatever
    # $HOME/repos/Kvasir_SDK happened to be.
    #
    # Coverage is skipped: it rebuilds the unit tests instrumented, and this script is
    # in the edit-flash-test loop where seconds matter. CI enforces the floor.
    if [[ $HOST_TESTS -eq 1 ]]; then
        CHECKS="$REPO/scripts/run_host_checks.sh"
        [[ -x "$CHECKS" ]] || die "no host check script at $CHECKS"
        "$CHECKS" --skip coverage || die "host checks"
    else
        printf '  skipped\n'
    fi

    # ---------------------------------------------------------------------------
    step "build $TARGET"
    # ---------------------------------------------------------------------------
    if ! cmake --build "$BUILD_DIR" --target "$TARGET" >"$BUILD_DIR/devcheck_build.log" 2>&1; then
        grep -E "error:" "$BUILD_DIR/devcheck_build.log" | head -20
        die "$TARGET did not build"
    fi
    errors=$(grep -c "error:" "$BUILD_DIR/devcheck_build.log" || true)
    [[ "$errors" -eq 0 ]] || die "$TARGET built with $errors error(s)"
    printf '  no errors\n'

    # ---------------------------------------------------------------------------
    step "expected build identity"
    # ---------------------------------------------------------------------------
    # Straight out of the ELF that was just linked. `build` in the device's status
    # is this same string, so the comparison below is exact rather than a guess at
    # what "current" means.
    #
    # The shape is `<project>(<version>+<hash>[.dirty] <build time> <target>/<opt> <compiler>)`,
    # so a string carrying a `+`, a clock time and `<target>/` identifies it
    # without this script having to know the project's name.
    ELF="$BUILD_DIR/$TARGET.elf"
    [[ -f "$ELF" ]] || die "no ELF at $ELF"
    # Match only the PARENTHESISED payload, and match it with -o.
    #
    # `strings` emits a run of printable bytes, not a C string - it stops at a NUL,
    # and in an optimised build there is often no NUL between the identity and the
    # lookup tables next to it. In `release` the identity sits at the tail of a
    # ~980-character run of hex tables, so the old whole-line `grep -E` returned all
    # of it as "expected" and step 6 failed against a device that was running
    # exactly the right image (2026-08-21). Anchoring on the parentheses bounds the
    # match whatever the neighbours are.
    #
    # The project name in front of the payload is deliberately not part of the
    # comparison: it is the same in every build and proves nothing, while being the
    # one part with no delimiter in front of it to anchor on. Everything that
    # identifies a build - version, commit, .dirty, link time, target/opt and
    # compiler - is inside the parentheses.
    EXPECTED=$(strings -n 20 "$ELF" |
        grep -oE "\([^()]*\+[^()]*[0-9]{2}:[0-9]{2}:[0-9]{2} $TARGET/[^()]*\)" |
        head -1)
    [[ -n "$EXPECTED" ]] || die "could not read a build identity out of $ELF"
    printf '  %s\n' "$EXPECTED"

    # ---------------------------------------------------------------------------
    step "the probe"
    # ---------------------------------------------------------------------------
    # The flash goes through the target's own printer on it, which stays: nothing is stopped here - nor below.
    the_probe | sed 's/^/  /'

    # ---------------------------------------------------------------------------
    step "flash"
    flashed_at=$(date +%s)
    # ---------------------------------------------------------------------------
    # devcycle.sh verifies the flash and exits non-zero when it fails; the point of
    # this script is that its exit code is CHECKED (flash_target above: two attempts).
    flash_target || die "flash failed - the device is still running the previous image"
    # The printer devcycle.sh leaves has the log the verdict at the end reads. After one day's first flash
    # (2026-11-24) none was running a minute later and no log file existed: the verdict would have read nothing.
    printer_up=0
    for _ in 1 2 3 4 5 6; do
        sleep 1
        probe_printer_serves "$TARGET" && printer_up=1 && break
    done
    [[ $printer_up -eq 1 ]] || die "the log printer devcycle.sh started is not running: nothing would read the device's log"

    # ---------------------------------------------------------------------------
    step "device identity"
    # ---------------------------------------------------------------------------
    # Wait for the device to boot, take an address and open the admin port, then
    # require it to report the exact build that was just flashed.
    # Which address answers depends on which BOARD the target is for, and getting
    # it wrong is not a soft failure: the wired board happily reports its own
    # (old) build and step 6 then blames the flash. find_board.py below says
    # how each board is found; DEVICE_IP still overrides.
    # The t1s image boots PLCA as node 2 of 3 (ApplicationConfig.hpp, Tc6Link), so
    # the sticks must hold nodes 0 and 1 BEFORE the flash, or the device comes up
    # on a segment without a beacon, never joins, and step 6 blames the flash -
    # the mirror image of the old reflash-under-PLCA trap. Idempotent.
    if [[ "$TARGET" == t1s_* ]]; then
        "$REPO/scripts/t1s_lab.sh" plca-ensure ||
            die_reported "the T1S segment is not under PLCA and cannot be put there (see above)"
    fi

    # The CH390 board is looked for on its own lab network. Whether that network is SET UP is asked here; whether
    # its address is there right now is not: the port has no carrier until the image switches the chip's PHY on,
    # NetworkManager takes the address away with the carrier and brings it back with it - so after an image that
    # never brought the chip up (62.5 MHz on the PL022, 2026-11-15) the address is gone exactly until the image
    # just flashed runs. Refusing on the address alone failed the very run that would have restored it.
    if [[ "$TARGET" == ch390_* && -z ${DEVICE_IP:-} ]] && command -v nmcli >/dev/null; then
        nmcli -g connection.id con show ch390-lab >/dev/null 2>&1 ||
            die_reported "the CH390 board's network (ch390-lab, 10.45.0.1/24) is not set up: \
./scripts/wired_lab.sh  (or set DEVICE_IP)"
    fi

    # Where this target's board answers; DEVICE_IP wins. Else find_board.py asks everybody who may be it for the image
    # it runs, again and again until this target's board answers: right after the flash the radio is still joining and
    # the t1s board still waiting for its PLCA slot and a lease. The first address heard was taken until 2026-12-23,
    # and was a router's, a printer's and - four boards on the bench - the W5500 board's for a radio image.
    lab_hint="t1s: ./scripts/t1s_lab.sh status; ch390: ./scripts/wired_lab.sh status"
    lab_hint+="; wifi: are its networks stored? docs/TESTING.md \"WiFi credentials\""
    HOST=${DEVICE_IP:-}
    if [[ -z $HOST ]]; then
        HOST=$(python3 -B "$REPO/scripts/find_board.py" "$TARGET" --wait 90) ||
            die_reported "no address for the $TARGET board (what answered: above; $lab_hint)"
    fi
    deadline=$((SECONDS + 90))
    reported=""
    while ((SECONDS < deadline)); do
        reported=$(printf 'status\n' | timeout 4 nc -q1 "$HOST" 8083 2>/dev/null |
            sed -n 's/^build //p' | head -1)
        [[ -n "$reported" ]] && break
        sleep 2
    done

    printf '  board at %s\n' "$HOST"
    if [[ -z "$reported" ]]; then
        die_reported "$HOST never reported a build identity within 90s (firmware without the \`build\` field cannot \
be checked - flash it once, then this works)"
    fi
    printf '  device reports: %s\n' "$reported"
    if [[ "$reported" != *"$EXPECTED" ]]; then
        printf '%s  expected to end with: %s%s\n' "$RED" "$EXPECTED" "$RESET"
        die_reported "the device is NOT running the image that was just built"
    fi
    printf '  %sidentity matches - the tests below run against the new image%s\n' "$GREEN" "$RESET"

    # ---------------------------------------------------------------------------
    step "device suites"
    # ---------------------------------------------------------------------------
    # The suites' device-log windows (device_log.py, device_health.py) read THIS target's log: with the other
    # board's printer writing too, "the newest log" was its log half the time.
    # WIZNET_BUILD_DIR: the -D settings the image was built with (the admin token) come out of this tree's
    # CMakeCache.txt for the suites that need them (devlib.build_setting). The radio's networks are no build setting:
    # --wifi-credentials.
    # --weather: each suite's watched counters against what the board's weather allows (scripts/known/weather.txt).
    if ! DEVICE_LOG_TARGET=$TARGET WIZNET_BUILD_DIR=$BUILD_DIR "$REPO/scripts/run_all.sh" "$HOST" --weather "$BACKEND" \
        ${SUITE_ARGS+"${SUITE_ARGS[@]}"}; then
        failed_step "one or more device suites failed"
    fi

    # Every target, not only the sanitize pass below: a panic is as wrong in a release_log battery, and a
    # `<x>_sanitize` target run by name used to get no verdict at all (the pass below is for the other variants).
    # After suites that failed too: until 2026-12-22 the run ended there, and a panic went unreported exactly then.
    device_report
    [[ ${#FAILED_STEPS[@]} -eq 0 ]] || end_failed

    printf '\n%sALL GREEN%s  %s on %s\n' "$GREEN" "$RESET" "$TARGET" "$HOST"
    printf '  %s\n' "$reported"

    # ---------------------------------------------------------------------------
    # The sanitizer pass.
    # ---------------------------------------------------------------------------
    # The same suites again against the UBSan `sanitize` image, because the
    # ordinary build cannot report undefined behaviour and the host tests cannot
    # reach the driver: alignment, shifts and overflow in the SPI and frame paths
    # only ever execute on the device. A UB report is a `UC_LOG_C("UB: ...")` line
    # in the device log (Kvasir_SDK ubsan.hpp), so the pass fails on finding one,
    # whatever the suites themselves said.
    #
    # It CANNOT be judged on throughput - the instrumentation costs most of the
    # line rate - so net_test.py reads the device's own build string and relaxes
    # its floors for this image; nothing here has to remember a flag.
    #
    # Run as a nested devcheck so the flash and the identity proof are the same
    # code, not a second copy of it. `--no-sanitize` bounds the recursion.
    if [[ $SANITIZE_PASS -eq 1 && "$TARGET" != *sanitize* ]]; then
        # The same backend's sanitize image: the target's prefix with its variant replaced. Derived, not listed:
        # a list fell through to `sanitize` - the wired W5500 image - for every prefix it did not name (dual_ until
        # 2026-11-05), and that image on another backend's board drives pins that are not its own.
        SAN_TARGET="${TARGET%release_log}"
        SAN_TARGET="${SAN_TARGET%release}"
        SAN_TARGET="${SAN_TARGET%debug}sanitize"

        step "sanitizer pass ($SAN_TARGET)"
        san_started=$(date +%s)
        if ! "$REPO/scripts/devcheck.sh" "$SAN_TARGET" --skip-host --no-sanitize \
            ${BENCH_ARGS+"${BENCH_ARGS[@]}"} ${SUITE_ARGS+"${SUITE_ARGS[@]}"}; then
            die "the $SAN_TARGET suites failed - see above"
        fi

        step "undefined behaviour report"
        device_verdict "$SAN_TARGET" "$san_started" ||
            die "undefined behaviour or an assertion on the device - the suites above may still have passed"

        # Leave the board on the image that was asked for. Otherwise the next
        # throughput measurement silently runs on the instrumented build, which is
        # exactly the kind of stale-image trap this script exists to prevent.
        step "restore $TARGET"
        if ! "$REPO/scripts/devcheck.sh" "$TARGET" --skip-host --no-sanitize --only nothing \
            ${BENCH_ARGS+"${BENCH_ARGS[@]}"}; then
            die "could not put $TARGET back on the device"
        fi
        printf '\n%sALL GREEN%s  %s on %s, and %s reported no UB\n' \
            "$GREEN" "$RESET" "$TARGET" "$HOST" "$SAN_TARGET"
    fi

    printf '  the log printer of %s runs on; kvasir_bench.py printer stop %s %s ends it\n' "$TARGET" "$BUILD_DIR" "$TARGET"
    exit
}
