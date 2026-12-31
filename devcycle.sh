#!/usr/bin/env bash
# The inner loop: build, flash (verified), and a headless log printer that stays on it.
#
#   ./devcycle.sh                 # wifi_release_log of build/
#   ./devcycle.sh release_log     # any target of the tree
#
# From the first option on, the words are those of kvasir_bench.py cycle: --jlink WHERE or --debug-probe WHERE for a
# probe other than the tree's, --no-build, --take-over; --dry-run says what it would do.
set -u
REPO=$(cd "$(dirname "$0")" && pwd)
BUILD_DIR=$(cd "${BUILD_DIR:-$REPO/build}" && pwd) || exit 1
words=()
while [[ $# -gt 0 && $1 != --* ]]; do
    words+=("$1")
    shift
done
T=${words[0]:-${T:-wifi_release_log}}

# shellcheck source=kvasir-probe.sh
source "$REPO/kvasir-probe.sh"
probe_cycle "$T" "$@"
