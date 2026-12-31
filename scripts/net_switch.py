#!/usr/bin/env python3
"""Move the radio onto a different network through the portal, and prove it really moved.

    ./scripts/net_switch.py 192.168.1.186
    ./scripts/net_switch.py 192.168.1.186 --wifi-dev wlan0
    ./scripts/net_switch.py 192.168.1.186 --keep-ap        # leave the test AP up afterwards

This is the regression test for a bug that was invisible from every other suite.
Told to join a different access point, the board associated with it perfectly,
kept the PREVIOUS network's IPv4 lease and SLAAC prefix, reported
`net status: IPV4 + IPV6` as though all was well, and was reachable from
nowhere at all. Nothing short of actually changing networks and then looking at
the address can catch that, so this suite:

  1. stands up a real 2.4 GHz access point on this host,
  2. drives the device's own web page to join it,
  3. requires the new address to be in the NEW subnet and different from the old,
  4. requires the stale IPv6 global from the old network to be gone,
  5. actually talks to the device there, and
  6. puts it back.

Step 6 needs no credentials, and that is deliberate: the device is rebooted over
the admin port, and because credentials given at run time are not stored it comes
back on its stored network (`wifi`, src/services/WifiSettings.hpp). A test that had
to be told your WiFi passphrase could not live in a repository.

Prerequisites: NetworkManager, and a WiFi interface that is free and can run as
an access point. Without those the suite SKIPs and says why. On a wired build it
SKIPs too - there is no radio to move.
"""

import argparse
import ipaddress
import os
import re
import secrets
import socket
import subprocess
import sys
import time

# The admin port lives in devlib: this file used to carry its own copy of
# `admin()`, and the eight copies had drifted apart in ways that mattered.
# See devlib.py.
from devlib import ADMIN_PORT, admin, http_request
HTTP_PORT = 80
GREEN, RED, YELLOW, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[0m"

AP_SSID = "pico-switch-test"
AP_CHANNEL = 6            # 2.4 GHz: the CYW43439 has no 5 GHz radio at all
AP_CON = "pico-switch-test"
# no other network of the bench (docs/TESTING.md lists them)
AP_ADDRESS = "10.42.6.1/24"

# Exit status for "could not run here, tested nothing" on an image that has networks to switch: run_all.sh lists
# it as a skip. It was 0 - and a device check in which the host could not raise its access point showed this
# suite as passed, one check long (2026-11-28).
SKIPPED = 3

results = []


def record(name, ok, detail=""):
    results.append((name, ok, detail))
    tag = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
    print(f"    [{tag}] {name:<26} {detail}")
    return ok


def note(text):
    print(f"    [{YELLOW}NOTE{RESET}] {text}")


def run(cmd, timeout=30):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def parse_kv(text):
    out = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line == "end":
            continue
        parts = line.split(None, 1)
        out[parts[0]] = parts[1] if len(parts) > 1 else ""
    return out


def portal_status(host, timeout=6):
    try:
        with socket.create_connection((host, HTTP_PORT), timeout) as s:
            s.sendall(f"GET /status HTTP/1.1\r\nHost: {host}\r\n"
                      f"Connection: close\r\n\r\n".encode())
            s.settimeout(timeout)
            raw = b""
            while True:
                data = s.recv(4096)
                if not data:
                    break
                raw += data
    except OSError:
        return {}
    _, _, body = raw.partition(b"\r\n\r\n")
    return parse_kv(body.decode(errors="replace"))


def portal_connect(host, ssid, passphrase, timeout=10):
    """POST the connect form exactly as the page does.

    Via devlib's retrying http_request: this POST tears down the network it
    travels over, so an unretried pool-busy refusal does not just fail one
    check - it leaves the device where it is and fails everything after."""
    got = http_request(host, "POST", "/connect",
                       f"ssid={ssid}&other=&pass={passphrase}", timeout)
    return got[0] if got else "(no response)"


# --------------------------------------------------------------------------
# The host-side access point
# --------------------------------------------------------------------------

def wifi_device(preferred=None):
    """A WiFi interface that is free and can be an access point."""
    got = run(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "dev", "status"])
    if got is None or got.returncode != 0:
        return None, "nmcli is not available"
    candidates = []
    for line in got.stdout.splitlines():
        parts = line.split(":")
        if len(parts) >= 3 and parts[1] == "wifi":
            candidates.append((parts[0], parts[2]))
    if not candidates:
        return None, "no WiFi interface on this host"
    if preferred:
        for dev, _ in candidates:
            if dev == preferred:
                return dev, None
        return None, f"{preferred} is not a WiFi interface here"
    # An interface that is already connected is somebody's uplink; taking it
    # over to serve a test AP would cut whatever is using it.
    free = [dev for dev, state in candidates if state != "connected"]
    if not free:
        return None, (f"the only WiFi interface ({candidates[0][0]}) is in use; "
                      f"pass --wifi-dev to override")
    dev = free[0]
    caps = run(["iw", "list"])
    if caps and caps.returncode == 0 and " * AP" not in caps.stdout:
        return None, f"{dev} does not support AP mode"
    return dev, None


def ap_up(dev, passphrase):
    # Not `nmcli device wifi hotspot`: that takes 10.42.0.1 always, and a wired connection of this host that is
    # shared on the same address keeps its DNS server from starting ("IP configuration could not be reserved").
    run(["nmcli", "con", "delete", AP_CON], timeout=30)
    made = run(["nmcli", "con", "add", "type", "wifi", "ifname", dev,
                "con-name", AP_CON, "autoconnect", "no", "ssid", AP_SSID,
                "802-11-wireless.mode", "ap",
                "802-11-wireless.band", "bg",
                "802-11-wireless.channel", str(AP_CHANNEL),
                "wifi-sec.key-mgmt", "wpa-psk",
                "wifi-sec.psk", passphrase,
                "ipv4.method", "shared",
                "ipv4.addresses", AP_ADDRESS,
                "ipv6.method", "ignore"], timeout=60)
    if made is None or made.returncode != 0:
        return None, (made.stderr.strip() if made else "nmcli con add timed out")
    got = run(["nmcli", "con", "up", AP_CON], timeout=90)
    if got is None or got.returncode != 0:
        why = got.stderr.strip() if got else "nmcli con up timed out"
        run(["nmcli", "con", "delete", AP_CON], timeout=30)
        return None, why
    # The subnet the device must land in.
    addr = run(["ip", "-4", "-o", "addr", "show", "dev", dev])
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/(\d+)",
                  addr.stdout if addr else "")
    if not m:
        return None, "the hotspot came up without an IPv4 address"
    return ipaddress.ip_network(f"{m.group(1)}/{m.group(2)}", strict=False), None


def ap_down(keep=False):
    if keep:
        note(f"leaving the test AP up: nmcli con down {AP_CON} to stop it")
        return
    run(["nmcli", "con", "down", AP_CON], timeout=30)
    run(["nmcli", "con", "delete", AP_CON], timeout=30)


def lease_address(mac):
    """The address the host's own DHCP server handed this MAC, if it says so."""
    for path in ("/var/lib/NetworkManager/dnsmasq-{dev}.leases",
                 "/var/lib/misc/dnsmasq.leases"):
        for candidate in (path.format(dev=d) for d in ("wlan0", "wlan1", "wlp2s0")) \
                if "{dev}" in path else (path,):
            try:
                with open(candidate) as f:
                    for line in f:
                        parts = line.split()
                        if len(parts) >= 3 and parts[1].lower() == mac.lower():
                            return parts[2]
            except OSError:
                continue
    return None


def device_address_on(subnet, mac, dev, seconds=60):
    """Find the device on the AP's subnet, by its MAC.

    The lease file first, because it is the authoritative answer and costs
    nothing. Falling back to a sweep of the whole subnet, because the neighbour
    table only knows about hosts that have spoken to us and a freshly-addressed
    device has not necessarily done so. The sweep covers EVERY host - the
    device landed on .180 of a /24 the first time this was run by hand, so a
    sweep of the first few dozen addresses would have found nothing and blamed
    the firmware.
    """
    hosts = list(subnet.hosts())
    deadline = time.time() + seconds
    while time.time() < deadline:
        leased = lease_address(mac)
        if leased:
            try:
                if ipaddress.ip_address(leased) in subnet:
                    return leased
            except ValueError:
                pass

        got = run(["ip", "-4", "neigh", "show", "dev", dev])
        for line in (got.stdout if got else "").splitlines():
            parts = line.split()
            if len(parts) >= 3 and mac.lower() in line.lower() and "FAILED" not in line:
                try:
                    candidate = ipaddress.ip_address(parts[0])
                except ValueError:
                    continue
                if candidate in subnet:
                    return str(candidate)

        # Bounded, and cheap: a /24 is 254 single-packet probes with a one
        # second timeout, all in flight at once.
        if len(hosts) <= 254:
            probes = [subprocess.Popen(["ping", "-c1", "-W1", str(h)],
                                       stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL) for h in hosts]
            for p in probes:
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    p.kill()
        time.sleep(2)
    return None


def associated_mac(dev):
    got = run(["iw", "dev", dev, "station", "dump"])
    m = re.search(r"Station ([0-9a-f:]{17})", got.stdout if got else "", re.I)
    return m.group(1) if m else None


# --------------------------------------------------------------------------


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", help="the device's CURRENT address")
    ap.add_argument("--wifi-dev", default=None,
                    help="host WiFi interface to run the test AP on")
    ap.add_argument("--keep-ap", action="store_true",
                    help="leave the test AP up afterwards (for debugging)")
    ap.add_argument("--return-timeout", type=int, default=120,
                    help="seconds to wait for the device to come back (default 120)")
    ap.add_argument("--no-bssid-change", dest="bssid_change", action="store_false",
                    help="skip the roaming phase (same SSID, different BSSID)")
    ap.add_argument("--bounce", type=int, default=2,
                    help="how many times to take the test AP down and up while the "
                         "device is on it (default 2; 0 disables)")
    args = ap.parse_args()

    print(f"\n  network switch on {args.host}")

    identity = parse_kv(admin(args.host, "status") or "")
    if not identity:
        print(f"    [{RED}FAIL{RESET}] the admin port did not answer")
        return 1
    if "wifi_" not in identity.get("build", ""):
        note(
            f"not a radio build (build={identity.get('build', '?')}); nothing to switch")
        return 0

    provision = parse_kv(admin(args.host, "provision") or "")
    if provision.get("fallback_available") != "1":
        note("this image cannot switch networks (one radio role compiled out)")
        return 0

    dev, why = wifi_device(args.wifi_dev)
    if dev is None:
        note(f"no usable host access point: {why}")
        note("this suite needs one to switch TO; it is skipped, not failed")
        return SKIPPED

    home_ssid = identity.get("hostname", "?")
    old_ip = identity.get("ipv4", "")
    old_v6 = identity.get("v6_global", "none")
    before = portal_status(args.host)
    print(f"    device is on \"{before.get('ssid', '?')}\" at {old_ip}")

    # Never stored, never committed, different every run.
    passphrase = "t" + secrets.token_hex(8)
    subnet = None
    new_ip = None
    try:
        subnet, why = ap_up(dev, passphrase)
        if subnet is None:
            note(f"could not start the test access point: {why}")
            return SKIPPED
        record("test-ap-up", True,
               f"{AP_SSID} on {dev}, ch{AP_CHANNEL}, {subnet}")

        # The device has to be able to SEE it before it can be told to join it.
        admin(args.host, "portal scan")
        seen = False
        for _ in range(15):
            time.sleep(2)
            table = admin(args.host, "portal") or ""
            if parse_kv(table).get("scanning") == "0" and AP_SSID in table:
                seen = True
                break
        if not record("scan-sees-test-ap", seen, f"{AP_SSID} in the scan table"):
            return 1

        status_line = portal_connect(args.host, AP_SSID, passphrase)
        if not record("portal-accepts-connect", "200" in status_line, status_line):
            return 1

        mac = None
        for _ in range(20):
            time.sleep(2)
            mac = associated_mac(dev)
            if mac:
                break
        if not record("device-associates", mac is not None,
                      f"station {mac} on {dev}" if mac else "nothing associated"):
            return 1

        new_ip = device_address_on(subnet, mac, dev)
        if not record("device-gets-new-address", new_ip is not None,
                      f"{new_ip} in {subnet}" if new_ip else f"nothing in {subnet}"):
            return 1

        # THE REGRESSION. Keeping the old lease looks like success everywhere
        # else: the device associates, reports IPV4 + IPV6, and is unreachable.
        record("address-is-not-the-old-one", new_ip != old_ip,
               f"{old_ip} -> {new_ip}")

        after = portal_status(new_ip)
        record("device-reports-new-network", after.get("ssid") == AP_SSID,
               f"ssid={after.get('ssid')}")
        record("device-reports-new-address", after.get("ip") == new_ip,
               f"ip={after.get('ip')}")
        record("no-join-error", after.get("error") == "none",
               f"error={after.get('error')}")

        moved = parse_kv(admin(new_ip, "status") or "")
        # The old network's SLAAC prefix must not survive either - it is just as
        # stale as the v4 lease and just as invisible.
        record("stale-v6-global-dropped",
               moved.get("v6_global", "none") != old_v6 or old_v6 == "none",
               f"was {old_v6}, now {moved.get('v6_global')}")

        # And it must actually work there, not merely hold an address.
        ping = run(["ping", "-c", "3", "-W", "2", new_ip])
        record("reachable-on-new-network",
               ping is not None and ping.returncode == 0,
               "3 pings" if ping and ping.returncode == 0 else "no reply")
        record("services-up-on-new-network",
               bool(parse_kv(admin(new_ip, "services") or "")),
               "the services command answers")

        # 7. The access point goes away and comes back, repeatedly.
        #
        # This is what scripts/ap_cycle_test.sh was written for, folded in here
        # rather than wired in beside it: that script needs the device already
        # joined to a host access point at a known address, and establishing
        # that IS everything above. Run separately it would have to build and
        # tear down the same link again.
        #
        # A device is counted as recovered only when it ANSWERS again, never on
        # a lease line in its log - a half-joined station can hold an address it
        # cannot use, and that is the failure this is looking for.
        for cycle in range(1, args.bounce + 1):
            run(["nmcli", "con", "down", AP_CON], timeout=30)
            time.sleep(8)   # long enough for the station to notice beacon loss
            run(["nmcli", "con", "up", AP_CON], timeout=90)
            back = False
            deadline = time.time() + 90
            while time.time() < deadline:
                time.sleep(3)
                ping = run(["ping", "-c", "1", "-W", "2", new_ip])
                if ping is not None and ping.returncode == 0:
                    back = True
                    break
            if not record(f"rejoins-after-bounce-{cycle}", back,
                          f"answered {int(time.time()-(deadline-90))}s after the AP returned"
                          if back else "never answered again"):
                break
            # And every service with it, not just ICMP: the link coming back is
            # where sockets get rebuilt, and a service that fails to rebind is
            # silent.
            record(f"services-after-bounce-{cycle}",
                   bool(parse_kv(admin(new_ip, "services") or "")),
                   "services answer again")

        # 8. The SAME network, a DIFFERENT access point.
        #
        # This is the roaming case, and it is not what the bounce above tests:
        # there the BSSID is unchanged, so the device rejoins the radio it
        # already knew. Here the SSID stays and the BSSID changes underneath it,
        # which is what happens when you walk between two access points on one
        # network - the situation `chaos` presents on this very bench, three
        # radios on channels 1, 6 and 11.
        #
        # The driver has no roaming: it joins by SSID and does not track
        # alternatives. What has to hold is therefore weaker but still worth
        # proving - that when the access point it was using becomes a different
        # one, it rejoins rather than sitting on a dead association.
        if args.bssid_change:
            moved_mac = "02:00:5a:be:ef:01"
            run(["nmcli", "con", "down", AP_CON], timeout=30)
            run(["nmcli", "con", "modify", AP_CON,
                 "802-11-wireless.cloned-mac-address", moved_mac], timeout=30)
            run(["nmcli", "con", "up", AP_CON], timeout=90)
            time.sleep(5)
            now_mac = associated_mac(dev)   # the DEVICE, seen by the new radio
            rejoined = False
            deadline = time.time() + 120
            while time.time() < deadline:
                time.sleep(3)
                ping = run(["ping", "-c", "1", "-W", "2", new_ip])
                if ping is not None and ping.returncode == 0:
                    rejoined = True
                    break
                now_mac = associated_mac(dev)
            record("rejoins-a-different-bssid", rejoined,
                   f"same SSID on a new radio ({moved_mac}); device "
                   + ("re-associated and answers" if rejoined else "never came back"))
            # Put the AP's own identity back, or the next run starts from a
            # different BSSID than it thinks.
            run(["nmcli", "con", "modify", AP_CON,
                 "802-11-wireless.cloned-mac-address", ""], timeout=30)

    finally:
        # ALWAYS put the device back, whatever happened above. A suite that can
        # leave the board on a test access point that is about to be torn down
        # is a suite that strands it.
        target = new_ip or args.host
        print(
            f"    restoring: rebooting {target} back onto its stored network")
        reply = admin(target, "reboot")
        if reply is None or "rebooting" not in reply:
            note(f"the reboot command did not answer ({reply!r}); "
                 f"the device may need a power cycle or a reflash")
        ap_down(args.keep_ap)

        came_back = False
        deadline = time.time() + args.return_timeout
        while time.time() < deadline:
            time.sleep(5)
            back = parse_kv(admin(args.host, "status") or "")
            if back.get("ipv4") == args.host:
                came_back = True
                break
        record("returns-to-its-own-network", came_back,
               f"back at {args.host}" if came_back
               else f"NOT back at {args.host} after {args.return_timeout}s")

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n  --> {passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
