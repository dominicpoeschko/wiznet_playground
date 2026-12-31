#!/usr/bin/env bash
# Pre-accept SEGGER's daily terms-of-use notice so unattended J-Link runs work.
#
# A J-Link EDU probe shows a licence dialog once per calendar day, drawn by
# JLinkGUIServerExe. `-NoGui 1` on JLinkExe does not suppress it, so on an
# unattended run JLinkExe blocks forever right after
#
#     InitTarget() end - Took 1.9ms
#
# which is indistinguishable from a dead probe.
#
# Acceptance is persisted in SEGGER's registry file under
#   Software/SEGGER/J-Link/DontShowAgain@LicenseEDU_DontShowAgainToday
# as a packed date, (year << 16) | (month << 8) | day — e.g. 2026-08-02 is
# 0x07EA0802. Writing *today* there is exactly what ticking "do not show this
# again today" in the dialog does, so the dialog never opens.
#
# This is the deterministic route: no X server, no clicking, no race. Run it
# before any J-Link invocation (build/devcycle.sh does).

set -euo pipefail

REG="${HOME}/.config/SEGGER/SEGGER_REG_HKEY_CURRENT_USER.xml"
KEY="LicenseEDU_DontShowAgainToday"

[[ -f "$REG" ]] || {
    echo "jlink_accept_terms: no SEGGER registry at $REG (run a J-Link tool once first)" >&2
    exit 0
}

today=$(printf '0x%04X%02X%02X' "$(date +%Y)" "$((10#$(date +%m)))" "$((10#$(date +%d)))")

python3 - "$REG" "$KEY" "$today" <<'PY'
import re, sys

path, key, today = sys.argv[1], sys.argv[2], sys.argv[3]
xml = open(path).read()

# The value lives twice: on the <J-Link> element (last-shown bookkeeping) and
# on its <DontShowAgain> child (the acceptance that actually suppresses it).
# Set both; SEGGER reads the child.
updated, count = re.subn(rf'{key}="0x[0-9A-Fa-f]+"', f'{key}="{today}"', xml)
if count == 0:
    print(f"jlink_accept_terms: key {key} not present; nothing to do", file=sys.stderr)
    sys.exit(0)

if updated != xml:
    open(path, "w").write(updated)
    print(f"jlink_accept_terms: terms accepted for {today}")
PY
