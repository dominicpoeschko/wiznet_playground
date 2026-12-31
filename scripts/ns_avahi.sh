#!/usr/bin/env bash
# An avahi-daemon of its own in the network namespace this runs in, without privilege: a host on the link that holds
# a name, for the suites that ask the device to look one up (net_services.py `mdns-lookup`: `services mdns`).
#
#   ns_avahi.sh up   DIR NAME IFACE     avahi as NAME.local on IFACE, its state and its bus under DIR
#   ns_avahi.sh down DIR                stop the daemons `up` started (by the pids it wrote; `up` also stops
#                                       those an earlier run under DIR left behind)
#   ns_avahi.sh can                     exit 0 if this machine has what `up` needs (avahi-daemon, dbus-daemon and
#                                       avahi-publish on PATH, /run/dbus and /run/avahi-daemon to mount over), else
#                                       say what is missing and exit 1 - outside the namespace too (hostcheck.sh
#                                       asks before it starts one)
#
# Only inside a user and mount namespace of one's own (kvasir_devices' net_ns.py: `unshare -Urnm`), where this shell
# is root of the namespace and the machine's own avahi is not on the link; it refuses to run anywhere else. In there
# the namespace's /run/dbus and /run/avahi-daemon are bind mounts of DIR's, so `avahi-publish` and `dbus-send
# --system` reach this avahi and no other.
#
# avahi-daemon starts only once its runtime directory belongs to the user and group "avahi" (avahi-daemon/main.c,
# make_runtime_dir: chown, then "Failed to create runtime directory" unless the owner matches) - a user the namespace
# does not map, so the chown fails. The namespace's /etc/passwd and /etc/group are bind mounts of copies in which
# "avahi" is the namespace's root: the daemon then chowns to itself, and --no-drop-root keeps it there.
set -euo pipefail

refuse() {
    echo "ns_avahi: $*" >&2
    exit 2
}

# Stop the daemons DIR's pid files name - only if the pid still is one of them (comm), not a process that reused it -
# and drop their runtime files. The daemons fork away from the namespace's shell and outlive it (net_ns.py has no pid
# namespace): a run that never reached `down` (interrupted, timed out) leaves them, and its avahi's pid file then
# stops the next run's ("Daemon already running"). `up` calls this first, and again when it fails.
stop_daemons() {
    local dir=$1 pidfile pid comm
    for pidfile in "$dir/avahi.pid" "$dir/dbus.pid"; do
        [[ -f $pidfile ]] || continue
        pid=$(<"$pidfile")
        comm=$(cat "/proc/$pid/comm" 2>/dev/null || true)
        if [[ $comm == avahi-daemon || $comm == dbus-daemon ]]; then
            kill "$pid" 2>/dev/null || true
        fi
        rm -f "$pidfile"
    done
    rm -rf "$dir/avahi-daemon" "$dir/dbus"
}

# What `up` needs of this machine, the first thing missing on stdout; nothing if all is there.
missing() {
    local tool
    # avahi-publish is not this script's: the suite publishes its names through the daemon with it.
    for tool in avahi-daemon dbus-daemon avahi-publish; do
        command -v "$tool" >/dev/null || {
            echo "no $tool on PATH"
            return
        }
    done
    [[ -d /run/dbus && -d /run/avahi-daemon ]] || echo "no /run/dbus or /run/avahi-daemon to mount over"
}

# The initial user namespace maps every id onto itself: "0 0 4294967295".
in_own_namespace() {
    local inside outside count
    read -r inside outside count </proc/self/uid_map
    [[ $(id -u) == 0 && ! ($inside == 0 && $outside == 0 && $count == 4294967295) ]]
}

case "${1:-}" in
up)
    [[ $# == 4 ]] || refuse "usage: ns_avahi.sh up DIR NAME IFACE"
    dir=$2 name=$3 iface=$4
    in_own_namespace || refuse "not inside a user namespace of one's own (run it under net_ns.py)"
    lack=$(missing)
    [[ -z $lack ]] || refuse "$lack"
    stop_daemons "$dir"
    mkdir -p "$dir/dbus" "$dir/avahi-daemon" "$dir/etc"
    sed 's/^avahi:x:[0-9]*:[0-9]*:/avahi:x:0:0:/' /etc/passwd >"$dir/etc/passwd"
    sed 's/^avahi:x:[0-9]*:/avahi:x:0:/' /etc/group >"$dir/etc/group"
    mount --bind "$dir/etc/passwd" /etc/passwd
    mount --bind "$dir/etc/group" /etc/group
    mount --bind "$dir/dbus" /run/dbus
    mount --bind "$dir/avahi-daemon" /run/avahi-daemon
    cat >"$dir/bus.conf" <<'EOF'
<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>system</type>
  <listen>unix:path=/run/dbus/system_bus_socket</listen>
  <auth>EXTERNAL</auth>
  <policy context="default">
    <allow user="*"/>
    <allow own="*"/>
    <allow send_destination="*"/>
    <allow receive_sender="*"/>
  </policy>
</busconfig>
EOF
    printf '%s\n' '[server]' "host-name=$name" 'use-ipv4=yes' 'use-ipv6=yes' "allow-interfaces=$iface" \
        '[wide-area]' 'enable-wide-area=no' '[publish]' 'publish-workstation=no' 'publish-hinfo=no' \
        >"$dir/avahi-daemon.conf"
    dbus-daemon --config-file="$dir/bus.conf" --fork --print-pid >"$dir/dbus.pid"
    avahi-daemon --no-drop-root --no-chroot --no-rlimits --file="$dir/avahi-daemon.conf" >"$dir/avahi.log" 2>&1 &
    echo $! >"$dir/avahi.pid"
    # Up once its host name is probed and announced (RFC 6762 sections 8.1, 8.3: a few seconds).
    for _ in $(seq 1 40); do
        if grep -q 'Server startup complete' "$dir/avahi.log"; then
            echo "ns_avahi: avahi up as $name.local on $iface"
            exit 0
        fi
        sleep 0.25
    done
    tail -n 5 "$dir/avahi.log" >&2
    stop_daemons "$dir"
    refuse "avahi did not come up"
    ;;
down)
    [[ $# == 2 ]] || refuse "usage: ns_avahi.sh down DIR"
    stop_daemons "$2"
    ;;
can)
    [[ $# == 1 ]] || refuse "usage: ns_avahi.sh can"
    lack=$(missing)
    if [[ -n $lack ]]; then
        echo "$lack"
        exit 1
    fi
    ;;
*) refuse "usage: ns_avahi.sh up DIR NAME IFACE | down DIR | can" ;;
esac
