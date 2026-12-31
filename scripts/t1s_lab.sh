#!/usr/bin/env bash
# The 10BASE-T1S bench: bring the host onto the segment, and say what is on it.
#
#     ./scripts/t1s_lab.sh nodes            # what EVB-LAN8670-USB sticks are plugged in
#     ./scripts/t1s_lab.sh up               # host becomes node 0: address, DHCP, DNS, NAT - and PLCA 0..1 of 3 (bench default)
#     ./scripts/t1s_lab.sh status           # the segment, end to end
#     ./scripts/t1s_lab.sh plca on 0 8      # this stick becomes the PLCA coordinator
#     ./scripts/t1s_lab.sh plca off         # back to CSMA/CD (PLCA is the bench default since 2026-08-29)
#     ./scripts/t1s_lab.sh capture seg.pcap 30
#     ./scripts/t1s_lab.sh down
#
# The two `plca` forms above need sudo. After
# `sudo ./scripts/enable_t1s_tests.sh` has run once, these do not, and they
# number every stick on the bench at the same time rather than one in isolation:
#
#     ./scripts/t1s_lab.sh with-plca <cmd>  # PLCA on for the lifetime of <cmd>
#     ./scripts/t1s_lab.sh plca-hold        # ... and it stays on until
#     ./scripts/t1s_lab.sh plca-release     #     you release it
#     ./scripts/t1s_lab.sh plca-ensure      # the bench default (nodes 0..1 of 3), idempotent; `up` and devcheck call it
#                                           # (it asks the sticks: a hold they have lost is renewed)
#
# Both are LEASES. A PLCA configuration left behind is silent and fails in the
# direction that looks like dead hardware, so nothing here sets it without also
# owning putting it back.
#
# WHY THIS EXISTS
#
# A 10BASE-T1S segment is not a link. It is a shared multidrop bus, and the
# host is a NODE on it like every other - which is the whole difference from
# `wiznet-lab` (scripts/wired_lab.sh), where the host is one end of a point-to-point wire
# into a switch. Three consequences drive everything below:
#
#   * There is no switch, so nothing learns addresses and nothing filters:
#     ONE dongle in promiscuous mode sees every frame on the segment,
#     including frames between two other nodes. Capture needs no tap and no
#     port mirror - see `capture`.
#   * PLCA is a property of the SEGMENT, not of a node. Every node has to agree
#     on the node count and hold a distinct identifier or the segment is worse
#     off than with no PLCA at all, so `plca` here is a bench-wide decision and
#     the script says so rather than configuring one stick in isolation.
#   * Linux does not keep PLCA settings across a replug (AN5992 section 9), and
#     the dongles enumerate under a port-dependent name (enp0s20f0u6u1u2...),
#     so neither the name nor the configuration can be assumed. Everything here
#     is found by USB vendor:product and keyed by the stick's SERIAL, which is
#     the only stable identity these boards have.
#
# The device under test takes its address by DHCP, so `up` puts the host in
# NetworkManager's `shared` mode: dnsmasq for DHCP and DNS, and NAT out to the
# real network. Same recipe as the wired bench, different subnet, so both can
# be plugged in at once.

# THE BRACES: the body below is one { ... } group ending in an exit, so bash
# parses it whole before it runs and an edit to this file during a run cannot
# reach the running copy (why: "THE BRACES" in scripts/devcheck.sh). Keep new
# code inside the braces.
{

    set -uo pipefail

    # EVB-LAN8670-USB: Microchip 10BASE-T1S stick, SMSC95xx MAC + LAN8670 PHY.
    readonly USB_VENDOR=184f
    readonly USB_PRODUCT=0051

    # The T1S segment's own subnet. Deliberately NOT 10.42.0.0/24: that is what
    # NetworkManager's shared mode picks by default and what the wired bench
    # (`wiznet-lab`; 10.45.0.0/24 is `ch390-lab`: scripts/wired_lab.sh) already
    # uses, and having them all plugged in at once is the normal case here.
    SUBNET="${T1S_SUBNET:-10.43.0}"
    HOST_ADDR="${T1S_HOST_ADDR:-${SUBNET}.1/24}"
    CON_NAME="${T1S_CON:-t1s-lab}"

    GREEN=$'\033[32m'
    RED=$'\033[31m'
    YELLOW=$'\033[33m'
    CYAN=$'\033[36m'
    DIM=$'\033[2m'
    RESET=$'\033[0m'

    die() {
        echo "${RED}$*${RESET}" >&2
        exit 1
    }

    note() { echo "${YELLOW}$*${RESET}"; }

    # --------------------------------------------------------------------------
    # Finding the sticks
    #
    # Not by interface name: that encodes the USB port path, so moving a stick to
    # another socket renames it and any saved profile stops matching. The serial
    # is printed on the enumeration line in dmesg and never changes.
    # --------------------------------------------------------------------------
    # Prints "serial ifname mac" per stick, sorted by serial - so "node 0" means
    # the same stick tomorrow.
    t1s_devices() {
        local iface usb vendor product serial mac
        for iface in /sys/class/net/*; do
            [[ -e "$iface/device" ]] || continue
            usb="$(readlink -f "$iface/device/..")" || continue
            [[ -f "$usb/idVendor" ]] || continue
            vendor="$(<"$usb/idVendor")"
            product="$(<"$usb/idProduct")"
            [[ "$vendor" == "$USB_VENDOR" && "$product" == "$USB_PRODUCT" ]] || continue
            serial="$(cat "$usb/serial" 2>/dev/null || echo unknown)"
            mac="$(<"$iface/address")"
            echo "$serial ${iface##*/} $mac"
        done | sort
    }

    # The stick this command acts on: $T1S_DEV, or --dev, or the lowest serial.
    pick_device() {
        if [[ -n "${T1S_DEV:-}" ]]; then
            echo "$T1S_DEV"
            return 0
        fi
        local first
        first="$(t1s_devices | head -1 | awk '{print $2}')"
        [[ -n "$first" ]] || die "no EVB-LAN8670-USB found (looked for USB ${USB_VENDOR}:${USB_PRODUCT})
Plug one in, or set T1S_DEV=<ifname> if it is behind something exotic."
        echo "$first"
    }

    plca_line() {
        # `--get-plca-cfg` needs no privileges; setting it does.
        ethtool --get-plca-cfg "$1" 2>/dev/null |
            awk '/Enabled:/{e=$2} /local node ID:/{id=$4} /Node count:/{n=$3}
             END{if(e=="")print "unsupported"; else printf "%s id=%s count=%s", e, id, n}'
    }

    link_line() {
        ethtool "$1" 2>/dev/null |
            awk '/Link detected:/{l=$3} /SQI:/{s=$2} /PLCA status:/{p=$3}
             END{printf "link=%s sqi=%s plca=%s", (l?l:"?"), (s?s:"-"), (p?p:"-")}'
    }

    # --------------------------------------------------------------------------
    # Subcommands
    # --------------------------------------------------------------------------
    # Machine-readable: "serial ifname mac" per stick and nothing else, for the
    # other scripts on this bench. `nodes` is for people and prints a table plus a
    # warning; parsing that is how t1s_two_node.sh once decided a footnote was a
    # second stick.
    cmd_list() { t1s_devices; }

    cmd_nodes() {
        local found=0
        printf "%-10s %-18s %-18s %-28s %s\n" SERIAL INTERFACE MAC LINK PLCA
        while read -r serial iface mac; do
            found=1
            printf "%-10s %-18s %-18s %-28s %s\n" \
                "$serial" "$iface" "$mac" "$(link_line "$iface")" "$(plca_line "$iface")"
        done < <(t1s_devices)
        [[ $found -eq 1 ]] || note "no EVB-LAN8670-USB sticks found (USB ${USB_VENDOR}:${USB_PRODUCT})"
        # "Link detected: yes" on a segment with nothing else on it is NOT a bug
        # and not evidence of a peer. With PLCA disabled 10BASE-T1S has no link
        # state at all - the PHY reports the transceiver, not the medium - which is
        # the same reason the firmware's link_up() is a constant in CSMA/CD mode
        # (kvasir_devices/docs/Net/Tc6.md, "ready() is not link_up()"). Under PLCA the
        # `plca=` field above is the one that means something.
        echo "${DIM}link=yes with PLCA off says nothing about peers; only plca= does.${RESET}"
        echo "${DIM}sqi reads 0/31 until the PHY has received traffic - a cold read is not a verdict.${RESET}"
    }

    cmd_up() {
        local dev
        dev="$(pick_device)" || exit 1
        local mac
        mac="$(<"/sys/class/net/$dev/address")"

        if nmcli -t -f NAME con show | grep -qx "$CON_NAME"; then
            note "profile $CON_NAME exists; re-binding it to $dev ($mac)"
            nmcli con mod "$CON_NAME" 802-3-ethernet.mac-address "$mac" \
                ipv4.method shared ipv4.addresses "$HOST_ADDR" ipv6.method link-local ||
                die "could not modify $CON_NAME"
        else
            # Bound to the MAC, not to the interface name: the name follows the USB
            # port and the MAC follows the stick.
            nmcli con add type ethernet con-name "$CON_NAME" ifname "" \
                802-3-ethernet.mac-address "$mac" \
                ipv4.method shared ipv4.addresses "$HOST_ADDR" \
                ipv6.method link-local connection.autoconnect yes ||
                die "could not create $CON_NAME"
        fi
        nmcli con up "$CON_NAME" || die "could not activate $CON_NAME"
        # PLCA is the bench default (2026-08-29): the device boots as node 2 of 3
        # (ApplicationConfig.hpp, Tc6Link), so a segment whose sticks are still on
        # CSMA/CD has no beacon and the device never joins. Arm the hold here, once,
        # and leave it - it is a lease that outlives this command on purpose.
        ensure_plca_default || true

        echo "${GREEN}segment up${RESET}: $dev is ${HOST_ADDR%%/*}, serving DHCP/DNS on ${SUBNET}.0/24"
        echo "  the device under test should appear as a lease; watch with:"
        echo "    ./scripts/t1s_lab.sh leases"
    }

    cmd_down() {
        nmcli con down "$CON_NAME" 2>/dev/null
        echo "${GREEN}segment down${RESET} (profile $CON_NAME kept; 'nmcli con delete $CON_NAME' to remove it)"
    }

    cmd_leases() {
        # NetworkManager's shared mode runs one dnsmasq per connection and keeps
        # its leases here. Reading the file beats `ip neigh`: a lease records what
        # the device ASKED to be called, which is how you tell the rp2350-t1s build
        # from anything else on the bench.
        local f
        for f in /var/lib/NetworkManager/dnsmasq-*.leases; do
            [[ -e "$f" ]] || continue
            grep -q "${SUBNET}\." "$f" || continue
            echo "${CYAN}$f${RESET}"
            awk '{printf "  %-16s %-18s %s\n", $3, $2, $4}' "$f"
        done
    }

    cmd_status() {
        cmd_nodes
        echo
        local dev state
        dev="$(pick_device)" || exit 1
        state="$(nmcli -t -f GENERAL.STATE device show "$dev" 2>/dev/null | cut -d: -f2-)"
        echo "host node : $dev  ${DIM}(${state:-unknown})${RESET}"
        ip -4 -br addr show "$dev" | sed 's/^/  /'
        ip -6 -br addr show "$dev" | sed 's/^/  /'
        echo
        echo "leases:"
        cmd_leases
        echo
        # Anything answering on the segment other than us. ip neigh only knows what
        # we have talked to, so provoke it first - a ping to the subnet broadcast
        # is answered by ordinary hosts and ignored by the firmware under test
        # (it refuses subnet-broadcast traffic on purpose, see the host-address
        # screening work), so treat silence as inconclusive, not as empty.
        ping -c 2 -W 1 -b "${SUBNET}.255" >/dev/null 2>&1
        echo "neighbours seen on ${SUBNET}.0/24:"
        ip -4 neigh show dev "$dev" | sed 's/^/  /' || true
    }

    cmd_plca() {
        local mode="${1:-}"
        local id="${2:-0}"
        local count="${3:-8}"
        local dev
        dev="$(pick_device)" || exit 1

        case "$mode" in
        on)
            # An identifier at or above the node count is never granted a transmit
            # opportunity (DS60001734F 7.2): the node counts opportunities from the
            # beacon and its own never comes round. It associates, it reports PLCA
            # up, and it never speaks - so refuse the configuration here rather
            # than debug it on the wire.
            if [[ "$id" -ge "$count" ]]; then
                die "node-id $id is not below node-count $count - that node would never transmit"
            fi
            # to-tmr and burst are the chip defaults the firmware also leaves alone
            # (Lan8650BringUp.hpp: burst count 0, burst timer 0x80). 0x20 is 32 bit
            # times = 3.2 us at 10 Mbit/s, which is the LAN8650's default and the
            # value the data sheet says suits any Clause 147 segment. It MUST be
            # identical on every node (DS60001734F 7.2), which is why it is passed
            # explicitly rather than left out. Whether ethtool preserves attributes
            # it was not given is UNVERIFIED here - it is the kind of assumption
            # that holds until a version bump, and the failure it would produce is
            # one node quietly on a different TO timer, which is a segment that
            # half works. Passing every field makes the question moot; the helper
            # in tools/t1s_plca_helper.c does the same, reading the six values back
            # and writing them through unchanged.
            sudo ethtool --set-plca-cfg "$dev" enable on node-id "$id" node-cnt "$count" \
                to-tmr 0x20 burst-cnt 0x0 burst-tmr 0x80 ||
                die "could not enable PLCA on $dev"
            echo "${GREEN}$dev is now a PLCA node${RESET}: id=$id of count=$count"
            [[ "$id" == "0" ]] && echo "  it is the COORDINATOR - exactly one node on the segment may be."
            echo "  ${YELLOW}every other node must use the same node count${RESET}, and the device's"
            echo "  own identifier is compile-time (NetCfg::Tc6Link) - check it with"
            echo "  'printf \"link\\n\" | nc <device> 8083'."
            ;;
        off)
            sudo ethtool --set-plca-cfg "$dev" enable off || die "could not disable PLCA on $dev"
            echo "${GREEN}$dev is back on CSMA/CD${RESET} (the device boots PLCA 2/3; \`link plca off\` on the admin port to match)"
            ;;
        *)
            echo "usage: $0 plca on [node-id] [node-count] | plca off" >&2
            echo "current:" >&2
            ethtool --get-plca-cfg "$dev" >&2
            exit 2
            ;;
        esac
        echo "${DIM}PLCA settings do NOT survive a replug (AN5992 section 9) - re-run after unplugging.${RESET}"
    }

    cmd_capture() {
        local out="${1:-t1s-segment.pcap}"
        local secs="${2:-30}"
        local dev
        dev="$(pick_device)" || exit 1
        command -v dumpcap >/dev/null || die "dumpcap not found (install wireshark-cli)"
        # No tap, no mirror port: on a multidrop segment promiscuous mode IS the
        # whole segment, including traffic between two other nodes.
        echo "capturing the whole segment on $dev for ${secs}s -> $out"
        dumpcap -i "$dev" -p -a "duration:$secs" -w "$out"
        echo "${GREEN}done${RESET}: $out"
    }

    # --------------------------------------------------------------------------
    # PLCA without sudo, via the capability-bearing helper
    # --------------------------------------------------------------------------
    # Installed once by `sudo ./scripts/enable_t1s_tests.sh`. Holds CAP_NET_ADMIN,
    # refuses any interface that is not an EVB-LAN8670-USB, and restores the
    # previous configuration when its stdin closes. See tools/t1s_plca_helper.c.
    # Overridable so the lease machinery below can be exercised against a stub
    # without CAP_NET_ADMIN. Overriding it only changes which binary runs as
    # you; the capability lives on the installed helper's inode, not here.
    PLCA_HELPER="${PLCA_HELPER:-/usr/local/libexec/kvasir-t1s-plca}"
    HOLD_DIR="${TMPDIR:-/tmp}/kvasir-t1s-plca-hold-$(id -u)"

    require_helper() {
        [[ -x "$PLCA_HELPER" ]] || die "$PLCA_HELPER is not installed.
Run it once:  sudo ./scripts/enable_t1s_tests.sh
That installs a helper holding CAP_NET_ADMIN which can only touch T1S sticks,
so PLCA tests need no sudo afterwards."
    }

    # Start one helper per stick, each as node N of COUNT, coordinator first.
    # Writes each helper's pid and its write-pipe fd into the caller's shell.
    # Identifiers follow the serial order t1s_devices already sorts by, so "node 0"
    # means the same physical stick tomorrow.
    #
    # COUNT defaults to the number of sticks, which is right when the sticks ARE
    # the segment. It is overridable ($2) for the segment this bench actually
    # holds now: sticks plus the RP2350, whose PLCA role is set at runtime over
    # the admin port (`link plca on <id> <count>`) and whose identifier therefore
    # continues the same numbering - sticks 0..n-1, device n. A count below the
    # stick total is refused: it would hand a stick an identifier at or past the
    # cycle, the exact silently-mute state everything here exists to prevent.
    start_plca_holders() {
        local dir="$1" id=0 count
        local -a ifaces
        mapfile -t ifaces < <(t1s_devices | awk '{print $2}')
        count="${2:-${#ifaces[@]}}"
        [[ "$count" =~ ^[0-9]+$ ]] || die "node count must be a number, got '$count'"
        [[ "$count" -ge "${#ifaces[@]}" ]] ||
            die "node count $count is below the ${#ifaces[@]} sticks on this host - some stick would never get a transmit opportunity"
        [[ "${#ifaces[@]}" -ge 1 ]] || die "no EVB-LAN8670-USB found"

        mkdir -p "$dir"
        for iface in "${ifaces[@]}"; do
            # Each helper holds its configuration for as long as this FIFO stays
            # open. Opening it read-write from the shell keeps it open without a
            # second process and without blocking on the missing writer.
            #
            # The pipe is the LAST line of defence, not the first. bash does not
            # mark these descriptors close-on-exec, so the command run under
            # `with-plca` inherits them and so does anything it spawns - a daemon
            # left running would hold the pipe open indefinitely. What actually
            # bounds the lease is the explicit kill in stop_plca_holders on the
            # normal path, and PR_SET_PDEATHSIG inside the helper when this shell
            # dies without reaching it. Verified by inspecting /proc/self/fd from
            # under `with-plca`.
            mkfifo "$dir/$id.pipe" 2>/dev/null || true
            exec {fd}<>"$dir/$id.pipe"
            "$PLCA_HELPER" "$iface" on "$id" "$count" \
                <"$dir/$id.pipe" >"$dir/$id.log" 2>&1 &
            echo "$!" >"$dir/$id.pid"
            echo "$fd" >"$dir/$id.fd"

            # Wait for the helper's "ready" before moving on. Without this a helper
            # that was refused - by ethtool, by the driver, by a stick that went
            # away - would leave the caller running its measurement on a segment
            # with PLCA off while every line above claimed otherwise.
            local waited=0
            while ! grep -q '^ready$' "$dir/$id.log" 2>/dev/null; do
                if ! kill -0 "$(cat "$dir/$id.pid")" 2>/dev/null || [[ "$waited" -ge 50 ]]; then
                    echo "${RED}$iface: PLCA helper did not come up${RESET}" >&2
                    sed 's/^/    /' "$dir/$id.log" >&2
                    return 1
                fi
                sleep 0.1
                waited=$((waited + 1))
            done

            echo "  ${GREEN}$iface${RESET} -> PLCA node $id of $count$([[ $id == 0 ]] && echo ' (COORDINATOR, sends the BEACON)')"
            id=$((id + 1))
        done
    }

    # Remove lease directories whose helpers are all gone.
    #
    # A `with-plca` killed with SIGKILL cannot run its trap, so its mktemp
    # directory outlives it - the CONFIGURATION is still restored, by
    # PR_SET_PDEATHSIG inside the helper, but the empty directory and its two FIFOs
    # stay in /tmp for ever. On a bench where killing a measurement is routine that
    # accumulates. Safe against a concurrent run because a live lease always has a
    # live pid in it: a directory is only removed when every pid it names is gone.
    sweep_stale_lease_dirs() {
        local dir alive pidfile
        for dir in "${TMPDIR:-/tmp}"/kvasir-t1s-plca.*; do
            [[ -d "$dir" ]] || continue
            alive=0
            for pidfile in "$dir"/*.pid; do
                [[ -e "$pidfile" ]] || continue
                kill -0 "$(cat "$pidfile" 2>/dev/null)" 2>/dev/null && alive=1
            done
            [[ "$alive" -eq 0 ]] && rm -rf "$dir"
        done
    }

    stop_plca_holders() {
        local dir="$1"
        [[ -d "$dir" ]] || return 0
        for pidfile in "$dir"/*.pid; do
            [[ -e "$pidfile" ]] || continue
            kill "$(cat "$pidfile")" 2>/dev/null || true
        done
        # The helpers restore the previous configuration on the way out; give them
        # the moment that takes before anyone reads the state back.
        sleep 0.5
        rm -rf "$dir"
    }

    # Configure every stick as a PLCA node, run a command, restore. The lease lasts
    # exactly as long as the command, however the command ends.
    cmd_with_plca() {
        require_helper
        [[ $# -ge 1 ]] || die "usage: $0 with-plca <command> [args...]"

        sweep_stale_lease_dirs

        local dir
        dir="$(mktemp -d "${TMPDIR:-/tmp}/kvasir-t1s-plca.XXXXXX")"
        # shellcheck disable=SC2064
        trap "stop_plca_holders '$dir'" EXIT INT TERM

        echo "${GREEN}PLCA on for the lifetime of this command${RESET}"
        start_plca_holders "$dir" || die "refusing to run the command with PLCA in an unknown state"
        echo

        # Backgrounded and waited for, rather than run in the foreground.
        #
        # bash runs a trap only BETWEEN commands, so with the command in the
        # foreground a SIGTERM aimed at this shell does nothing until that command
        # finishes on its own - measured: `kill -TERM` during `with-plca sleep 30`
        # left PLCA applied for the remaining 30 seconds. Ctrl-C happened to work
        # only because the terminal signals the whole process group. Waiting on a
        # background child makes `wait` return on the signal, so the trap runs at
        # once and the lease ends when it was asked to.
        #
        # Job control is off in a script, so the child is in this shell's process
        # group and keeps the terminal: a command that prompts - `sudo` inside
        # t1s_two_node.sh - still reads the tty normally.
        local rc=0 cmd_pid
        "$@" &
        cmd_pid=$!
        # shellcheck disable=SC2064
        trap "kill -TERM $cmd_pid 2>/dev/null; stop_plca_holders '$dir'; exit 143" INT TERM

        wait "$cmd_pid"
        rc=$?
        # A trap interrupts `wait` before the child is reaped; go round again so rc
        # is the command's status and not 128+signal.
        while kill -0 "$cmd_pid" 2>/dev/null; do
            wait "$cmd_pid"
            rc=$?
        done

        echo
        echo "${DIM}restoring the previous PLCA configuration${RESET}"
        return "$rc"
    }

    # The same lease, but held by a detached supervisor so it survives between shell
    # invocations - for exploring by hand rather than scripting a measurement.
    #
    # The supervisor is what makes this work at all. A helper's lease ends when its
    # stdin closes, so a `plca-hold` that opened the pipes from this shell would
    # release them the instant the shell exited. Something has to outlive the
    # command, and making that something a process (rather than, say, just setting
    # the configuration and walking away) keeps the property that matters: there is
    # always exactly one thing whose job is to put the configuration back, and if it
    # dies for any reason the pipes close and the helpers restore.
    # Whether every stick is, by its own word, the node a hold of COUNT ($1) makes it. No stick at all is a no.
    sticks_are_on_plca() {
        local id=0 iface
        while read -r _ iface _; do
            [[ "$(plca_line "$iface")" == "Yes id=$id count=$1" ]] || return 1
            id=$((id + 1))
        done < <(t1s_devices)
        [[ "$id" -gt 0 ]]
    }

    # The bench default: sticks as PLCA nodes 0 and 1 of 3, the device node 2.
    # Idempotent - a hold the sticks are still on is left alone - and it degrades
    # to a loud warning rather than a failure when the helper is not installed,
    # because the segment is still usable for a device switched to CSMA/CD.
    #
    # It asks the sticks, not the hold's directory: a replug takes the setting and
    # leaves the helpers waiting, so the hold looked active while both sticks were
    # on CSMA/CD and the device alone on PLCA (2026-12-23, a whole trial run).
    BENCH_PLCA_COUNT=3
    ensure_plca_default() {
        if [[ -d "$HOLD_DIR" ]]; then
            if sticks_are_on_plca "$BENCH_PLCA_COUNT"; then
                echo "${DIM}PLCA hold already active (sticks are nodes 0..$((BENCH_PLCA_COUNT - 2)), the device 2, of $BENCH_PLCA_COUNT)${RESET}"
                return 0
            fi
            note "a PLCA hold is there, but the sticks are not on it (a replug takes the setting) - renewing it"
            cmd_plca_release >/dev/null
        fi
        if [[ ! -x "$PLCA_HELPER" ]]; then
            echo "${RED}PLCA helper not installed${RESET} - the sticks stay CSMA/CD, and the device boots PLCA 2/3." >&2
            echo "  Run once:  sudo ./scripts/enable_t1s_tests.sh   then   ./scripts/t1s_lab.sh plca-hold $BENCH_PLCA_COUNT" >&2
            return 1
        fi
        cmd_plca_hold "$BENCH_PLCA_COUNT"
    }

    cmd_plca_hold() {
        require_helper
        [[ ! -d "$HOLD_DIR" ]] || die "a PLCA hold is already active - release it first:
    $0 plca-release"

        mkdir -p "$HOLD_DIR"
        # setsid: its own session and process group, so it is not killed by whatever
        # kills this shell, and `plca-release` can signal the group as a unit.
        setsid "$0" __plca_supervisor "$HOLD_DIR" "${1:-}" </dev/null >"$HOLD_DIR/log" 2>&1 &
        echo "$!" >"$HOLD_DIR/supervisor.pid"

        # Report what actually happened, not what was asked for: the helpers can
        # still refuse, and a hold that half-applied must not print success.
        local waited=0
        while [[ ! -e "$HOLD_DIR/ready" ]] && [[ "$waited" -lt 50 ]]; do
            sleep 0.1
            waited=$((waited + 1))
        done
        if [[ ! -e "$HOLD_DIR/ready" ]]; then
            cat "$HOLD_DIR/log" 2>/dev/null >&2
            stop_plca_holders "$HOLD_DIR"
            die "the PLCA hold did not come up"
        fi
        cat "$HOLD_DIR/holders" 2>/dev/null

        echo
        echo "${YELLOW}This hold persists until you run '$0 plca-release'.${RESET}"
        echo "${DIM}Nothing else restores it - that is the difference from with-plca.${RESET}"
    }

    # Runs detached, started by cmd_plca_hold. Not for direct use.
    cmd_plca_supervisor() {
        local dir="$1" total="${2:-}"
        start_plca_holders "$dir" ${total:+"$total"} >"$dir/holders" || {
            stop_plca_holders "$dir"
            exit 1
        }
        touch "$dir/ready"
        # The helpers' parent (exec keeps the pid) until it is ended, however it is: they get their parent-death signal
        # and restore. Not the pipes: each helper inherits those opened before it, its own too. Not a shell in `wait`
        # with a trap: that one slept through every second TERM, and the hold it left behind put the sticks back on
        # PLCA under the next measurement (2026-12-22).
        exec sleep infinity
    }

    cmd_plca_release() {
        [[ -d "$HOLD_DIR" ]] || die "no PLCA hold is active"
        local pid
        pid="$(cat "$HOLD_DIR/supervisor.pid" 2>/dev/null || true)"
        if [[ -n "$pid" ]]; then
            kill -TERM "$pid" 2>/dev/null || true
            local waited=0
            while kill -0 "$pid" 2>/dev/null && [[ "$waited" -lt 50 ]]; do
                sleep 0.1
                waited=$((waited + 1))
            done
        fi
        # Belt and braces: if the supervisor was already gone its helpers have
        # restored, and this only removes the directory.
        stop_plca_holders "$HOLD_DIR"
        echo "${GREEN}PLCA hold released${RESET} - the previous configuration is back"
        cmd_nodes
    }

    usage() {
        sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//'
        exit 2
    }

    case "${1:-}" in
    nodes) cmd_nodes ;;
    list) cmd_list ;;
    up) cmd_up ;;
    down) cmd_down ;;
    status) cmd_status ;;
    leases) cmd_leases ;;
    plca)
        shift
        cmd_plca "$@"
        ;;
    with-plca)
        shift
        cmd_with_plca "$@"
        ;;
    plca-hold)
        shift
        cmd_plca_hold "$@"
        ;;
    plca-release) cmd_plca_release ;;
    plca-ensure) ensure_plca_default ;;
    __plca_supervisor)
        shift
        cmd_plca_supervisor "$@"
        ;;
    capture)
        shift
        cmd_capture "$@"
        ;;
    *) usage ;;
    esac
    exit
}
