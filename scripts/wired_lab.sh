#!/usr/bin/env bash
# The two wired lab ports of this host: one board each, each on a network of its own.
#
#     ./scripts/wired_lab.sh            # set both up (idempotent), then show them
#     ./scripts/wired_lab.sh status     # show them, change nothing
#
#   board   connection   host address    port (default)   the board
#   W5500   wiznet-lab   10.42.0.1/24    enp6s0f1         leases 10.42.0.65: devcheck's and the justfile's wired address
#   CH390   ch390-lab    10.45.0.1/24    enp6s0f0         found by mDNS (rp2350-ch390), any lease
#
# Another port:  W5500_PORT=enp6s0f0 CH390_PORT=enp6s0f1 ./scripts/wired_lab.sh
#
# WHY TWO NETWORKS AND NOT A BRIDGE. Both boards run the same suites, and the suites own their link: they start the
# device's DHCP and DHCPv6 servers, send router advertisements, claim the device's mDNS name, become its PTP master and
# capture everything on the interface. On one segment each board would answer the other's tests - the W5500 board's
# DHCP server leasing an address to the CH390 board is the kind of failure that looks like a driver bug for an
# afternoon. 10.43.0.0/24 is the T1S segment (t1s-lab), 10.44.0.0/24 the radio's access point.
#
# WHY THE ADDRESSES ARE WRITTEN OUT. Both connections are `ipv4.method shared` (NetworkManager runs dnsmasq for DHCP and
# DNS on the port, and NAT behind it - docs/TESTING.md, "The isolated test network"). Left to itself a shared
# connection takes 10.42.0.1 when it is the first one up and 10.42.1.1 when it is the second, so which board got which
# subnet would depend on the order the cables were plugged in. The W5500 board's tooling expects 10.42.0.65, so its
# network is 10.42.0.0/24 by name.
#
# The W5500 board keeps 10.42.0.0/24 and the CH390 gets the new one because the W5500's address is in a dozen
# defaults (devcheck.sh, the justfile, the suites' fallbacks) and the CH390's is in none: it is looked up.
#
# A board that already holds a lease from the other network keeps it until it renews or its link drops: reflash or
# reset it after the first run of this (devcheck.sh does). Needs no root where the user may change system connections
# (`nmcli general permissions`, settings.modify.system); with sudo otherwise.
#
# To undo:  nmcli con delete ch390-lab; nmcli con modify wiznet-lab connection.interface-name enp6s0f0 ipv4.addresses ""

set -euo pipefail

W5500_PORT=${W5500_PORT:-enp6s0f1}
CH390_PORT=${CH390_PORT:-enp6s0f0}

command -v nmcli >/dev/null || {
    echo "nmcli is missing: this sets the ports up through NetworkManager" >&2
    exit 1
}

status() {
    local name port
    for name in wiznet-lab ch390-lab; do
        port=$(nmcli -g connection.interface-name con show "$name" 2>/dev/null || true)
        if [[ -z $port ]]; then
            printf '%-11s not set up\n' "$name"
            continue
        fi
        printf '%-11s %-10s %-16s carrier %s  %s\n' "$name" "$port" \
            "$(ip -4 -br addr show "$port" 2>/dev/null | awk '{print $3}')" \
            "$(cat "/sys/class/net/$port/carrier" 2>/dev/null || echo '?')" \
            "$(nmcli -g GENERAL.STATE dev show "$port" 2>/dev/null || true)"
        # Who has a lease there: the boards, by the MAC their image carries.
        ip -4 neigh show dev "$port" 2>/dev/null | awk '$2 == "lladdr" {printf "            %s %s\n", $1, $3}'
    done
}

# One port: the connection exists, names this port, has this address, and is up.
ensure() {
    local name=$1 port=$2 address=$3
    [[ -e /sys/class/net/$port ]] || {
        echo "no interface $port (set W5500_PORT / CH390_PORT)" >&2
        exit 1
    }
    if nmcli -g connection.id con show "$name" >/dev/null 2>&1; then
        nmcli con modify "$name" connection.interface-name "$port" \
            ipv4.method shared ipv4.addresses "$address" ipv6.method link-local connection.autoconnect yes
    else
        nmcli con add type ethernet ifname "$port" con-name "$name" \
            ipv4.method shared ipv4.addresses "$address" ipv6.method link-local connection.autoconnect yes >/dev/null
    fi
    nmcli con up "$name" ifname "$port" >/dev/null
}

case "${1:-up}" in
status) status ;;
up)
    [[ $W5500_PORT != "$CH390_PORT" ]] || {
        echo "the two boards need two ports" >&2
        exit 1
    }
    # The W5500's network first: if wiznet-lab sits on the port the CH390 is to get, this moves it off.
    ensure wiznet-lab "$W5500_PORT" 10.42.0.1/24
    ensure ch390-lab "$CH390_PORT" 10.45.0.1/24
    status
    ;;
*)
    echo "usage: $0 [up|status]" >&2
    exit 2
    ;;
esac
