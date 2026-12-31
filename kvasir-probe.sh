# shellcheck shell=bash
# The board behind a build tree. Sourced by devcycle.sh and readlog.sh, with REPO and BUILD_DIR set.
#
# Everything goes through the SDK's kvasir_bench.py and the target's log printer, on a J-Link as on a Kvasir debug
# probe: no JLinkExe here, and no printer looked for or stopped by its name - kvasir_bench knows whose printer it is
# and refuses another session's (exit 4; --take-over).
#
# Which probe that is, the tree says: configured with JLINK_PROBE or JLINK_IP (`just probe=<nickname or serial> ...`)
# or with KVASIR_DEBUG_PROBE (`just debug_probe=usb ...`, `just set-probe usb`), a target's printer options
# (<target>.printer_args, one argument a line) carry it. For one call: kvasir_bench's --jlink or --debug-probe.

# on_kvasir_probe TARGET: whether the tree's TARGET sits on a Kvasir probe.
on_kvasir_probe() {
    grep -A1 -x -e --backend "$BUILD_DIR/$1.printer_args" 2>/dev/null | grep -qx probe
}

# kvasir_bench ARGS...: the bench tool of the SDK this TREE builds with - the KVASIR_ROOT its cache records (the
# SDK's kvasir.cmake writes it at every configure: the sibling checkout, a copy named with -DKVASIR_ROOT, or the one
# CMake fetched into the tree). Not the environment and not "the checkout next door": the printer of this tree is
# built from that SDK's uc_log, and tool and printer speak one protocol only when they come from one checkout.
kvasir_bench() {
    local sdk
    sdk=$(sed -n 's/^KVASIR_ROOT:[A-Z]*=//p' "$BUILD_DIR/CMakeCache.txt" 2>/dev/null)
    if [[ -z $sdk || ! -f $sdk/tools/kvasir_bench.py || ! -f $sdk/uc_log/tools/uc_log_client.py ]]; then
        echo "no Kvasir_SDK with tools/kvasir_bench.py and uc_log for $BUILD_DIR: its CMakeCache.txt names" \
            "KVASIR_ROOT='${sdk}'" >&2
        return 1
    fi
    python3 -B "$sdk/tools/kvasir_bench.py" "$@"
}

# probe_printer_serves TARGET: whether a printer runs on the target's log directory (kvasir_bench would start one
# for a command that needs it and stop it again: a script that only wants to read asks first).
probe_printer_serves() {
    local dir
    dir=$(realpath "$BUILD_DIR")/rtt_log/$1
    kvasir_bench printer status | awk -v dir="$dir" '$NF == dir { found = 1 } END { exit !found }'
}

# probe_cycle TARGET [OPTION...]: the device cycle - the image built and flashed through the target's printer, its log
# going on; the options are those of `kvasir_bench.py cycle`. A printer that serves the target is used; else one is
# started and stays (headless), after the headless printers of other targets that sit on the same probe for sure are
# ended. kvasir_bench refuses (exit 4, nothing stopped) where it cannot tell, where a window holds the probe, where
# the target's printer sits on another probe than this call's, and on another session's printer or claim. --dry-run:
# say it, touch nothing.
#
# No probe named anywhere, no flash: a printer without a name takes the only J-Link plugged in, whatever board it is on.
probe_cycle() {
    local target=$1 options=$BUILD_DIR/$1.printer_args word dry='' named=''
    local words=()
    shift
    for word in "$@"; do
        case $word in
        --dry-run) dry=1 && continue ;;
        --jlink* | --debug-probe*) named=1 ;;
        esac
        words+=("$word")
    done
    # (a target the tree does not have: kvasir_bench says so, with the ones it has)
    if [[ -z $named && -f $options ]] && ! grep -qx -e --probe -e --host -e --backend "$options"; then
        echo "refused: $BUILD_DIR names no J-Link for its board, nothing was flashed. Say which:" \
            "cmake $BUILD_DIR -DJLINK_PROBE=<nickname or serial> (it stays the tree's), or --jlink <nickname, serial or" \
            "ip:address> for this call" >&2
        return 1
    fi
    if [[ -n $dry ]]; then
        echo "tree     $BUILD_DIR"
        echo "target   $target"
        echo "probe    the tree's: $(grep -A1 -x -e --backend -e --usb_probe -e --host -e --probe "$options" \
            2>/dev/null | grep -vx -e -- | paste -sd' ')"
        echo "cycle    kvasir_bench.py cycle $BUILD_DIR $target ${words[*]}"
        return 0
    fi
    kvasir_bench cycle "$BUILD_DIR" "$target" "${words[@]}"
}

# probe_readlog TARGET LINES: the target's last lines from its running printer's history. 1 when no printer serves
# the target: the caller shows the log file as it was.
probe_readlog() {
    probe_printer_serves "$1" || return 1
    kvasir_bench log "$BUILD_DIR" "$1" --last "$2"
}

# probe_log_since_flash TARGET REGEX: the target's log lines that match, since the last flash or reset through
# kvasir_bench (its mark), from the running printer's history - and as the last line kvasir_bench's count, which
# says "N lines no longer held" when the history has dropped lines since. 1 when no printer serves the target.
#
# The printer of a tree outlives a flash, and so does its .rttlog: "the file since the flash" holds the runs
# before it too. A harness that judges one run reads from the mark.
probe_log_since_flash() {
    probe_printer_serves "$1" || return 1
    kvasir_bench log "$BUILD_DIR" "$1" --since-mark --grep "$2" --last 1000000 --width 400
}
