#!/usr/bin/env bash
# One-time setup so the raw-packet suite can run WITHOUT sudo afterwards.
#
#     sudo ./scripts/enable_raw_tests.sh
#
# What it does, and why this shape:
#
# Raw sockets need CAP_NET_RAW. Rather than granting that to a Python script
# (a sudoers rule on a file you can edit is root-equivalent) or to the
# interpreter (every script it runs gains raw sockets), this installs a tiny
# root-owned helper that holds the capability, opens exactly one raw socket,
# drops all capabilities, and execs the test with the socket on fd 3.
#
# After this runs once, `./scripts/net_rawtest.py <host>` works as your normal
# user, with no password prompt and no privileged Python.
#
# To undo:  sudo rm -f /usr/local/libexec/kvasir-rawsock

set -euo pipefail

HELPER_SRC="$(cd "$(dirname "$0")/.." && pwd)/tools/raw_socket_helper.c"
HELPER_BIN=/usr/local/libexec/kvasir-rawsock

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

echo "compiling $HELPER_SRC"
install -d -m 0755 "$(dirname "$HELPER_BIN")"
cc -O2 -Wall -Wextra -o "$HELPER_BIN" "$HELPER_SRC" -lcap

chown root:root "$HELPER_BIN"
chmod 0755 "$HELPER_BIN"

# +ep: effective and permitted. NOT inheritable, so the capability stops at
# this binary and is not passed on to the test it launches.
setcap cap_net_raw+ep "$HELPER_BIN"

echo
echo "installed: $HELPER_BIN"
echo "capability: $(getcap "$HELPER_BIN")"
echo
echo "Raw tests are now enabled. Run them as your normal user, no sudo:"
echo "    ./scripts/net_rawtest.py 192.168.1.186"
