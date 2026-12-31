#!/usr/bin/env bash
# One entry point for the things you type at this bench all day.
#
#   ./scripts/dev.sh flash                 # build, flash, PROVE the image, no suites
#   ./scripts/dev.sh admin status          # any admin command, no python one-liner
#   ./scripts/dev.sh health                # reboot / wedge / dead, as a verdict
#   ./scripts/dev.sh watch <log>           # the significant lines of a running run
#   ./scripts/dev.sh suite t1s             # a suite, with --iface worked out
#   ./scripts/dev.sh measure -- <cmd>      # counters before/after whatever you ran
#   ./scripts/dev.sh repeat 3 -- <cmd>     # N runs, median and spread
#
# WHY THIS EXISTS
#
# Every line above was typed by hand, repeatedly, on 2026-08-27 - and three of
# them were typed WRONG at least once:
#
#   * `admin` is a python one-liner that was written inline six times, and
#     `def admin(` is copy-pasted into nine scripts in this directory.
#   * flash-and-check was a hand-chained `devcycle.sh && until ping && python3
#     -c ...`, which silently did nothing twice because the shell's directory
#     had drifted into build/ and `./devcycle.sh` was not found. Everything
#     here resolves paths from the script's own location instead.
#   * `for i in 1 2 3` around a throughput run, because this project's own
#     measurement rule is three runs minimum - so it should not be something
#     you have to remember to type.
#
# THE HOST AND TARGET ARE REMEMBERED. `DEVICE_IP` and `T` (the same names
# devcheck.sh and devcycle.sh already use), or --host/--target, or the last
# values used - kept in build/.devrc so a session does not repeat itself.

# THE BRACES: the body below is one { ... } group ending in an exit, so bash
# parses it whole before it runs and an edit to this file during a run cannot
# reach the running copy (why: "THE BRACES" in scripts/devcheck.sh). Keep new
# code inside the braces.
{

    set -u
    HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
    REPO=$(cd "$HERE/.." && pwd)
    RC="$REPO/build/.devrc"

    [ -f "$RC" ] && . "$RC"
    HOST=${DEVICE_IP:-${HOST:-}}
    TARGET=${T:-${TARGET:-t1s_release_log}}

    while [[ $# -gt 0 ]]; do
        case "$1" in
        --host)
            HOST=$2
            shift 2
            ;;
        --target)
            TARGET=$2
            shift 2
            ;;
        *) break ;;
        esac
    done

    remember() {
        mkdir -p "$REPO/build"
        printf 'HOST=%s\nTARGET=%s\n' "$HOST" "$TARGET" >"$RC"
    }

    # Remember as soon as we know, not only after a flash. The first version only
    # saved on `flash`, so `dev.sh --host X admin ...` followed by `dev.sh suite
    # ...` still said "no device address" - which defeats the whole point of
    # remembering.
    [ -n "${HOST:-}" ] && remember

    need_host() {
        if [ -z "${HOST:-}" ]; then
            echo "dev.sh: no device address. Pass --host, set DEVICE_IP, or run 'dev.sh flash' first." >&2
            exit 2
        fi
    }

    # The interface the device is actually on. Typed by hand as
    # `--iface enp0s20f0u6u1u1` all day; the route already knows.
    iface_for() { ip route get "$1" 2>/dev/null | sed -n 's/.* dev \([^ ]*\).*/\1/p' | head -1; }

    admin() {
        need_host
        python3 - "$HOST" "$*" <<'PY'
import socket, sys
host, cmd = sys.argv[1], sys.argv[2]
with socket.create_connection((host, 8083), 8) as s:
    s.sendall(cmd.encode() + b"\n")
    s.settimeout(8)
    buf = b""
    while b"\nend\n" not in buf and not buf.endswith(b"end\n"):
        d = s.recv(4096)
        if not d:
            break
        buf += d
print(buf.decode(errors="replace").rstrip())
PY
    }

    wait_up() {
        local deadline=$((SECONDS + ${1:-120}))
        until ping -c1 -W1 "$HOST" >/dev/null 2>&1; do
            [ $SECONDS -gt $deadline ] && {
                echo "dev.sh: $HOST never came back" >&2
                return 1
            }
            sleep 2
        done
    }

    cmd=${1:-help}
    shift || true

    case "$cmd" in
    flash)
        [ $# -gt 0 ] && TARGET=$1
        "$REPO/devcycle.sh" "$TARGET" || exit 1
        remember
        if [ -n "${HOST:-}" ]; then
            wait_up 180 || exit 1
            # PROVE it, the way devcheck does: the device's own `build` string
            # against the identity in the .elf that was just linked. A flash that
            # exited 0 is not evidence the device is running this image.
            want=$(strings "$REPO/build/$TARGET.elf" |
                grep -o 'rp2350_template(0\.1\.0[^)]*)' | head -1)
            got=$(admin status | sed -n 's/^build //p')
            if [ "$want" = "$got" ]; then
                echo "dev.sh: RUNNING $got"
            else
                echo "dev.sh: IMAGE MISMATCH" >&2
                echo "  elf:    $want" >&2
                echo "  device: $got" >&2
                exit 1
            fi
        fi
        ;;
    admin) admin "$@" ;;
    health) exec python3 "$HERE/device_health.py" --target "$TARGET" "$@" ;;
    watch) exec "$HERE/testwatch.sh" "$@" ;;
    suite)
        need_host
        name=${1:?usage: dev.sh suite <name> [args...]}
        shift || true
        case "$name" in
        all) exec "$HERE/run_all.sh" "$HOST" "$@" ;;
        *)
            script="$HERE/net_${name}.py"
            [ -f "$script" ] || {
                echo "dev.sh: no suite '$name' ($script)" >&2
                exit 2
            }
            # Only pass --iface to suites that HAVE one. They do not all take it -
            # net_t1s.py does not - and assuming they do turns a working suite into
            # an argparse error, which is a worse failure than typing it by hand.
            if python3 "$script" --help 2>&1 | grep -q -- "--iface"; then
                exec python3 "$script" "$HOST" --iface "$(iface_for "$HOST")" "$@"
            fi
            exec python3 "$script" "$HOST" "$@"
            ;;
        esac
        ;;
    measure)
        need_host
        [ "${1:-}" = "--" ] && shift
        [ $# -gt 0 ] || {
            echo "usage: dev.sh measure -- <command...>" >&2
            exit 2
        }
        before=$(mktemp)
        python3 "$HERE/net_metrics.py" "$HOST" --save "$before" >/dev/null || exit 1
        "$@"
        rc=$?
        echo
        echo "--- counters that moved ---"
        python3 "$HERE/net_metrics.py" "$HOST" --diff "$before"
        rm -f "$before"
        exit $rc
        ;;
    repeat)
        n=${1:?usage: dev.sh repeat <n> -- <command...>}
        shift
        [ "${1:-}" = "--" ] && shift
        # Three runs minimum is this project's rule, not a preference: run-to-run
        # variance on this board is large enough that a single number has misled
        # people repeatedly. Reporting the SPREAD alongside the median is the
        # point - a median with a 2x spread is not a measurement.
        out=$(mktemp)
        for i in $(seq 1 "$n"); do
            echo "--- run $i/$n ---" >&2
            "$@" | tee -a "$out"
        done
        echo
        echo "--- $n runs ---"
        grep -oE '[0-9]+\.[0-9]+ Mbit/s' "$out" | grep -oE '^[0-9.]+' | sort -n | awk '
        {v[NR]=$1}
        END{
          if(NR==0){print "  no Mbit/s figures found"; exit}
          med = (NR%2) ? v[(NR+1)/2] : (v[NR/2]+v[NR/2+1])/2
          printf "  median %.2f   min %.2f   max %.2f   spread %.2fx\n",
                 med, v[1], v[NR], (v[1]>0 ? v[NR]/v[1] : 0)
          if(v[1]>0 && v[NR]/v[1] > 1.5)
            print "  NOTE: >1.5x spread - treat the median as indicative, not a measurement"
        }'
        rm -f "$out"
        ;;
    help | *)
        sed -n '2,28p' "$0" | sed 's/^# \{0,1\}//'
        echo
        echo "host=${HOST:-<unset>} target=$TARGET   (remembered in build/.devrc)"
        ;;
    esac
    exit
}
