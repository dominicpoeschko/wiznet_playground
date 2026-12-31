#!/usr/bin/env bash
# Long-run soak harness: cycles every suite this project has against a live
# device, watches the driver's fault counters between cycles, and writes a
# per-cycle report. This is the "does it survive TIME" test the 10-second
# suites cannot be.
#
#   ./scripts/soak_runner.sh 192.168.1.237 3600       # one hour
#   ./scripts/soak_runner.sh 192.168.1.237 14400      # overnight-ish
#
# A cycle is: net_test --api both (22), net_robustness --api both (24),
# net_ipv6.py (9), mdns_query.py, ptp_master.py, net_soak.py (2 min mixed
# load with latency percentiles). Between cycles the driver fault counters
# (cmd_q_stalls, rx_stalls, socket_reopens, forced_flushes, link_timeouts)
# must not move - the counters that mean MALFUNCTION, not the
# bounded-recovery ones (spi_errors, stage_drops), which are recorded but
# allowed. Exit code 0 iff every cycle was clean.

# THE BRACES: the body below is one { ... } group ending in an exit, so bash
# parses it whole before it runs and an edit to this file during a run cannot
# reach the running copy (why: "THE BRACES" in scripts/devcheck.sh). Keep new
# code inside the braces.
{

    set -u
    set -o pipefail
    HOST=${1:-192.168.1.237}
    DURATION=${2:-3600}
    HERE=$(cd "$(dirname "$0")" && pwd)
    OUT=$HERE/../build/soak_logs/$(date +%Y%m%d_%H%M%S)
    mkdir -p "$OUT"

    # The last four are the CH390 driver's (and chain_stalls the W5500's too: both count it in healthy()); stage_lost
    # every driver's: frames the staging ring had taken, dropped at a chip restart or a lost link. chip_errors and
    # sync_losses are TC6's: an internal error of the chip, a chip that had reset itself.
    FAULT_RE='drv\.(cmd_q_stalls|rx_stalls|socket_reopens|forced_flushes|link_timeouts|chain_stalls|tx_timeouts'
    FAULT_RE+='|tx_address_resets|rx_pointer_resets|stage_lost|chip_errors|sync_losses)'
    IFACE=$(ip route get "$HOST" | grep -oP 'dev \K\S+')
    # Our own address ON that interface - what a multicast query has to be sourced
    # from to leave the right NIC. See the mdns step below.
    IFACE_IP=$(ip route get "$HOST" | grep -oP 'src \K\S+')

    deadline=$(($(date +%s) + DURATION))
    cycle=0
    failures=0

    echo "soak: host $HOST, ${DURATION}s, logs in $OUT"
    python3 "$HERE/net_metrics.py" "$HOST" --save "$OUT/baseline.json" >/dev/null || {
        echo "soak: device unreachable"
        exit 2
    }

    while [ "$(date +%s)" -lt "$deadline" ]; do
        cycle=$((cycle + 1))
        clog=$OUT/cycle_$cycle.log
        cfail=0
        echo "=== cycle $cycle $(date -Is) ===" | tee -a "$OUT/summary.txt"
        # A snapshot that FAILS is itself a failure. Without this check a device
        # that died mid-soak produced no before.json, so the --diff below failed,
        # $diff came back empty, and the empty set of fault counters read as
        # "unchanged" - i.e. a dead device reported clean counters for every
        # remaining cycle. Silence must never be evidence of health.
        if ! python3 "$HERE/net_metrics.py" "$HOST" --save "$OUT/cycle_$cycle.before.json" >/dev/null; then
            echo "  [FAIL] device unreachable at cycle start" | tee -a "$OUT/summary.txt"
            failures=$((failures + 1))
            sleep 5
            continue
        fi

        run() { # run <name> <cmd...>: log, record pass/fail
            local name=$1
            shift
            if "$@" >>"$clog" 2>&1; then
                echo "  [PASS] $name" | tee -a "$OUT/summary.txt"
            else
                echo "  [FAIL] $name" | tee -a "$OUT/summary.txt"
                cfail=1
            fi
        }

        run net_test python3 "$HERE/net_test.py" "$HOST" -t -m all --api both
        run net_robustness python3 "$HERE/net_robustness.py" "$HOST" --api both
        run net_ipv6 python3 "$HERE/net_ipv6.py" "$HOST"
        # The interface IP is not optional, and leaving it out is why this step
        # failed every cycle since the harness was written.
        #
        # `mdns_query.py` picks its outgoing interface from the route to
        # 224.0.0.251, which is the main LAN even when the device is on the
        # isolated test network - so the query left the wrong NIC and nothing
        # answered, which looks exactly like a dead responder. net_ipv6.py's
        # `t_mdns` already works around this and says so; the soak did not.
        #
        # argv[1] is the NAME to ask for, argv[2] the interface address.
        # The name the image carries (NetCfg::hostname) differs per backend; the device says its own.
        MDNS_NAME=$(printf 'status\n' | timeout 4 nc -q1 "$HOST" 8083 2>/dev/null | sed -n 's/^hostname //p' | head -1)
        run mdns python3 "$HERE/mdns_query.py" "${MDNS_NAME:-rp2350-wiznet}" "$IFACE_IP"
        run ptp timeout 40 python3 "$HERE/ptp_master.py" "$IFACE" --seconds 20
        run net_soak python3 "$HERE/net_soak.py" "$HOST" --seconds 120

        # Fault counters: anything here moving is a real malfunction event.
        diff=$(python3 "$HERE/net_metrics.py" "$HOST" \
            --diff "$OUT/cycle_$cycle.before.json" 2>/dev/null)
        echo "$diff" >>"$clog"
        # An EMPTY diff means the metrics fetch failed, not that nothing moved:
        # a live device always moves frames_received during a cycle.
        if [ -z "$diff" ]; then
            echo "  [FAIL] metrics unreadable after the cycle" | tee -a "$OUT/summary.txt"
            cfail=1
        fi
        faults=$(echo "$diff" | grep -E "$FAULT_RE" || true)
        if [ -n "$faults" ]; then
            echo "  [FAIL] fault counters moved:" | tee -a "$OUT/summary.txt"
            echo "$faults" | sed 's/^/         /' | tee -a "$OUT/summary.txt"
            cfail=1
        else
            echo "  [ ok ] fault counters unchanged" | tee -a "$OUT/summary.txt"
        fi
        # Recovered/bounded events: recorded, not failed.
        #
        # Matched by EXCLUSION rather than by a list of names. The list version
        # named `drv.spi_errors`, and when that counter was split into
        # `spi_overruns` and `spi_wedges` the soak simply stopped reporting either -
        # a counter moving by 26 a cycle became invisible, and the report looked
        # cleaner than before. Any new `drv.` counter is now reported by default;
        # the only ones filtered out are the malfunction counters, which the check
        # above has already dealt with.
        echo "$diff" | grep -E '^drv\.' | grep -vE "$FAULT_RE" |
            sed 's/^/  [info] /' | tee -a "$OUT/summary.txt" || true

        [ $cfail -ne 0 ] && failures=$((failures + 1))
    done

    echo "=== soak done: $cycle cycles, $failures failed ===" | tee -a "$OUT/summary.txt"
    python3 "$HERE/net_metrics.py" "$HOST" --diff "$OUT/baseline.json" \
        >"$OUT/total_diff.txt" 2>/dev/null || true
    exit $((failures > 0))
}
