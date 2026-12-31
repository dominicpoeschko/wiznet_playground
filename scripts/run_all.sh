#!/usr/bin/env bash
# Every host suite against one device, in one command.
#
#   ./scripts/run_all.sh 192.168.1.237
#   ./scripts/run_all.sh 192.168.1.237 --quick        # shorter waits, same checks
#   ./scripts/run_all.sh 192.168.1.237 --only services,faults
#   ./scripts/run_all.sh 192.168.1.237 --weather ch390   # and judge each suite's counters (weather.py)
#   ./scripts/run_all.sh 192.168.1.237 --services-skip mdns-lookup   # cases of the services suite left out
#   ./scripts/run_all.sh 192.168.1.237 --wifi-credentials ~/.config/kvasir/wiznet_wifi.conf
#   ./scripts/run_all.sh 192.0.2.10 --no-board       # a program on this PC (hostcheck.sh): there is no board's log
#
# --wifi-credentials FILE (mode 600; scripts/wifi_settings.py): a radio board is given the file's networks first
# (`wifi sta`, `wifi ap`: stored in its flash, kept across reboots), and `ap` / `dhcp-client` join the board's own
# access point with its passphrase. Without it those two skip, as without a free WiFi interface. Never a value on the
# command line or in a log: the file is read by the scripts, and they say "set", never what.
#
# The order is deliberate. `services` runs FIRST and takes a minute: it is the
# only suite that checks mDNS, DNS, SNTP, PTP and slook, and those are the ones
# that fail SILENTLY - the device keeps answering TCP and UDP perfectly while
# name resolution, time and discovery are simply absent. That is exactly how a
# one-short UDP socket budget shipped: every other suite passed.
#
# `raw` and `scenarios` go LAST, and they were not here at all until 2026-08-13.
# Both existed - 21 raw-packet tests and 13 scenarios, the whole negative half of
# the device testing - and neither was in this file, so `devcheck.sh` reported
# ALL GREEN without ever running them. They had not been run in nine days, across
# a Tcp.hpp refactor, the DHCP fixes and the ICMP path-MTU floors. They both
# still passed, which is luck, not evidence: a suite nothing runs is a suite
# nobody notices breaking.
#
# `raw` is last because it injects SYN floods, ARP floods and forged RSTs, and a
# suite that runs after it is measuring a device that has just been attacked.
#
# With --weather <backend> (devcheck.sh gives it the image's) the device's counters are read before and after each
# suite, and a watched one - a drop or a repair - that moved beyond what known/weather.txt allows that board and suite
# fails the suite, as soak.py judges a soak. Not the fault-injection suite: moving them is its job.
#
# Exit status is 0 only if every suite passed.

# THE BRACES: the body below is one { ... } group ending in an exit, so bash
# parses it whole before it runs and an edit to this file during a run cannot
# reach the running copy (why: "THE BRACES" in scripts/devcheck.sh). Keep new
# code inside the braces.
{

    set -u

    HOST="${1:-}"
    if [[ -z "$HOST" || "$HOST" == -* ]]; then
        echo "usage: $0 <device-ip> [--quick] [--only a,b,c] [--skip a,b,c] [--services-skip x,y] [--no-board]" \
            "[--wifi-credentials FILE]" >&2
        echo "suites: t1s services portal switch ap dhcp-client test limits robustness ipv6 scenarios irqload faults dhcp slaac raw" >&2
        exit 2
    fi
    shift

    QUICK=""
    ONLY=""
    SKIP=""
    WEATHER=""
    # Cases of the services suite to leave out (its --skip; it says so for each): what this host cannot offer it.
    SERVICES_SKIP=""
    WIFI_CREDENTIALS=""
    NO_BOARD=""
    while [[ $# -gt 0 ]]; do
        case "$1" in
        --quick)
            QUICK=1
            shift
            ;;
        --only)
            ONLY="$2"
            shift 2
            ;;
        --skip)
            SKIP="$2"
            shift 2
            ;;
        --weather)
            WEATHER="$2"
            shift 2
            ;;
        --no-board)
            NO_BOARD=1
            shift
            ;;
        --services-skip)
            SERVICES_SKIP="$2"
            shift 2
            ;;
        --wifi-credentials)
            WIFI_CREDENTIALS="$2"
            shift 2
            ;;
        *)
            echo "unknown argument: $1" >&2
            exit 2
            ;;
        esac
    done

    HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    # The interface the device is on. The services suite needs it: it captures the
    # link, runs a PTP master on it and joins multicast groups there, none of which
    # can be guessed from the default route when the device is on a test network.
    IFACE="$(ip -4 route get "$HOST" 2>/dev/null | awk '{for(i=1;i<NF;i++) if($i=="dev") print $(i+1); exit}')"
    GREEN=$'\033[32m'
    RED=$'\033[31m'
    YELLOW=$'\033[33m'
    RESET=$'\033[0m'

    wanted() {
        local name="$1"
        [[ -n "$ONLY" && ",$ONLY," != *",$name,"* ]] && return 1
        [[ -n "$SKIP" && ",$SKIP," == *",$name,"* ]] && return 1
        return 0
    }

    declare -a NAMES=() STATUS=()

    # Every suite runs with the DEVICE's own log attached to it.
    #
    # This exists because of one failure that could not be diagnosed: the admin port
    # went unresponsive for fifteen seconds after `spi_wedge`, the suite reported a
    # timeout, and that was the whole record - the device's account of those seconds
    # had scrolled past in a terminal nobody was watching. The device writes it all
    # to build/rtt_log/<target>/, and nothing read those files.
    #
    # So a failed suite now prints what the device said while it failed, and any
    # suite - passing or not - reports an interval it spent SILENT. `Telemetry.hpp`
    # logs twice a second, so silence is unambiguous, and a device that went quiet
    # for two seconds during a green run is exactly what nobody notices otherwise.
    run_suite() {
        local name="$1"
        shift
        wanted "$name" || return 0
        echo
        echo "=================== $name ==================="

        local mark
        mark="$(python3 "$HERE/device_log.py" --mark 2>/dev/null || echo ':0')"
        local started=$SECONDS

        # Exit code 3 is SKIPPED: the suite could not run here (wrong build, no
        # WiFi interface, not from station mode) and tested nothing. It used to
        # return 0 and be listed as a pass - the dhcp-client suite on a wired
        # build was green for a week having never sent a frame. A skip is shown
        # as one and does not fail the run, but it is never a pass.
        local rc=0 snapshots=""
        if [[ -n $WEATHER ]]; then
            snapshots=$(mktemp -d)
            python3 "$HERE/net_metrics.py" "$HOST" --save "$snapshots/before.json" >/dev/null 2>&1 ||
                echo '{}' >"$snapshots/before.json"
        fi
        "$@" || rc=$?
        if [[ -n $snapshots ]]; then
            python3 "$HERE/net_metrics.py" "$HOST" --save "$snapshots/after.json" >/dev/null 2>&1 ||
                echo '{}' >"$snapshots/after.json"
            # Each case ran once, or once with each API: bounds that count what a case leaves waiting are per pass.
            local passes=1
            [[ " $* " == *" --api both "* ]] && passes=2
            # A suite that passed, or could not run whole, with a counter the weather does not allow did not pass.
            if ! python3 "$HERE/weather.py" judge --backend "$WEATHER" --suite "$name" --passes "$passes" \
                --before "$snapshots/before.json" --after "$snapshots/after.json" && [[ $rc -eq 0 || $rc -eq 3 ]]; then
                echo "  ${RED}$name: a counter moved beyond the weather of $WEATHER${RESET} (scripts/known/weather.txt)"
                rc=1
            fi
            rm -rf "$snapshots"
        fi
        if [[ $rc -eq 0 ]]; then
            NAMES+=("$name")
            STATUS+=("pass")
            # Gaps only: a passing suite should not print 25 lines of telemetry,
            # but a stall inside one is still worth knowing about.
            python3 "$HERE/device_log.py" --report "$mark" --label "$name" --gaps-only 2>/dev/null
        elif [[ $rc -eq 3 ]]; then
            NAMES+=("$name")
            STATUS+=("skip")
        else
            NAMES+=("$name")
            STATUS+=("FAIL")
            # The newest log of the build tree is some board's, from another day: it says nothing about this program.
            [[ -z $NO_BOARD ]] || return 0
            echo
            # The VERDICT first, then the raw lines.
            #
            # A failing suite used to print the device's log and stop there, which
            # leaves the most important question unanswered: was the device broken,
            # and if so which way? A reboot, a transmit wedge and an ordinary test
            # failure look identical from up here, and telling them apart by hand
            # cost most of a morning on 2026-08-27 - three times, because the
            # answer was thrown away each time. `device_health.py` answers it in
            # one line, so a failure now carries that line before the evidence.
            echo "  --- device health while '$name' failed ---"
            # `--expect-uptime` turns "the device restarted mid-suite" from
            # something a human might spot into something the run states outright.
            python3 "$HERE/device_health.py" --boot \
                --expect-uptime "$((SECONDS - started))" 2>/dev/null | sed 's/^/  /' ||
                echo "  (device health unavailable)"
            echo
            echo "  --- what the device logged while '$name' failed ---"
            python3 "$HERE/device_log.py" --report "$mark" --label "$name" 2>/dev/null ||
                echo "  (device log unavailable)"
        fi
    }

    # Does this firmware have fault injection compiled in? Asking beats guessing:
    # the wired traits enable it and the radio's do not, and a "not compiled in"
    # reply is not a failure.
    faults_available() {
        printf 'fault\n' | timeout 8 nc -q1 "$HOST" 8083 2>/dev/null | grep -qv "not compiled in"
    }

    # The raw suite needs CAP_NET_RAW, which it gets from a root-owned helper that
    # `sudo ./scripts/enable_raw_tests.sh` installs once. Asking beats guessing here
    # too - but unlike fault injection, a MISSING helper is reported rather than
    # silently skipped. Fault injection genuinely is not compiled into every build;
    # raw packets always apply, so "not installed" is a gap in the run, not a
    # property of the firmware.
    RAW_HELPER=/usr/local/libexec/kvasir-rawsock
    raw_available() {
        [[ -x "$RAW_HELPER" || $EUID -eq 0 ]]
    }

    # Wait for the device to be serving before running anything.
    #
    # This exists because of a failure that looked exactly like a bug and was not:
    # run straight after `devcycle.sh`, the FIRST suite failed with "the device did
    # not answer" while every later suite passed - because flashing returns as soon
    # as the image is written, and the device still has to boot, take a DHCP lease
    # and open its ports. The suite that happened to be first was blamed, and which
    # suite that is depends only on the order in this file.
    #
    # A missing device is still a failure; this only refuses to call "not booted
    # yet" one.
    await_device() {
        local deadline=$((SECONDS + 60))
        while ((SECONDS < deadline)); do
            if printf 'status\n' | timeout 4 nc -q1 "$HOST" 8083 2>/dev/null | grep -q .; then
                return 0
            fi
            sleep 2
        done
        echo "${RED}$HOST never answered on the admin port within 60s${RESET}" >&2
        return 1
    }

    if ! await_device; then
        echo "  [${RED}FAIL${RESET}] device unreachable - no suite was run"
        exit 1
    fi

    # The radio's networks from the file, before any suite moves the board: stored on the board, so the reboots of
    # `switch`, `ap` and `dhcp-client` bring it back to them. A board that is not a radio build says so and is left.
    if [[ -n $WIFI_CREDENTIALS ]]; then
        echo
        echo "=================== wifi credentials ==================="
        if ! python3 -B "$HERE/wifi_settings.py" provision --wifi-credentials "$WIFI_CREDENTIALS" "$HOST"; then
            echo "  [${RED}FAIL${RESET}] the board did not store the networks of $WIFI_CREDENTIALS - no suite was run"
            exit 1
        fi
    fi

    # The link itself, and it runs FIRST on a 10BASE-T1S board for the same reason
    # `services` runs first everywhere else: it is the only suite that can see the
    # failure. Everything below measures THROUGH the SPI bus to the LAN8650, and
    # that bus has never been validated against silicon - a wrong clock phase shows
    # up here as footer parity errors and SYNC losses, and shows up in every other
    # suite as slightly disappointing throughput.
    #
    # It skips (exit 3) on the wired and radio builds, which have no `link` command.
    run_suite t1s python3 "$HERE/net_t1s.py" "$HOST" ${QUICK:+--quick}

    run_suite services python3 "$HERE/net_services.py" "$HOST" ${IFACE:+--iface "$IFACE"} ${QUICK:+--seconds 8} \
        ${SERVICES_SKIP:+--skip "$SERVICES_SKIP"}

    # The provisioning portal. Radio only - it says SKIPPED and passes on a wired
    # board. Its `connect` case is destructive (it takes the device off this
    # network), so it is NOT included here; run it by hand with `--only connect`.
    #
    # BEFORE the throughput suites, not after, and this cost three false failures to
    # learn. `test` and `robustness` deliberately fill the sixteen-slot TCP
    # connection pool; the slots do not come back the instant those suites exit,
    # because a closed connection still occupies one while it finishes closing. A
    # portal request arriving into that gets refused - correctly, by a device that is
    # genuinely out of slots - and the suite reported "no response" as though the
    # HTTP server were broken. Nothing about the portal is load-sensitive on its own:
    # twenty sequential and eighteen concurrent requests measured zero refusals.
    run_suite portal python3 "$HERE/net_portal.py" "$HOST"

    # Moving the radio onto a DIFFERENT network and proving it really moved.
    #
    # Radio only, and it skips itself (loudly, exit 0) on a wired board or on a host
    # with no spare WiFi interface to serve the test access point from - there is
    # nothing to switch to otherwise.
    #
    # It runs HERE, early, for two reasons. The device is in a known-good state, so
    # a failure is the switch's fault rather than the residue of a throughput suite.
    # And it finishes by rebooting the board, which hands every suite after it a
    # freshly booted device - which is what `slaac` wants anyway.
    #
    # It is safe to leave in the normal run because it always puts the board back:
    # the reboot restores the stored network (`wifi`, src/services/WifiSettings.hpp),
    # since what the portal joins is deliberately not stored. That is also why it
    # needs no passphrase from you.
    run_suite switch python3 "$HERE/net_switch.py" "$HOST"

    # The other direction: the device BECOMES the network and this host joins it.
    #
    # `switch` above has the device join an access point we serve; this has it serve
    # one and has us join. Together they are both halves of the only thing the
    # portal exists for, and both are driven through the web page rather than the
    # admin port, because that is how a person drives them.
    #
    # It restores the device itself, over HTTP from the access point side, in a
    # `finally` - and it is the one suite that can strand the board if that fails,
    # which is why the restore is also its last assertion rather than a silent step.
    run_suite ap python3 "$HERE/net_ap.py" "$HOST" ${WIFI_CREDENTIALS:+--wifi-credentials "$WIFI_CREDENTIALS"}

    # The device's DHCP CLIENT, against a server this host controls completely.
    #
    # `dhcp` further down covers the device SERVING addresses; this covers it TAKING
    # one, which nothing did. It needs the raw helper, because it answers DHCP
    # itself rather than borrowing the link's server - two servers on one link is
    # legal and the client picks whichever answers, so anything less would be
    # measuring a race.
    #
    # --quick drops the NAK phase, which costs a further lease interval.
    if wanted dhcp-client && raw_available; then
        run_suite dhcp-client python3 "$HERE/net_dhcp_client.py" "$HOST" ${QUICK:+--quick} \
            ${WIFI_CREDENTIALS:+--wifi-credentials "$WIFI_CREDENTIALS"}
    fi
    run_suite test python3 "$HERE/net_test.py" "$HOST" -m all --api both
    # Resource high-water marks, against ceilings.
    #
    # Placed HERE, and the placement is the whole difficulty. A peak measured on an
    # idle device measures nothing, so it has to follow real load - `test` above has
    # just pushed ~20 Mbit/s both ways. But it must come BEFORE `robustness`,
    # `scenarios` and `faults`, every one of which deliberately exhausts something:
    # `pool-drain`, `arena-starvation`, `pool-saturation` and `fault pool_exhaust`
    # exist precisely to drive these counters to their limits. Run afterwards this
    # suite reports `arena.peak 64 of 64` and two refused allocations and calls them
    # regressions, when they are three other suites doing their job.
    run_suite limits python3 "$HERE/net_limits.py" "$HOST"

    run_suite robustness python3 "$HERE/net_robustness.py" "$HOST" ${QUICK:+--quick}
    run_suite ipv6 python3 "$HERE/net_ipv6.py" "$HOST"

    # --iface is passed, and it is not optional decoration: without it `lossy-link`
    # - the only test in any suite that puts real loss and reordering on the wire -
    # SKIPs.
    #
    # `lossy-link` needs CAP_NET_ADMIN to install the qdisc, and the suite counts a
    # SKIP as a failure ("coverage lost") on purpose - the same rule that caught 21
    # tests reporting numbers without judging them. So this suite reports FAIL until
    # the helper is installed, which is correct: it means the coverage is not being
    # obtained. One command fixes it, once:
    #
    #     sudo ./scripts/enable_netem_tests.sh
    run_suite scenarios python3 "$HERE/net_scenarios.py" "$HOST" ${IFACE:+--iface "$IFACE"}

    # Long interrupts and a cold XIP cache under traffic, in an image built with -DWIZNET_IRQ_LOAD=ON alone
    # (docs/IRQ_LOAD.md): no shipped image has the command, so its absence is not a gap in the run.
    # Before `faults`, which ends with a reboot under load.
    irqload_available() {
        printf 'irqload\n' | timeout 8 nc -q1 "$HOST" 8083 2>/dev/null | grep -q '^irqload '
    }
    if wanted irqload && { [[ ",$ONLY," == *",irqload,"* ]] || irqload_available; }; then
        # no weather for it: what a load moves is judged by the suite itself, as for the faults
        WEATHER="" run_suite irqload python3 "$HERE/net_irqload.py" "$HOST" ${QUICK:+--seconds 2}
    fi

    if wanted faults && faults_available; then
        run_suite faults python3 "$HERE/net_faults.py" "$HOST"
    fi

    # The DHCP servers, driven by a real client. Needs the same AF_PACKET socket as
    # `raw` - replies go to the privileged port 68 - and starts the device's servers
    # over the admin port for the duration, stopping them again however it ends.
    # Gated on its OWN name as well as on the helper, or `--only dhcp` silently runs
    # nothing.
    if wanted dhcp && raw_available; then
        run_suite dhcp python3 "$HERE/net_dhcp_server.py" "$HOST" ${IFACE:+--iface "$IFACE"}
    fi

    # SLAAC and the Router Advertiser.
    #
    # 7/7 on a freshly flashed device, which is what devcheck.sh always gives it.
    # Run twice by hand against the same boot, `slaac-dad` reports SKIPPED and the
    # suite goes red - correctly, because SLAAC here never re-reads an
    # advertisement once a global address exists (see Slaac.hpp), so the DAD probe
    # genuinely cannot be observed a second time. Reflash or power-cycle to re-test.
    if wanted slaac && raw_available; then
        run_suite slaac python3 "$HERE/net_slaac_ra.py" "$HOST" ${IFACE:+--iface "$IFACE"}
    fi

    if wanted raw; then
        if raw_available; then
            run_suite raw python3 "$HERE/net_rawtest.py" "$HOST"
        else
            echo
            echo "${RED}raw suite SKIPPED${RESET}: no $RAW_HELPER"
            echo "  run 'sudo ./scripts/enable_raw_tests.sh' once - 23 negative tests are not running"
            NAMES+=("raw")
            STATUS+=("FAIL")
        fi
    fi

    echo
    echo "===================== ALL SUITES ====================="
    failed=0
    for i in "${!NAMES[@]}"; do
        if [[ "${STATUS[$i]}" == "pass" ]]; then
            printf '  [%spass%s] %s\n' "$GREEN" "$RESET" "${NAMES[$i]}"
        elif [[ "${STATUS[$i]}" == "skip" ]]; then
            printf '  [%sskip%s] %s  (incomplete - some or all of it could not run here)\n' "$YELLOW" "$RESET" "${NAMES[$i]}"
        else
            printf '  [%sFAIL%s] %s\n' "$RED" "$RESET" "${NAMES[$i]}"
            failed=1
        fi
    done
    exit $failed
}
