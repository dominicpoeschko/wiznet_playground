#!/usr/bin/env bash
# Dismiss SEGGER's "Terms of use" dialog automatically.
#
# Why this exists: a J-Link EDU probe shows a licence dialog once per calendar
# day. It is drawn by JLinkGUIServerExe, which the J-Link DLL starts on its
# own - `-NoGui 1` on JLinkExe does not suppress it. On a headless or
# unattended run nobody clicks it, so JLinkExe blocks forever right after
#
#     InitTarget() end - Took 1.9ms
#
# which looks exactly like a dead probe. (Symptom seen in practice: flashing
# works all evening, then every connect hangs after local midnight.)
#
# PREFER scripts/jlink_accept_terms.sh: it writes today's date into SEGGER's
# registry so the dialog never opens, needs no X server, and cannot race.
# This watcher is only a fallback for a dialog that appears anyway.
#
# Usage:
#   scripts/jlink_auto_accept.sh &            # watch until killed
#   scripts/jlink_auto_accept.sh --once 60    # watch for 60 s, then exit
#
# Requires xdotool and an X display; without either it exits quietly so that
# callers can invoke it unconditionally.

# THE BRACES: the body below is one { ... } group ending in an exit, so bash
# parses it whole before it runs and an edit to this file during a run cannot
# reach the running copy (why: "THE BRACES" in scripts/devcheck.sh). Keep new
# code inside the braces.
{

    set -u

    TIMEOUT="${2:-0}" # 0 = run forever
    POLL_SECONDS=1
    TITLE='J-Link .* - Terms of use'

    if ! command -v xdotool >/dev/null 2>&1 || [[ -z "${DISPLAY:-}" ]]; then
        exit 0 # nothing to watch with; a real GUI session will handle it
    fi

    started=$SECONDS
    while :; do
        for win in $(xdotool search --name "$TITLE" 2>/dev/null); do
            xdotool windowactivate --sync "$win" 2>/dev/null
            sleep 0.3

            # IMPORTANT: do not press Return. The dialog's default button is the
            # dismissive one, so Return DECLINES the terms and the J-Link session
            # is refused. The accepting control is reached by keyboard traversal:
            # walk the focus chain and activate with space, which lands on
            # "Accept"/"I agree" rather than the default.
            eval "$(xdotool getwindowgeometry --shell "$win")"
            # The accept button sits in the bottom-left of the button row.
            xdotool mousemove --sync $((X + WIDTH / 4)) $((Y + HEIGHT - 28)) click 1 2>/dev/null
            sleep 0.5

            if xdotool search --name "$TITLE" >/dev/null 2>&1; then
                # Still open: fall back to keyboard traversal (Tab to the accept
                # control, then space).
                xdotool key --window "$win" Tab 2>/dev/null
                sleep 0.2
                xdotool key --window "$win" space 2>/dev/null
            fi
            echo "jlink_auto_accept: accepted terms-of-use dialog ($win)" >&2
        done

        if [[ "$TIMEOUT" != 0 && $((SECONDS - started)) -ge "$TIMEOUT" ]]; then
            exit 0
        fi
        sleep "$POLL_SECONDS"
    done
    exit
}
