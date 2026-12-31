#!/usr/bin/env bash
# The reference measurement: what this cable carries between two healthy nodes,
# with no firmware anywhere in the picture.
#
#     sudo -v && ./scripts/t1s_two_node.sh            # CSMA/CD, TCP and UDP
#     ./scripts/t1s_two_node.sh --plca                # again with PLCA, A/B
#     ./scripts/t1s_two_node.sh --seconds 20
#
# WHY THIS EXISTS
#
# When the RP2350 finally sits on this segment and moves 3 Mbit/s, there are two
# possible explanations and no way to tell them apart: the driver is leaving
# most of the medium unused, or the medium on this bench is not carrying much.
# AN5992 section 10 reports 9.43 Mbit/s UDP between two nodes, but that is
# Microchip's cable and Microchip's termination.
#
# So this measures OURS, before the board exists. Two EVB-LAN8670-USB sticks,
# two ordinary Linux network stacks, iperf3 between them. Whatever comes out is
# the ceiling every firmware number is a fraction of - and if it comes out at
# 3 Mbit/s, the problem was never going to be the firmware.
#
# WHY NAMESPACES
#
# Two sticks in one host do NOT talk to each other over the cable. A datagram
# addressed to a local address is delivered locally whatever interface it was
# aimed at, so the naive version of this test measures memcpy and reports a
# spectacular result. Each stick therefore gets its own network namespace,
# which is what forces the frames onto the wire.
#
# That needs root, and it is the only thing here that does. Everything is torn
# down on exit - including on Ctrl-C - because a stick left in a namespace
# disappears from the host entirely and looks like a dead board.

# THE BRACES: the body below is one { ... } group ending in an exit, so bash
# parses it whole before it runs and an edit to this file during a run cannot
# reach the running copy (why: "THE BRACES" in scripts/devcheck.sh). Keep new
# code inside the braces.
{

    set -uo pipefail

    SECONDS_PER_RUN=10
    WITH_PLCA=0
    NODE_COUNT=8

    while [[ $# -gt 0 ]]; do
        case "$1" in
        --seconds)
            SECONDS_PER_RUN="$2"
            shift 2
            ;;
        --plca)
            WITH_PLCA=1
            shift
            ;;
        --node-count)
            NODE_COUNT="$2"
            shift 2
            ;;
        *)
            echo "usage: $0 [--seconds N] [--plca] [--node-count N]" >&2
            exit 2
            ;;
        esac
    done

    HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    GREEN=$'\033[32m'
    RED=$'\033[31m'
    YELLOW=$'\033[33m'
    CYAN=$'\033[36m'
    RESET=$'\033[0m'

    # Its own subnet, distinct from the segment's 10.43.0.0/24: this measurement
    # runs in namespaces that know nothing about the bench's DHCP server, and
    # borrowing its addresses would make a lease collision look like packet loss.
    NS_A=t1s-ref-a
    NS_B=t1s-ref-b
    ADDR_A=10.43.9.1
    ADDR_B=10.43.9.2
    PREFIX=24

    # Exit 3 is SKIPPED - the run_all.sh convention. "Could not run here" is never
    # a pass, and never a failure either.
    SKIPPED=3

    # `list`, not `nodes`: the human table carries a header and a footnote, and
    # parsing those made this script believe a warning line was a second stick.
    mapfile -t STICKS < <("$HERE/t1s_lab.sh" list)
    if [[ ${#STICKS[@]} -lt 2 ]]; then
        echo "${YELLOW}SKIPPED${RESET}: this needs two EVB-LAN8670-USB sticks, found ${#STICKS[@]}."
        echo "  Plug in a second one - the whole point is two nodes on the same segment."
        exit $SKIPPED
    fi

    DEV_A="$(echo "${STICKS[0]}" | awk '{print $2}')"
    DEV_B="$(echo "${STICKS[1]}" | awk '{print $2}')"
    SER_A="$(echo "${STICKS[0]}" | awk '{print $1}')"
    SER_B="$(echo "${STICKS[1]}" | awk '{print $1}')"

    command -v iperf3 >/dev/null || {
        echo "${RED}iperf3 not found${RESET}" >&2
        exit 2
    }

    echo "node A: $DEV_A (serial $SER_A) -> $ADDR_A in netns $NS_A"
    echo "node B: $DEV_B (serial $SER_B) -> $ADDR_B in netns $NS_B"
    echo

    sqi() { ethtool "$1" 2>/dev/null | awk '/SQI:/{print $2}'; }
    echo "signal quality before: $DEV_A $(sqi "$DEV_A")  $DEV_B $(sqi "$DEV_B")"

    cleanup() {
        echo
        echo "restoring..."
        sudo ip netns pids "$NS_A" 2>/dev/null | xargs -r sudo kill 2>/dev/null
        sudo ip netns pids "$NS_B" 2>/dev/null | xargs -r sudo kill 2>/dev/null
        # Deleting the namespace returns the physical interface to the host: the
        # kernel moves devices that are not namespace-local back to the initial
        # namespace when the last one holding them goes away.
        sudo ip netns del "$NS_A" 2>/dev/null
        sudo ip netns del "$NS_B" 2>/dev/null
        sleep 1
        # And PLCA off again, whatever this run did with it. A stick left as a
        # coordinator changes every later measurement on this bench silently -
        # the same reason the netem helper holds its qdisc rather than adding it.
        for dev in "$DEV_A" "$DEV_B"; do
            [[ -e "/sys/class/net/$dev" ]] && sudo ethtool --set-plca-cfg "$dev" enable off 2>/dev/null
        done
        echo "${GREEN}both sticks are back on the host, PLCA off${RESET}"
    }
    trap cleanup EXIT INT TERM

    setup_node() {
        local ns="$1" dev="$2" addr="$3"
        sudo ip netns add "$ns" || return 1
        sudo ip link set "$dev" netns "$ns" || return 1
        sudo ip -n "$ns" link set lo up
        sudo ip -n "$ns" link set "$dev" up || return 1
        sudo ip -n "$ns" addr add "$addr/$PREFIX" dev "$dev" || return 1
        return 0
    }

    set_plca() {
        local ns="$1" dev="$2" id="$3"
        if [[ "$WITH_PLCA" -eq 1 ]]; then
            sudo ip netns exec "$ns" ethtool --set-plca-cfg "$dev" enable on \
                node-id "$id" node-cnt "$NODE_COUNT" to-tmr 0x20 burst-cnt 0x0 burst-tmr 0x80
        else
            sudo ip netns exec "$ns" ethtool --set-plca-cfg "$dev" enable off
        fi
    }

    echo
    echo "${CYAN}bringing both sticks into namespaces (needs root)${RESET}"
    setup_node "$NS_A" "$DEV_A" "$ADDR_A" || {
        echo "${RED}could not set up node A${RESET}" >&2
        exit 1
    }
    setup_node "$NS_B" "$DEV_B" "$ADDR_B" || {
        echo "${RED}could not set up node B${RESET}" >&2
        exit 1
    }

    # Node A is identifier 0 - the coordinator, and exactly one node may be.
    set_plca "$NS_A" "$DEV_A" 0
    set_plca "$NS_B" "$DEV_B" 1
    if [[ "$WITH_PLCA" -eq 1 ]]; then
        echo "PLCA on: A=coordinator(0) B=follower(1) count=$NODE_COUNT"
        # The beacon takes a moment to be seen, and a follower that has not seen
        # one yet reports its link down - measuring through that reports the
        # startup, not the medium.
        sleep 2
        sudo ip netns exec "$NS_B" ethtool "$DEV_B" | grep -i "plca status" || true
    else
        echo "PLCA off: plain CSMA/CD (the bench default)"
    fi

    echo
    echo "${CYAN}reachability${RESET}"
    if sudo ip netns exec "$NS_B" ping -c 3 -W 2 "$ADDR_A" >/dev/null 2>&1; then
        echo "  ${GREEN}B reaches A${RESET}"
    else
        echo "  ${RED}B cannot reach A${RESET} - check termination, wiring and (if enabled) that"
        echo "  both ends agree on the PLCA node count. Nothing below will mean anything."
        exit 1
    fi

    sudo ip netns exec "$NS_A" iperf3 -s -1 --daemon --pidfile /tmp/t1s-iperf3.pid >/dev/null 2>&1
    sleep 1

    echo
    echo "${CYAN}TCP, ${SECONDS_PER_RUN}s${RESET}  (half duplex: the ACKs contend with the data)"
    sudo ip netns exec "$NS_B" iperf3 -c "$ADDR_A" -t "$SECONDS_PER_RUN" -i 2 |
        tail -6

    sudo ip netns exec "$NS_A" iperf3 -s -1 --daemon --pidfile /tmp/t1s-iperf3.pid >/dev/null 2>&1
    sleep 1
    echo
    echo "${CYAN}UDP at 10 Mbit/s offered, ${SECONDS_PER_RUN}s${RESET}  (AN5992 section 10 reports 9.43 Mbit/s here)"
    sudo ip netns exec "$NS_B" iperf3 -c "$ADDR_A" -u -b 10M -t "$SECONDS_PER_RUN" -i 2 |
        tail -6

    echo
    echo "signal quality after: $(sudo ip netns exec "$NS_A" ethtool "$DEV_A" 2>/dev/null | awk '/SQI:/{print $2}') / $(sudo ip netns exec "$NS_B" ethtool "$DEV_B" 2>/dev/null | awk '/SQI:/{print $2}')"
    echo
    echo "Record these numbers in docs/T1S_LAB.md - they are the ceiling every"
    echo "firmware measurement on this segment is a fraction of."
    exit
}
