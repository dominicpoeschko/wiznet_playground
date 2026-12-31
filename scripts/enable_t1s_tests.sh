#!/usr/bin/env bash
# One-time setup so PLCA tests can run WITHOUT sudo afterwards.
#
#     sudo ./scripts/enable_t1s_tests.sh
#
# What it does, and why this shape:
#
# `ethtool --set-plca-cfg` needs CAP_NET_ADMIN. Rather than a sudoers rule on
# `ethtool` (root-equivalent outright - ethtool can reconfigure every interface
# on the machine, and with `-f` reflash them) or running the suite under sudo
# (which makes user-writable scripts root-equivalent), this installs a tiny
# root-owned helper that holds the capability and accepts nothing but an
# interface, a node identifier and a node count.
#
# Two things make the helper narrow enough to be worth trusting:
#
#   * It refuses any interface that is not an EVB-LAN8670-USB (USB 184f:0051).
#     The capability could otherwise reach the wired test network, the radio, or
#     this machine's own NIC. It cannot.
#   * It HOLDS the configuration rather than setting it: it applies, prints
#     "ready", and puts the previous configuration back when its stdin closes.
#     A PLCA setting left behind is silent and fails in the direction that looks
#     like dead hardware - a node whose identifier is not below the node count
#     is never granted a transmit opportunity, so it comes up, reports PLCA
#     fine, and never speaks.
#
# After this runs once:
#     ./scripts/t1s_lab.sh with-plca ./scripts/t1s_two_node.sh
#     ./scripts/t1s_lab.sh plca-hold        # ... and plca-release
# run as your normal user, with no password prompt.
#
# To undo:  sudo rm -f /usr/local/libexec/kvasir-t1s-plca

set -euo pipefail

HELPER_SRC="$(cd "$(dirname "$0")/.." && pwd)/tools/t1s_plca_helper.c"
HELPER_BIN=/usr/local/libexec/kvasir-t1s-plca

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

# The helper execs this; if it is absent the failure should happen now and not
# in the middle of a test run.
ethtool_found=""
for candidate in /usr/sbin/ethtool /sbin/ethtool /usr/bin/ethtool; do
    [[ -x "$candidate" ]] && {
        ethtool_found="$candidate"
        break
    }
done
[[ -n "$ethtool_found" ]] || {
    echo "no ethtool binary found (install ethtool)" >&2
    exit 1
}

# PLCA over netlink landed in ethtool 6.7. Older builds parse --set-plca-cfg and
# then fail against the kernel, which reads as a driver problem rather than as a
# too-old userspace.
if ! "$ethtool_found" -h 2>&1 | grep -q -- '--set-plca-cfg'; then
    echo "$ethtool_found does not support --set-plca-cfg (needs ethtool >= 6.7)" >&2
    exit 1
fi

echo "compiling $HELPER_SRC"
install -d -m 0755 "$(dirname "$HELPER_BIN")"
cc -O2 -Wall -Wextra -o "$HELPER_BIN" "$HELPER_SRC" -lcap

chown root:root "$HELPER_BIN"
chmod 0755 "$HELPER_BIN"

# +ep: effective and permitted. NOT inheritable - the helper raises
# CAP_NET_ADMIN into the inheritable and ambient sets only in the forked child
# that becomes `ethtool`, and only for that exec. Nothing else the helper
# starts, and nothing the caller runs, inherits it. Reading the configuration
# back needs no privilege and is done with the capability still unraised.
setcap cap_net_admin+ep "$HELPER_BIN"

echo
echo "installed: $HELPER_BIN"
echo "capability: $(getcap "$HELPER_BIN")"
echo "ethtool:    $ethtool_found"
echo
echo "PLCA tests are now enabled. Run them as your normal user, no sudo:"
echo "    ./scripts/t1s_lab.sh with-plca ./scripts/t1s_two_node.sh"
