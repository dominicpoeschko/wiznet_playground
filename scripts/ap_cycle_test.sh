#!/usr/bin/env bash
# Reconnect stability test: cycle a host access point off and on, and check
# that the device rejoins and gets a usable address every single time.
#
# The device is only counted as recovered when it answers ICMP again - a
# DHCP lease line in the log is not enough, because a half-joined station can
# hold a lease it cannot use.
#
# Usage: scripts/ap_cycle_test.sh [cycles] [ap-connection-name] [device-ip]

# THE BRACES: the body below is one { ... } group ending in an exit, so bash
# parses it whole before it runs and an edit to this file during a run cannot
# reach the running copy (why: "THE BRACES" in scripts/devcheck.sh). Keep new
# code inside the braces.
{

    set -u

    CYCLES="${1:-10}"
    AP_CON="${2:-pico-hotspot}"
    DEVICE_IP="${3:-10.42.0.180}"
    AP_IFACE="${4:-wlan0}"
    DOWN_SECONDS=8    # long enough for the station to notice the beacon loss
    REJOIN_TIMEOUT=90 # generous: WPA2 join + DHCP on a busy band

    pass=0
    fail=0
    # Initialised: under set -u an unset array in the (( )) below is an arithmetic
    # expansion error, and inside the braces that ends the script with status 1
    # (0 cycles, or none rejoined).
    declare -a times=()

    wait_for_device() {
        local deadline=$((SECONDS + REJOIN_TIMEOUT))
        while ((SECONDS < deadline)); do
            # Linux parks a neighbour that stopped answering in FAILED and then
            # backs off for up to a minute before it will ARP again. Without this
            # flush the test measures the *host's* ARP timer, not the device's
            # recovery.
            ip neigh flush dev "$AP_IFACE" >/dev/null 2>&1
            if ping -c 1 -W 1 "$DEVICE_IP" >/dev/null 2>&1; then
                return 0
            fi
            sleep 1
        done
        return 1
    }

    echo "AP cycle test: $CYCLES cycles, connection '$AP_CON', device $DEVICE_IP"

    # Baseline: the device must be reachable before we start, otherwise the run
    # measures nothing.
    if ! wait_for_device; then
        echo "FATAL: device not reachable before the test started" >&2
        exit 1
    fi
    echo "baseline: device reachable"

    for ((i = 1; i <= CYCLES; ++i)); do
        nmcli con down "$AP_CON" >/dev/null 2>&1
        sleep "$DOWN_SECONDS"
        nmcli con up "$AP_CON" >/dev/null 2>&1

        start=$SECONDS
        if wait_for_device; then
            elapsed=$((SECONDS - start))
            times+=("$elapsed")
            pass=$((pass + 1))
            echo "cycle $i/$CYCLES: rejoined after ${elapsed}s"
        else
            fail=$((fail + 1))
            echo "cycle $i/$CYCLES: FAILED to rejoin within ${REJOIN_TIMEOUT}s"
        fi
    done

    echo
    echo "=== result: $pass/$CYCLES rejoined, $fail failed"
    if ((${#times[@]} > 0)); then
        printf 'rejoin times: %s\n' "${times[*]}"
        total=0
        max=0
        for t in "${times[@]}"; do
            total=$((total + t))
            ((t > max)) && max=$t
        done
        echo "average $((total / ${#times[@]}))s, worst ${max}s"
    fi
    ((fail == 0))
    exit
}
