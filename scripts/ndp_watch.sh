#!/usr/bin/env bash
#
# Watch the NDP / DAD / MLD / ARP chatter on the interface toward the device and
# report which of the expected messages appear. The interesting ones (DAD probes
# and MLD reports) are sent by the device at boot, so:
#
#     ./scripts/ndp_watch.sh <device-addr> [seconds]
#     ... then power-cycle / reset the device while it captures.
#
# Needs root for tcpdump; it re-runs itself under sudo if needed.
# THE BRACES: the body below is one { ... } group ending in an exit, so bash
# parses it whole before it runs and an edit to this file during a run cannot
# reach the running copy (why: "THE BRACES" in scripts/devcheck.sh). Keep new
# code inside the braces.
{

    set -u

    HOST="${1:-2001:db8:0:1:dcad:beff:feef:1}"
    SECS="${2:-15}"

    # Pick the interface the kernel would use to reach the device.
    FAM=-4
    [[ "$HOST" == *:* ]] && FAM=-6
    IFACE=$(ip "$FAM" route get "$HOST" 2>/dev/null | grep -oP 'dev \K\S+' | head -1)
    if [[ -z "${IFACE:-}" ]]; then
        echo "could not determine the interface toward $HOST" >&2
        exit 1
    fi

    # Need root for tcpdump.
    if [[ $EUID -ne 0 ]]; then
        echo "(re-running under sudo for tcpdump)"
        exec sudo "$0" "$HOST" "$SECS"
    fi

    echo "Capturing ICMPv6 + ARP on $IFACE for ${SECS}s (device: $HOST)"
    echo ">>> reset / power-cycle the device now to catch boot-time DAD + MLD <<<"
    echo

    CAP=$(mktemp)
    trap 'rm -f "$CAP"' EXIT
    # 'icmp6' alone only matches when IPv6 next-header == 58; MLD reports carry a
    # Hop-by-Hop Router Alert first (next-header 0), so also capture ip6[6] == 0.
    timeout "$SECS" tcpdump -ln -i "$IFACE" 'icmp6 or arp or (ip6[6] == 0)' >"$CAP" 2>/dev/null

    # Categorise (one line per packet without -v).
    dad=$(grep 'neighbor solicitation' "$CAP" | grep -c ':: >')                            # NS from :: = DAD (any host)
    dad_dev=$(grep 'neighbor solicitation' "$CAP" | grep ':: >' | grep -c "who has $HOST") # ours
    ns=$(grep 'neighbor solicitation' "$CAP" | grep -vc ':: >')                            # normal NS
    na=$(grep -c 'neighbor advertisement' "$CAP")
    rs=$(grep -c 'router solicitation' "$CAP")
    ra=$(grep -c 'router advertisement' "$CAP")
    mld=$(grep -Eic 'multicast listener (report|done)' "$CAP")
    echo6=$(grep -Eic 'echo (request|reply)' "$CAP")
    arp_req=$(grep -c 'ARP, Request' "$CAP")
    arp_rep=$(grep -c 'ARP, Reply' "$CAP")

    ok() { [[ "$1" -gt 0 ]] && echo "PASS" || echo "----"; }

    echo "================ RESULTS ================"
    printf "  DAD probe for this device      %3d   %s\n" "$dad_dev" "$(ok "$dad_dev")"
    printf "  DAD probes total (any host)    %3d\n" "$dad"
    printf "  MLD listener reports           %3d   %s\n" "$mld" "$(ok "$mld")"
    printf "  Neighbor Solicitations (other) %3d\n" "$ns"
    printf "  Neighbor Advertisements        %3d\n" "$na"
    printf "  Router Solicitations           %3d\n" "$rs"
    printf "  Router Advertisements          %3d\n" "$ra"
    printf "  ICMPv6 echo req/reply          %3d\n" "$echo6"
    printf "  ARP request / reply            %3d / %d\n" "$arp_req" "$arp_rep"

    echo
    echo "---- DAD probes seen ----"
    grep 'neighbor solicitation' "$CAP" | grep ':: >' | sed 's/^/  /' | head -8
    [[ "$dad" -eq 0 ]] && echo "  (none - did you reset the device during the capture?)"
    echo "---- MLD reports seen ----"
    grep -Ei 'multicast listener (report|done)' "$CAP" | sed 's/^/  /' | head -8
    [[ "$mld" -eq 0 ]] && echo "  (none)"

    # Exit 0 if we saw the device's own DAD probe and at least one MLD report.
    [[ "$dad_dev" -gt 0 && "$mld" -gt 0 ]]
    exit
}
