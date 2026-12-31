#!/usr/bin/env bash
# SessionStart: report the two pieces of state that silently invalidate a
# session's conclusions if they are wrong.
#
#   - compile_commands.json age. clangd, the LSP tool and every Explore agent
#     read it; a stale one makes navigation and diagnostics quietly wrong.
#     scripts/clangd_check.py is the measurement if it looks suspect.
#   - whether something already holds the J-Link. One connection only, so a
#     stale holder turns the next flash into a hardware-looking failure.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
lines=()

fw_db="${HERE}/build/compile_commands.json"
if [[ -f "$fw_db" ]]; then
    newest="$(find "${HERE}/src" -name '*.hpp' -o -name '*.cpp' -newer "$fw_db" -print -quit 2>/dev/null)"
    if [[ -n "$newest" ]]; then
        age_days=$((($(date +%s) - $(stat -c %Y "$fw_db")) / 86400))
        lines+=("build/compile_commands.json is older than the newest source under src/ (${age_days}d). Re-run cmake before trusting clangd, go-to-definition or a diagnostic.")
    fi
else
    lines+=("build/compile_commands.json is missing - clangd has nothing to work with. Configure the build first.")
fi

host_db="${HERE}/../kvasir_devices/build/clang/compile_commands.json"
if [[ ! -f "$host_db" ]]; then
    lines+=("kvasir_devices/build/clang/compile_commands.json is missing, so clangd cannot resolve the Net stack headers (kvasir_devices src/kvasir/Net). ./scripts/run_host_checks.sh produces it.")
fi

if pgrep -x JLinkExe >/dev/null 2>&1 || pgrep -x JLinkGDBServer >/dev/null 2>&1; then
    lines+=("A JLinkExe/JLinkGDBServer process already holds the debug probe. The probe takes one connection; the next flash will fail until it is gone.")
fi

[[ ${#lines[@]} -eq 0 ]] && exit 0

printf '%s\n' "${lines[@]}" |
    jq -Rsc '{hookSpecificOutput: {hookEventName: "SessionStart", additionalContext: ("Workspace state:\n" + .)}}'
