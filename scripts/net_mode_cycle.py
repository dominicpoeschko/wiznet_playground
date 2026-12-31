#!/usr/bin/env python3
"""Cycle the device between station and access-point mode and check that every
service comes back each time.

This exists because switching roles at runtime turned out to break things no
other suite caught. The radio goes down and up, and on the way back the
application has to rebuild every socket it had bound. Each bug that produced
was SILENT: the device stayed pingable, TCP kept working, and only the UDP
services quietly stopped answering - which from the outside is indistinguishable
from a firewall.

So this does not test the switch. It tests what is running *after* the switch,
every time, in both directions.

Usage:
    ./scripts/net_mode_cycle.py --sta-ip 192.168.1.186 --cycles 3 \
        --wifi-con pico-ap --iface wlan0

Requires NetworkManager for the join step (no root: `nmcli con up <profile>`),
and a saved profile for the device's AP.
"""

from devlib import ADMIN_PORT, admin
import argparse
import socket
import subprocess
import sys
import time

AP_IP = "192.168.42.1"
# The admin port lives in devlib: this file used to carry its own copy of
# `admin()`, and the eight copies had drifted apart in ways that mattered.
# See devlib.py.
TCP_ECHO, TCP_SINK, TCP_SOURCE = 8080, 8081, 8082
UDP_ECHO, UDP_SINK, UDP_SOURCE = 9000, 9001, 9002

GREEN, RED, YELLOW, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[0m"


def wait_ping(host, seconds):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if subprocess.run(["ping", "-c1", "-W1", host],
                          capture_output=True).returncode == 0:
            return True
        time.sleep(1)
    return False


def check_tcp_echo(host):
    payload = bytes(range(256)) * 8
    with socket.create_connection((host, TCP_ECHO), 8) as s:
        s.sendall(payload)
        got = b""
        s.settimeout(8)
        while len(got) < len(payload):
            chunk = s.recv(len(payload) - len(got))
            if not chunk:
                break
            got += chunk
        return got == payload


def check_udp_echo(host):
    """The one that kept silently dying after a switch."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(3)
        probe = b"cycle-probe"
        for _ in range(4):                       # multicast/first-packet losses
            try:
                s.sendto(probe, (host, UDP_ECHO))
                data, _ = s.recvfrom(64)
                if data == probe:
                    return True
            except OSError:
                pass
        return False


def check_udp_sink(host):
    """The sink answers a literal "STAT" with 8 bytes [bytes_be32, pkts_be32].
    The query is case sensitive - anything else is counted as payload and
    discarded, which looks exactly like a dead port."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(3)
        for _ in range(3):
            try:
                s.sendto(b"STAT", (host, UDP_SINK))
                data, _ = s.recvfrom(64)
                if len(data) == 8:
                    return True
            except OSError:
                pass
        return False


def check_tcp_listeners(host):
    ok = True
    for port in (TCP_SINK, TCP_SOURCE):
        try:
            with socket.create_connection((host, port), 5):
                pass
        except OSError:
            ok = False
    return ok


def run_service_checks(host, label, results):
    """Everything a client can observe. All of it must work in BOTH roles."""
    checks = [
        ("ping", lambda: wait_ping(host, 10)),
        ("tcp echo", lambda: check_tcp_echo(host)),
        ("tcp sink+source listening", lambda: check_tcp_listeners(host)),
        ("udp echo", lambda: check_udp_echo(host)),
        ("udp sink", lambda: check_udp_sink(host)),
        ("admin port", lambda: admin(host, "status") is not None),
    ]
    all_ok = True
    for name, fn in checks:
        try:
            ok = fn()
        except Exception as exc:                 # noqa: BLE001 - report, don't raise
            ok = False
            name = f"{name} ({exc})"
        mark = f"{GREEN}ok{RESET}" if ok else f"{RED}FAILED{RESET}"
        print(f"    {label:<10} {name:<32} {mark}")
        results.append((f"{label}: {name}", ok))
        all_ok = all_ok and ok
    return all_ok


def nm_up(profile, timeout=70):
    """Join the device AP.

    `nmcli con up` needs the polkit `network-control` action, which on this
    host is `auth` - it cannot be granted from a non-interactive shell, and
    the failure is the unhelpful "Insufficient privileges". So: report what
    actually went wrong, then fall back to WAITING for the association, which
    is all that is needed when the profile carries `autoconnect=true`
    (NetworkManager joining on its own is NM's decision, not a user request,
    so it needs no authorisation at all).
    """
    try:
        r = subprocess.run(["nmcli", "con", "up", profile],
                           capture_output=True, text=True, timeout=timeout)
        if r.returncode == 0:
            return True
        why = (r.stderr or r.stdout).strip().splitlines()
        print(
            f"    {YELLOW}nmcli con up failed: {why[-1] if why else '?'}{RESET}")
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"    {YELLOW}nmcli con up unavailable: {exc}{RESET}")

    print(f"    waiting for '{profile}' to associate on its own "
          f"(needs autoconnect=true)...")
    return wait_ping(AP_IP, 45)


def nm_down(profile):
    """Leave the device AP. Best effort: if nmcli is not permitted, the AP is
    about to vanish anyway - the device is switching back to station - and NM
    drops the association by itself."""
    subprocess.run(["nmcli", "con", "down", profile], capture_output=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--sta-ip", required=True,
                   help="device address while in station mode")
    p.add_argument("--wifi-con", default="pico-ap",
                   help="NM profile that joins the device AP")
    p.add_argument("--lan-check", default=None,
                   help="optional: an address on the wired LAN to confirm we are back")
    p.add_argument("--cycles", type=int, default=2)
    p.add_argument("--settle", type=int, default=16,
                   help="seconds to allow for the radio to restart into the new role")
    args = p.parse_args()

    results = []
    print(f"mode-cycle test: {args.cycles} cycle(s)\n")

    for cycle in range(1, args.cycles + 1):
        print(f"--- cycle {cycle}: station ---")
        if not wait_ping(args.sta_ip, 30):
            print(f"{RED}device not reachable in station mode - aborting{RESET}")
            results.append((f"cycle {cycle}: station reachable", False))
            break
        run_service_checks(args.sta_ip, "sta", results)

        # ---- station -> access point
        print(f"--- cycle {cycle}: switching to AP ---")
        reply = admin(args.sta_ip, "mode ap")
        ok = reply is not None and "switching" in reply
        print(f"    admin reply: {reply!r}")
        results.append((f"cycle {cycle}: switch to ap acknowledged", ok))
        if not ok:
            break

        time.sleep(args.settle)
        if not nm_up(args.wifi_con):
            print(f"{RED}could not join the device AP{RESET}")
            results.append((f"cycle {cycle}: joined device AP", False))
            break
        results.append((f"cycle {cycle}: joined device AP", True))
        time.sleep(3)

        print(f"--- cycle {cycle}: access point ---")
        run_service_checks(AP_IP, "ap", results)

        # ---- access point -> station
        print(f"--- cycle {cycle}: switching back to station ---")
        reply = admin(AP_IP, "mode sta")
        ok = reply is not None and "switching" in reply
        print(f"    admin reply: {reply!r}")
        results.append((f"cycle {cycle}: switch to sta acknowledged", ok))
        nm_down(args.wifi_con)
        if not ok:
            break
        time.sleep(args.settle)

    print("\n===================== SUMMARY =====================")
    passed = sum(1 for _, ok in results if ok)
    for name, ok in results:
        mark = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
        print(f"  [{mark}] {name}")
    print(f"  --> {passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
