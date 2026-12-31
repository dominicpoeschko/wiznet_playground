#!/usr/bin/env bash
# One-time setup so the lossy-link scenario can run WITHOUT sudo afterwards.
#
#     sudo ./scripts/enable_netem_tests.sh
#
# What it does, and why this shape:
#
# `tc qdisc add ... netem` needs CAP_NET_ADMIN. Rather than a sudoers rule on
# `tc` (root-equivalent - tc can reconfigure every interface on the machine) or
# running the whole suite under sudo (which makes a user-writable Python script
# root-equivalent), this installs a tiny root-owned helper that holds the
# capability, accepts an interface, a loss percentage up to 20 and the board's
# IPv4 address and nothing else, and builds the tc command lines itself.
#
# The helper HOLDS the qdisc rather than adding it: it installs the impairment,
# prints "ready", and removes it again when its stdin closes. So the lossy link
# lasts exactly as long as the test, and a suite that crashes - or is killed -
# does not leave 20 ms and 5 % loss on the interface for the next person to
# discover the hard way.
#
# Only what this machine sends to that address is impaired. A helper installed
# before 2026-12-23 took no address and impaired the whole interface, the home
# network's other traffic with it: lossy-link skips with such a one and says so.
# Run this again to replace it.
#
# After this runs once, `./scripts/net_scenarios.py <host> --iface <iface>`
# runs all 13 tests as your normal user, with no password prompt.
#
# To undo:  sudo rm -f /usr/local/libexec/kvasir-netem

set -euo pipefail

HELPER_SRC="$(cd "$(dirname "$0")/.." && pwd)/tools/netem_helper.c"
HELPER_BIN=/usr/local/libexec/kvasir-netem

if [[ $EUID -ne 0 ]]; then
    echo "This needs root once, to install a capability-bearing helper:" >&2
    echo "    sudo $0" >&2
    exit 1
fi

[[ -f "$HELPER_SRC" ]] || {
    echo "missing $HELPER_SRC" >&2
    exit 1
}

for tool in cc setcap; do
    command -v "$tool" >/dev/null || {
        echo "missing required tool: $tool" >&2
        exit 1
    }
done

# The helper execs this; if it is not here, the failure should happen now and
# not in the middle of a test run.
tc_found=""
for candidate in /usr/sbin/tc /sbin/tc /usr/bin/tc; do
    [[ -x "$candidate" ]] && {
        tc_found="$candidate"
        break
    }
done
[[ -n "$tc_found" ]] || {
    echo "no tc binary found (install iproute2)" >&2
    exit 1
}

# These are modules on most distributions and are loaded on first use, which
# would otherwise happen inside the helper - as a capability-holding process,
# at the least convenient moment.
modprobe -a sch_prio sch_fq sch_netem cls_u32 2>/dev/null || true

echo "compiling $HELPER_SRC"
install -d -m 0755 "$(dirname "$HELPER_BIN")"
cc -O2 -Wall -Wextra -o "$HELPER_BIN" "$HELPER_SRC" -lcap

chown root:root "$HELPER_BIN"
chmod 0755 "$HELPER_BIN"

# +ep: effective and permitted. NOT inheritable - the helper raises CAP_NET_ADMIN
# into the inheritable and ambient sets only in the forked child that becomes
# `tc`, and only for that exec. Nothing else the helper starts, and nothing the
# caller runs, inherits it.
setcap cap_net_admin+ep "$HELPER_BIN"

echo
echo "installed: $HELPER_BIN"
echo "capability: $(getcap "$HELPER_BIN")"
echo "tc:         $tc_found"
echo
echo "The lossy-link scenario is now enabled. Run it as your normal user, no sudo:"
echo "    ./scripts/net_scenarios.py 10.42.0.65 --iface enp6s0f0 -t lossy-link"
