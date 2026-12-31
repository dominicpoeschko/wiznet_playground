#!/usr/bin/env bash
# Grant raw-socket capability to the third-party test suites, so they can be
# run without sudo afterwards.
#
#     sudo ./scripts/enable_external_suites.sh
#
# These are OTHER PEOPLE'S BINARIES, and a capability on them is permanent
# until the package is upgraded (which silently drops it - rerun this script
# after an update). Everything here needs CAP_NET_RAW because it builds packets
# the kernel would otherwise refuse to send.
#
# What each one is for:
#   nmap            OS detection sends deliberately malformed and unusual TCP
#                   probes (T1-T7, ECN, odd flag combinations) - the closest
#                   thing to a free conformance suite for a small stack.
#   implementation6 THC-IPv6's implementation checker: a long series of IPv6
#                   edge cases against one target.
#   fragmentation6  IPv6 fragmentation attacks and edge cases.
#   thcping6        crafted ICMPv6 with arbitrary extension headers.
#   firewall6       ACL/filter bypass techniques against one target port.
#
# Deliberately NOT granted: the THC flooding tools (flood_router6,
# flood_advertise6, dos-new-ip6, ...). They spray the whole link and would
# disrupt every other machine on it, not just the device under test.

set -eu

if [[ $EUID -ne 0 ]]; then
    echo "run me with sudo" >&2
    exit 1
fi

granted=0
for tool in /usr/bin/nmap /usr/bin/implementation6 /usr/bin/fragmentation6 \
    /usr/bin/thcping6 /usr/bin/firewall6; do
    if [[ -x "$tool" ]]; then
        setcap cap_net_raw,cap_net_admin+eip "$tool"
        echo "granted CAP_NET_RAW: $tool"
        granted=$((granted + 1))
    else
        echo "not installed, skipped: $tool"
    fi
done

echo
echo "$granted binaries enabled. Install anything missing with:"
echo "    pacman -S --needed nmap thc-ipv6"
