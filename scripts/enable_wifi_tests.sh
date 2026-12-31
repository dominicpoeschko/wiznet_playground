#!/usr/bin/env bash
# Run ONCE with sudo. Durably allows the test user to drive NetworkManager
# without an interactive polkit prompt, so the AP-mode suite
# (scripts/net_mode_cycle.py) can create, activate and delete the profile that
# joins the device's access point.
#
# WHY THIS IS NEEDED. Associating to the device AP needs CAP_NET_ADMIN on the
# wifi interface. `nmcli con add` needs polkit settings.modify.own and
# `nmcli con up` needs network-control; both default to "auth" on this host,
# which cannot be satisfied from a non-interactive shell - the failure is an
# unhelpful "Insufficient privileges". Without this, AP mode can only be
# verified as far as "the beacon exists", which misses precisely the bugs the
# role switch has actually produced (UDP services silently dead while the
# device still pings and TCP still works).
#
# SCOPE. Only org.freedesktop.NetworkManager.* actions, only for the named
# user. This is deliberately narrower than the `empower` group, which grants
# every polkit action on the system.
#
# To undo:  sudo rm /etc/polkit-1/rules.d/49-kvasir-networkmanager.rules
set -eu

USER_NAME="${1:-${SUDO_USER:-dominic}}"
RULE=/etc/polkit-1/rules.d/49-kvasir-networkmanager.rules

if [[ $EUID -ne 0 ]]; then
    echo "run with sudo: sudo $0 [user]" >&2
    exit 1
fi

if ! id -u "$USER_NAME" >/dev/null 2>&1; then
    echo "no such user: $USER_NAME" >&2
    exit 1
fi

install -d -m 755 /etc/polkit-1/rules.d
cat >"$RULE" <<EOF
// Installed by wiznet_playground/scripts/enable_wifi_tests.sh
// Lets the test user drive NetworkManager unattended, so the device's AP mode
// can be tested by actually joining it. Scoped to NetworkManager only.
polkit.addRule(function(action, subject) {
    if (action.id.indexOf("org.freedesktop.NetworkManager.") === 0 &&
        subject.user === "$USER_NAME") {
        return polkit.Result.YES;
    }
});
EOF
chmod 644 "$RULE"

# polkitd watches rules.d, but nudge it so the check below is not a race.
systemctl reload polkit 2>/dev/null || systemctl restart polkit 2>/dev/null || true
sleep 1

echo "installed $RULE for user $USER_NAME"
echo
echo "verifying (want 'yes', not 'auth'):"
sudo -u "$USER_NAME" nmcli general permissions 2>/dev/null |
    grep -E "settings\.modify\.own|network-control|wifi\.scan" ||
    echo "  could not read permissions - check 'nmcli general permissions' as $USER_NAME"
