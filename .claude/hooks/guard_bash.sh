#!/usr/bin/env bash
# PreToolUse guard for Bash commands. Reads the hook payload on stdin.
#
# Two rules, both of them things this project has decided rather than things
# Claude should infer:
#
#   1. git commit / git push are DENIED. Dominic writes this repo's history
#      himself; an agent stages and stops. A rule that lives only in a prompt
#      gets forgotten, so it lives here instead, where it is deterministic.
#   2. A bare JLinkExe / JLinkGDBServer gets a WARNING, not a block. The probe
#      takes exactly one connection and uc_log_printer usually holds it, so
#      calling it directly is how a flash fails in a way that looks like broken
#      hardware (docs/WORKFLOW.md section 7). devcycle.sh handles the handover.
set -uo pipefail

payload="$(cat)"
command="$(printf '%s' "$payload" | jq -r '.tool_input.command // empty' 2>/dev/null)"
[[ -z "$command" ]] && exit 0

# `git`, optionally with its own flags, then the subcommand. Written this way so
# `git stash push` and `git log --format=%h` do not match, and so a git call
# hidden after a `;` or `&&` still does.
if printf '%s' "$command" | grep -qE '(^|[;&|]|\$\()[[:space:]]*git([[:space:]]+-[^[:space:]]+([[:space:]]+[^-][^[:space:]]*)?)*[[:space:]]+(commit|push)([[:space:]]|$)'; then
    jq -nc '{
        hookSpecificOutput: {
            hookEventName: "PreToolUse",
            permissionDecision: "deny",
            permissionDecisionReason:
                "Blocked by .claude/hooks/guard_bash.sh: this repo'"'"'s history is written by hand. Stage with `git add` and stop there - do not commit or push."
        }
    }'
    exit 0
fi

# Bare probe access. `devcycle.sh` and `devcheck.sh` call JLinkExe themselves and
# stop the log printer first, so only a direct invocation is worth flagging.
if printf '%s' "$command" | grep -qE '(^|[;&|/]|\$\()[[:space:]]*(JLinkExe|JLinkGDBServer)([[:space:]]|$)'; then
    jq -nc '{
        systemMessage:
            "Heads up: JLinkExe/JLinkGDBServer takes the probe exclusively, and uc_log_printer usually holds it. If this is a flash, go through ./devcycle.sh (or ./scripts/devcheck.sh) - see docs/WORKFLOW.md section 7."
    }'
    exit 0
fi

exit 0
