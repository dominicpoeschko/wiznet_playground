#!/usr/bin/env bash
# The device suites against the firmware's application as a Linux process: no board, no probe.
#
#   ./scripts/hostcheck.sh                        # build host/, then every suite of the list below
#   ./scripts/hostcheck.sh --only test,scenarios
#   ./scripts/hostcheck.sh --quick                # run_all.sh's: shorter waits, same checks
#   ./scripts/hostcheck.sh --dual                 # against the dual-core application, on two threads
#   ./scripts/hostcheck.sh --wire loss=1% --bridge <kvasir_devices build>/net_live/net_bridge [--wire-seed 3]
#   ./scripts/hostcheck.sh --self-test            # its reading of a machine with avahi and without (fake PATHs)
#
# host/ (a CMake project of its own, built into build/host) is src/NetMain.hpp - the Node, every service, the
# admin commands, with the W5500 board's traits - on a tap device, with ASan and UBSan. For the run it gets a
# private network namespace from kvasir_devices' net_ns.py: a tap, dnsmasq for the lease and the DNS. Nothing on
# this machine changes and no privilege is needed. run_all.sh then runs against the node's address as it does
# against a board's.
#
# Exit status 0 only if every suite of the list ran whole and passed, and the program left no sanitizer report.
#
# --wire SPEC puts a bad wire between the namespace's end and the program: kvasir_devices' net_bridge (its binary
# from a kvasir_devices build, --bridge) carries every frame both ways through the simulation's Impairment with SPEC
# (loss=1%, dup=5%, reorder=20%,hold=3ms, rate=10mbit,queue=32 ...; net_bridge --help), seeded with --wire-seed
# (default 1). The program is the same; what changes is what the suites see of it across a wire that is not clean.
# What the bridge counted is printed at the end (net_ns.py). A suite with a fixed timeout may fail on a lossy wire
# for that alone: read which case failed and why before calling it the stack's.
#
# --dual runs the same suites against wiznet_host_dual (host/dual): src/main.cpp as the dual-core image compiles it,
# core 1's network and core 0's watch loop on a thread each, under ThreadSanitizer in place of ASan. Off by default: it
# asks what two cores running at once do to each other under load. The wiring itself, in a time of its own, is
# host/tests/dual_core_test.cpp, which every run starts with.
#
# What the namespace is given so that the suites find what a board finds on its network:
#   - the name the application looks up at start (pool.ntp.org) answered with the namespace's own end, and an
#     SNTP server there (scripts/host_time_server.py): `dns/boot-lookup` and `sntp/sample` of the services suite;
#   - a host that holds mDNS names: an avahi-daemon of the namespace's own (scripts/ns_avahi.sh, no privilege) as
#     hostcheck-peer.local on tap0, which the services suite's `mdns-lookup` publishes its names through and asks
#     the device to look up (`services mdns`). On a machine without avahi (`ns_avahi.sh can` says what is missing)
#     that one case is left out, said in a note and as the suite's [SKIP] line, and everything else runs: left to
#     itself the suite would try avahi-publish, which reaches the machine's system bus, not the namespace's, and
#     net_services.py --own-responder (never avahi-publish) leaves avahi-host unchecked;
#   - for `slaac` a run of its own on a link nobody else advertises on (net_ns.py --no-router): dnsmasq's
#     prefix would hold one of the device's three address slots, and `slaac-address-expires` finds no room.
#
# THE LIST IS EXPLICIT, and a skip in it is a failure. run_all.sh shows a suite that could not run on a build as
# skipped and goes on; a host run where half the suites skipped would be green and say nothing. Every line that
# says "skip" fails the run, but for the ones named in ALLOWED_SKIPS below, each with its reason:
#   - limits asks for the painted stack's high-water mark: a process has none;
#   - five kinds of the fault suite are counters of the W5500 driver (spi_wedge, send_ok_lost, rx_corrupt_len,
#     rx_stall, cmd_q_stall): no such chip here. The other six kinds - the stack's - run;
#   - the evictions of the irqload suite: a process has no XIP cache. Its long interrupts - a signal's handler - run.
# Not in the list: t1s, portal, switch, ap, dhcp-client - another board's.
set -uo pipefail
{
    HERE="$(cd "$(dirname "$0")" && pwd)"
    ROOT="$(dirname "$HERE")"
    BUILD="$ROOT/build/host"
    HOST_SUITES="services,test,limits,robustness,ipv6,scenarios,irqload,faults,dhcp,slaac,raw"
    # Extended regular expressions; a line that says "skip" and matches none of them fails the run.
    ALLOWED_SKIPS=(
        'this build does not report stack usage on the admin port'
        '\[SKIP\] (spi_wedge|send_ok_lost|rx_corrupt_len|rx_stall|cmd_q_stall) +counter drv\.[a-z_]+ not exported by this firmware'
        '\[skip\] faults +\(incomplete'
        '\[SKIP\] irqload xip .*: no XIP cache here'
    )

    # What the services suite leaves out on this machine, and the note that says why: `mdns-lookup` where avahi is
    # missing (ns_avahi.sh can), its [SKIP] line then allowed. A function, so that --self-test can ask it under
    # made-up PATHs.
    avahi_plan() {
        local lack
        SERVICES_SKIP=""
        AVAHI_NOTE=""
        if ! lack="$("$BASH" "$HERE/ns_avahi.sh" can)"; then
            SERVICES_SKIP="mdns-lookup"
            AVAHI_NOTE="hostcheck: $lack - the services suite runs without mdns-lookup (its names need an avahi-daemon"
            AVAHI_NOTE+=" of the namespace's own, scripts/ns_avahi.sh)"
        fi
    }
    MDNS_LOOKUP_SKIP='\[SKIP\] mdns-lookup +left out \(--skip\)'

    if [[ ${1:-} == --self-test ]]; then
        scratch="$(mktemp -d)"
        trap 'rm -rf "$scratch"' EXIT
        mkdir "$scratch/with" "$scratch/without"
        for tool in avahi-daemon dbus-daemon avahi-publish; do
            printf '#!/bin/sh\nexit 0\n' >"$scratch/with/$tool"
            chmod +x "$scratch/with/$tool"
        done
        failed=0
        # With the tools, avahi is used wherever /run has the two directories ns_avahi.sh mounts over.
        want=""
        [[ -d /run/dbus && -d /run/avahi-daemon ]] || want="mdns-lookup"
        PATH="$scratch/with" avahi_plan
        if [[ $SERVICES_SKIP != "$want" ]]; then
            echo "hostcheck self-test: with avahi on PATH: skips '$SERVICES_SKIP', want '$want'"
            failed=$((failed + 1))
        fi
        PATH="$scratch/without" avahi_plan
        if [[ $SERVICES_SKIP != mdns-lookup || $AVAHI_NOTE != *"no avahi-daemon on PATH"* ]]; then
            echo "hostcheck self-test: without avahi on PATH: skips '$SERVICES_SKIP', note '$AVAHI_NOTE'"
            failed=$((failed + 1))
        fi
        # The line the suite prints for it, its colours taken out as the run's filter does, is the one allowed.
        line="$(python3 -B -c 'import sys; sys.path.insert(0, sys.argv[1]); import net_services
print(net_services.skip_line("mdns-lookup"))' "$HERE" | sed 's/\x1b\[[0-9;]*m//g')"
        if ! grep -qiE '\[skip\]|SKIPPED' <<<"$line" || ! grep -qE "$MDNS_LOOKUP_SKIP" <<<"$line"; then
            echo "hostcheck self-test: the suite's skip line '$line' is not the one allowed ($MDNS_LOOKUP_SKIP)"
            failed=$((failed + 1))
        fi
        echo "hostcheck self-test: $((3 - failed))/3 passed"
        ((failed == 0))
        exit
    fi

    ONLY="$HOST_SUITES"
    QUICK=""
    WIRE=""
    WIRE_SEED=1
    BRIDGE=""
    PROGRAM=wiznet_host
    while (($# > 0)); do
        case "$1" in
        --only)
            ONLY="$2"
            shift 2
            ;;
        --quick)
            QUICK="--quick"
            shift
            ;;
        --dual)
            PROGRAM=wiznet_host_dual
            shift
            ;;
        --wire)
            WIRE="$2"
            shift 2
            ;;
        --wire-seed)
            WIRE_SEED="$2"
            shift 2
            ;;
        --bridge)
            BRIDGE="$2"
            shift 2
            ;;
        *)
            sed -n '2,9p' "$0" >&2
            exit 2
            ;;
        esac
    done
    # The dual program is built without WIZNET_IRQ_LOAD (host/CMakeLists.txt): the irqload suite would skip.
    if [[ $PROGRAM == wiznet_host_dual && $ONLY == "$HOST_SUITES" ]]; then
        ONLY="${ONLY/irqload,/}"
    fi
    if [[ -n $WIRE && ! -x $BRIDGE ]]; then
        echo "hostcheck: --wire needs --bridge: the net_bridge binary of a kvasir_devices build ('$BRIDGE' is none)" >&2
        exit 2
    fi
    if [[ -z $WIRE && -n $BRIDGE ]]; then
        echo "hostcheck: --bridge without --wire: say which wire (--wire loss=1%)" >&2
        exit 2
    fi
    # net_ns.py's arguments for the bridge: a is the namespace's end, b the program's; the wire is the same both ways.
    WIRE_ARGS=()
    if [[ -n $WIRE ]]; then
        WIRE_ARGS=(--bridge "$BRIDGE" --bridge-arg=--seed "--bridge-arg=$WIRE_SEED"
            --bridge-arg=--a-to-b "--bridge-arg=$WIRE" --bridge-arg=--b-to-a "--bridge-arg=$WIRE")
    fi
    for suite in ${ONLY//,/ }; do
        if [[ ",$HOST_SUITES," != *",$suite,"* ]]; then
            echo "hostcheck: '$suite' is not a suite that runs whole against the Linux program ($HOST_SUITES)" >&2
            exit 2
        fi
    done

    echo "=== build host/ -> $BUILD"
    mkdir -p "$BUILD"
    if [[ ! -f "$BUILD/build.ninja" ]]; then
        cmake -S "$ROOT/host" -B "$BUILD" -G Ninja -DCMAKE_CXX_COMPILER=clang++ >"$BUILD/configure.log" 2>&1 || {
            tail -n 20 "$BUILD/configure.log"
            echo "hostcheck: FAILED at step configure"
            exit 1
        }
    fi
    cmake --build "$BUILD" --target all "$PROGRAM" 2>&1 | tail -n 3
    if [[ ${PIPESTATUS[0]} -ne 0 ]]; then
        echo "hostcheck: FAILED at step build"
        exit 1
    fi
    # The two cores of the dual-core image: their wiring on two threads, once per sanitizer.
    for wiring in dual_core_test dual_core_test_tsan; do
        echo "=== $wiring"
        if ! "$BUILD/$wiring" >"$BUILD/$wiring.log" 2>&1; then
            grep -v '^ok ' "$BUILD/$wiring.log"
            echo "hostcheck: FAILED at step $wiring ($BUILD/$wiring.log)"
            exit 1
        fi
        tail -n 1 "$BUILD/$wiring.log"
    done

    # The radio's stored networks (src/services/WifiSettings.hpp; the program here has no radio): the store and the
    # `wifi` command on a flash in RAM, and the cell scripts/wifi_settings.py writes from a credentials file - made-up
    # networks, the ones host/tests/wifi_settings_test.cpp expects, in a mode-600 file as the script asks.
    echo "=== wifi settings"
    WIFI_DIR="$(mktemp -d)"
    (
        umask 077
        printf '%s\n' 'WIZNET_WIFI_SSID=hostcheck station' 'WIZNET_WIFI_PASSPHRASE=hostcheck-station-psk' \
            'WIZNET_AP_SSID=hostcheck ap' 'WIZNET_AP_PASSPHRASE=hostcheck-ap-psk' >"$WIFI_DIR/creds.conf"
    )
    python3 -B "$HERE/wifi_settings.py" region --wifi-credentials "$WIFI_DIR/creds.conf" --out "$WIFI_DIR/region.bin" \
        >/dev/null && "$BUILD/wifi_settings_test" "$WIFI_DIR/region.bin"
    wifi_status=$?
    rm -rf "$WIFI_DIR"
    if [[ $wifi_status -ne 0 ]]; then
        echo "hostcheck: FAILED at step wifi settings"
        exit 1
    fi
    # The radio's start from them: the application on the radio's driver and a model of its chip.
    echo "=== wifi start"
    if ! "$BUILD/wifi_start_test"; then
        echo "hostcheck: FAILED at step wifi start"
        exit 1
    fi

    NET_NS="$(cat "$BUILD/net_ns.path")"
    if [[ ! -f "$NET_NS" ]]; then
        echo "hostcheck: no net_ns.py at '$NET_NS' (kvasir_devices test/net_live)"
        exit 1
    fi

    # `irqload` (src/services/IrqLoad.hpp): its bounds, its schedule and that every job ends, on a made-up clock.
    echo "=== irq load"
    if ! "$BUILD/irq_load_test"; then
        echo "hostcheck: FAILED at step irq load"
        exit 1
    fi

    # The addresses' log lines and group joins (src/services/AddressWatch.hpp), on a made-up clock.
    echo "=== address watch"
    if ! "$BUILD/address_watch_test"; then
        echo "hostcheck: FAILED at step address watch"
        exit 1
    fi

    # Two namespaces: `slaac` wants a link without another router, everything else the name and the time server.
    MAIN=""
    SLAAC=""
    for suite in ${ONLY//,/ }; do
        if [[ $suite == slaac ]]; then SLAAC=slaac; else MAIN="${MAIN:+$MAIN,}$suite"; fi
    done
    LOG="$BUILD/hostcheck.log"
    : >"$LOG"
    status=0
    avahi_plan
    if [[ -n $SERVICES_SKIP ]]; then
        ALLOWED_SKIPS+=("$MDNS_LOOKUP_SKIP")
        [[ ",$MAIN," == *",services,"* ]] && echo "$AVAHI_NOTE" | tee -a "$LOG"
    fi
    if [[ -n $MAIN ]]; then
        echo "=== suites: $MAIN"
        # The time server is this shell's job %1: it ends with the suites. No braces in the inner script: net_ns.py
        # fills {ip4} into every argument with str.format.
        # shellcheck disable=SC2016 # the inner script's variables are the inner shell's
        python3 -B "$NET_NS" --node "$BUILD/$PROGRAM" ${WIRE_ARGS[@]+"${WIRE_ARGS[@]}"} --dhcp \
            --name pool.ntp.org=192.0.2.1 -- \
            bash -c 'python3 -B "$0/host_time_server.py" & sleep 0.5
                     if [ -z "$5" ]; then
                         if ! bash "$0/ns_avahi.sh" up "$4" hostcheck-peer tap0; then kill %1; exit 1; fi
                         bash "$0/run_all.sh" "$1" $2 --no-board --only "$3"; rc=$?
                         bash "$0/ns_avahi.sh" down "$4"
                     else
                         bash "$0/run_all.sh" "$1" $2 --no-board --only "$3" --services-skip "$5"; rc=$?
                     fi
                     kill %1 2> /dev/null; exit $rc' \
            "$HERE" '{ip4}' "$QUICK" "$MAIN" "$BUILD/ns_avahi" "$SERVICES_SKIP" 2>&1 | tee -a "$LOG"
        status=${PIPESTATUS[0]}
    fi
    if [[ -n $SLAAC ]] && ((status == 0)); then
        echo "=== suites: slaac (a link nobody else advertises on)"
        python3 -B "$NET_NS" --node "$BUILD/$PROGRAM" ${WIRE_ARGS[@]+"${WIRE_ARGS[@]}"} --dhcp --no-router -- \
            bash "$HERE/run_all.sh" '{ip4}' $QUICK --no-board --only slaac 2>&1 | tee -a "$LOG"
        status=${PIPESTATUS[0]}
    fi
    # Every line that says "skip" (the suites' own counts aside), but for the allowed ones.
    skipped="$(sed 's/\x1b\[[0-9;]*m//g' "$LOG" | grep -iE '\[skip\]|SKIPPED' | grep -vE '^ *-->')"
    for allowed in "${ALLOWED_SKIPS[@]}"; do
        skipped="$(printf '%s\n' "$skipped" | grep -vE "$allowed")"
    done
    if [[ -n "$skipped" ]]; then
        echo "$skipped"
        echo "hostcheck: FAILED - something of the list skipped (the lines above): the list says it runs whole"
        exit 1
    fi
    if ((status == 3)); then
        echo "hostcheck: FAILED - the program did not come up, died, or left a sanitizer report"
        exit 1
    fi
    if ((status != 0)); then
        echo "hostcheck: FAILED - run_all.sh exit $status"
        exit 1
    fi
    echo "hostcheck: ALL GREEN  ($ONLY against $BUILD/$PROGRAM${WIRE:+, across the wire $WIRE seed $WIRE_SEED})"
    exit 0
}
