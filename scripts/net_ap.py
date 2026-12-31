#!/usr/bin/env python3
"""Make the device BE the network, join it, and come back - all over HTTP.

    ./scripts/net_ap.py 192.168.1.186
    ./scripts/net_ap.py 192.168.1.186 --wifi-credentials ~/.config/kvasir/wiznet_wifi.conf
    ./scripts/net_ap.py 192.168.1.186 --wifi-dev wlan0

The mirror of net_switch.py. That one has the device JOIN a network this host
serves; this one has the device SERVE one and has the host join it. Between them
they cover both directions of the only thing the portal is for, and both are
driven the way a person drives it - through the web page, not the admin port.

What it proves, in order:

  1. `POST /mode to=ap` is answered BEFORE the link it arrived over goes away.
     This is not a formality: the reply and the link race, and the loser used to
     be the reply, so the page hung and nobody could tell whether it had worked.
  2. The access point actually appears on the air. A BSS that is configured and
     not beaconing reads identically from the device's own side.
  3. A real client can join it, and gets an address from the device's own DHCP
     server.
  4. The portal answers on the access point's address, and reports `role ap`.
  5. The captive portal works: every name resolves to the device, and a phone's
     connectivity probe gets a redirect rather than the 204 it wanted.
  6. `POST /mode to=sta` over that connection brings it back to its own network.

Step 6 is also the teardown, and it runs in a `finally` - a suite that can leave
the board serving an access point nobody is joined to has stranded it.

Prerequisites: NetworkManager and a free WiFi interface. Without them the suite
SKIPs and says why; on a wired build there is no radio and it skips too.

The access point's SSID is read from the device, never assumed. Its passphrase
cannot be - the driver deliberately has no getter for it - so that one value
comes from --wifi-credentials, the mode-600 file the board's networks were
stored from (scripts/wifi_settings.py); without it the suite skips.
"""

import argparse
import ipaddress
import os
import re
import secrets
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# Shared with net_switch.py rather than copied: two divergent copies of "find a
# usable WiFi interface" is how one of them quietly stops matching the bench.
from net_switch import (  # noqa: E402
    GREEN, RED, RESET, YELLOW,
    admin, parse_kv, portal_status, run, wifi_device,
)
from devlib import http_request  # noqa: E402
from wifi_settings import access_point  # noqa: E402

HTTP_PORT = 80
results = []


def record(name, ok, detail=""):
    results.append((name, ok, detail))
    tag = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
    print(f"    [{tag}] {name:<26} {detail}")
    return ok


def note(text):
    print(f"    [{YELLOW}NOTE{RESET}] {text}")


def post(host, path, body, timeout=10):
    """A form POST via devlib's retrying request - see http_request's docstring
    for why the retry is not optional. The POST that switches the device back
    to its own network is a teardown as well as a test, and its one-shot
    predecessor here is how a sanitize run stranded the board in AP mode."""
    got = http_request(host, "POST", path, body, timeout)
    if got is None:
        return None, "(no response)"
    status, _, page = got
    return status, page


def get(host, path, timeout=8):
    got = http_request(host, "GET", path, None, timeout)
    if got is None:
        return None, ""
    status, _, page = got
    return status, page


def heard(dump, ssid, within):
    """The channel `ssid` was heard on in the last `within` seconds, by `iw dev ... scan dump`, or None."""
    octets = ssid.encode()
    # as iw writes a name: what is not printable, a backslash, and a space at either end, as \xNN
    name = "".join(chr(o) if 0x20 < o < 0x7f and o != 0x5c or o == 0x20 and 0 < i < len(octets) - 1
                   else f"\\x{o:02x}" for i, o in enumerate(octets))
    for station in re.split(r"^BSS ", dump, flags=re.M)[1:]:
        named = re.search(r"^\tSSID: (.*)$", station, re.M)
        ago = re.search(r"last seen: (\d+) ms ago", station)
        if named and ago and named.group(1) == name and int(ago.group(1)) < within * 1000:
            channel = re.search(
                r"(?:DS Parameter set: channel|primary channel:) *(\d+)", station)
            return channel.group(1) if channel else "?"
    return None


def ap_on_air(dev, ssid, seconds=45):
    """The channel of an access point that `dev` hears AFTER this call. The scan list keeps one for a while that has
    gone off the air, so in a second round it would be "up" at once. nmcli has to list it too: it joins from there."""
    since = time.monotonic()
    while time.monotonic() - since < seconds:
        run(["nmcli", "dev", "wifi", "rescan"], timeout=30)
        time.sleep(3)
        listed = run(["nmcli", "-t", "-f", "SSID",
                     "dev", "wifi", "list"], timeout=30)
        waited = time.monotonic() - since
        dump = run(["iw", "dev", dev, "scan", "dump"], timeout=30)
        channel = heard(dump.stdout if dump else "", ssid, waited)
        if channel and ssid in (listed.stdout if listed else "").replace("\\:", ":").splitlines():
            return channel
    return None


def join(dev, ssid, passphrase, attempts=3):
    """Join, retrying, because nmcli answers from its own scan cache.

    `nmcli device wifi connect` looks the SSID up in NetworkManager's cached
    scan list, not on the air, and that cache goes stale in seconds. An access
    point this suite has just watched appear is routinely reported as "The
    Wi-Fi network could not be found" - which reads as the device failing to
    beacon when it is beaconing perfectly. Rescan immediately before each try.
    """
    got = None
    for _ in range(attempts):
        # Wait until nmcli's own list actually contains it before asking nmcli
        # to connect. A bare rescan is not enough - the scan completes
        # asynchronously, and connecting into the gap gives "No network with
        # SSID found" for an access point sitting at signal 95.
        if ap_on_air(dev, ssid, seconds=40) is None:
            continue
        got = run(["nmcli", "device", "wifi", "connect", ssid,
                   "password", passphrase, "ifname", dev], timeout=90)
        if got is not None and got.returncode == 0:
            break
        run(["nmcli", "dev", "disconnect", dev], timeout=30)
        time.sleep(3)
    if got is None or got.returncode != 0:
        return None, (got.stderr.strip() if got else "nmcli timed out")
    addr = run(["ip", "-4", "-o", "addr", "show", "dev", dev])
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/(\d+)",
                  addr.stdout if addr else "")
    if not m:
        return None, "joined but got no IPv4 address (is the device's DHCP server running?)"
    return m.group(1), None


def leave(dev, ssid):
    run(["nmcli", "con", "down", ssid], timeout=30)
    run(["nmcli", "dev", "disconnect", dev], timeout=30)
    # The profile nmcli created for the join; leaving it behind means the host
    # silently reconnects to the board the next time it appears.
    run(["nmcli", "con", "delete", ssid], timeout=30)


# kApConfig's v6, src/NetMain.hpp.
AP_V6 = "fd6b:7076:6e64::1"


def check_ipv6(dev):
    prefix = AP_V6.split("::")[0] + ":"
    address = router = None
    deadline = time.time() + 20
    while time.time() < deadline and (address is None or router is None):
        shown = run(["ip", "-6", "-o", "addr", "show",
                    "dev", dev, "scope", "global"])
        m = re.search(
            rf"inet6 ({re.escape(prefix)}[0-9a-f:]*)/\d+ (?!.*tentative)", shown.stdout if shown else "")
        address = m.group(1) if m else None
        neighbours = run(["ip", "-6", "neigh", "show", "dev", dev])
        m = re.search(r"(fe80:[0-9a-f:]+) .*router",
                      neighbours.stdout if neighbours else "")
        router = m.group(1) if m else None
        time.sleep(1)
    if not record("ipv6-address-from-device", address is not None,
                  f"{dev} got {address}" if address else f"no address in {prefix}:/64 after 20 s"):
        return
    for name, target in (("ipv6-link-local-answers", f"{router}%{dev}" if router else None),
                         ("ipv6-global-answers", AP_V6)):
        if target is None:
            record(name, False, "no router was learned")
            continue
        got = run(["ping", "-6", "-c", "10", "-i", "0.2",
                  "-W", "2", "-I", dev, target], timeout=30)
        m = re.search(r"(\d+) received", got.stdout if got else "")
        answered = int(m.group(1)) if m else 0
        record(name, answered >= 8, f"{answered} of 10 pings of {target}")


def check_failed_join(args, dev, ap_ssid, ap_ip, home):
    """What happens when the network a person picked is not there.

    Three things at once, and none of them was covered:

      * the join-error a user actually reads. `nonet` and `badauth` are a
        distinction the driver goes out of its way to make - one means move
        closer or check the name, the other means the passphrase is wrong and
        retrying will never help - and the page prints those words.
      * ProvisionFallback firing for real. Every other test of it has been by
        inspection; this is a genuine failed join.
      * `reboot` as the recovery, which is the only way back once the device is
        on no network at all.

    It has to be done this way round because a failed join takes the device off
    the network the test is talking to it over: the error cannot be read from
    the old address, only from the access point the fallback then raises. That
    is not a limitation of the test, it is the situation the fallback exists for.
    """
    absent = "no-such-network-" + "".join(secrets.choice("abcdefghijkmnpqrstuvwxyz")
                                          for _ in range(8))
    status, _ = post(args.host, "/connect",
                     f"ssid={absent}&other=&pass=irrelevant0")
    if not record("failed-join-accepted", status is not None and "200" in (status or ""),
                  status or "no response"):
        return

    # ~30 s of grace plus the join attempts before it.
    note(f"waiting for the fallback to raise {ap_ssid} after the join fails")
    if not record("fallback-raises-ap", ap_on_air(dev, ap_ssid, seconds=90) is not None,
                  f"{ap_ssid} on the air" if True else ""):
        return
    address, why = join(dev, ap_ssid, args.ap_pass)
    if not record("fallback-ap-joinable", address is not None,
                  f"{dev} got {address}" if address else why):
        return

    state = parse_kv(get(ap_ip, "/status")[1])
    record("reports-network-not-found", state.get("error") == "network not found",
           f"error={state.get('error')!r}")
    record("remembers-what-was-asked-for", state.get("home") == absent,
           f"home={state.get('home')!r}")
    prov = parse_kv(admin(ap_ip, "provision") or "")
    record("fallback-says-it-fired", prov.get("fallback_triggered") == "1",
           f"fallback_triggered={prov.get('fallback_triggered')}")
    # It had joined successfully before this, so the badauth fast path must NOT
    # have been what fired - see ProvisionFallback.hpp. A device that reports
    # ever_joined=0 here has forgotten it was ever on a network.
    record("knew-it-had-joined-before", prov.get("ever_joined") == "1",
           f"ever_joined={prov.get('ever_joined')}")

    # `mode sta` would send it back to `absent`, which is what it is already
    # failing to find. Only a reboot restores the stored network.
    admin(ap_ip, "reboot")
    leave(dev, ap_ssid)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", help="the device's address on its own network")
    ap.add_argument("--wifi-credentials", metavar="FILE",
                    help="the mode-600 credentials file the board's networks were provisioned from "
                         "(scripts/wifi_settings.py): its access point's passphrase is what this host joins with")
    ap.add_argument("--wifi-dev", default=None,
                    help="host WiFi interface to join with")
    ap.add_argument("--return-timeout", type=int, default=120)
    ap.add_argument("--skip-failed-join", action="store_true",
                    help="skip the deliberate failed-join phase (it costs ~90s)")
    ap.add_argument("--cycles", type=int, default=2,
                    help="how many station->AP->station round trips (default 2)")
    args = ap.parse_args()

    print(f"\n  access point on {args.host}")

    identity = parse_kv(admin(args.host, "status") or "")
    if not identity:
        print(f"    [{RED}FAIL{RESET}] the admin port did not answer")
        return 1
    if "wifi_" not in identity.get("build", ""):
        note(
            f"not a radio build (build={identity.get('build', '?')}); no access point to test")
        return 0

    before = portal_status(args.host)
    ap_ssid = before.get("ap_ssid", "")
    ap_ip = before.get("ap_ip", "")
    home = before.get("home", "")
    if not ap_ssid or not ap_ip:
        note("this build's /status does not name the access point; nothing to join")
        return 0
    if before.get("role") != "sta":
        note(
            f"the device is already role={before.get('role')}; run this from station mode")
        return 0

    dev, why = wifi_device(args.wifi_dev)
    if dev is None:
        note(f"no usable WiFi interface to join with: {why}")
        note("this suite is skipped, not failed")
        return 0
    # Without the passphrase the host cannot join, and the device would be left serving an access point nobody
    # reaches: every suite after this one then finds no device (2026-11-24). Ask before switching, not after.
    own_ap, why = access_point(args.wifi_credentials)
    if own_ap is None:
        note(f"no AP passphrase ({why}); the device is not switched")
        note("this suite is skipped, not failed")
        return 0
    args.ap_pass = own_ap[1]

    print(
        f'    device is on "{home}" at {args.host}; its AP will be "{ap_ssid}" at {ap_ip}')

    joined = False
    try:
        # 1. The switch, and the reply that has to beat the link going away.
        status, page = post(args.host, "/mode", "to=ap")
        if not record("mode-ap-answers", status is not None and "200" in (status or ""),
                      status or page):
            return 1
        record("mode-ap-page-names-ssid", ap_ssid in page,
               "the page tells you which network to join")

        # 2. On the air. Configured-but-not-beaconing looks the same from the
        #    device's own side, which is exactly how a malformed BSS readback
        #    once hid a working access point.
        channel = ap_on_air(dev, ap_ssid)
        if not record("ap-appears-on-air", channel is not None,
                      f"{ap_ssid} on channel {channel}" if channel else "never appeared"):
            return 1

        # 3. A real client joins, and the device's own DHCP server addresses it.
        address, why = join(dev, ap_ssid, args.ap_pass)
        if not record("host-joins-ap", address is not None,
                      f"{dev} got {address}" if address else why):
            note("if this says the passphrase is wrong, the board's stored access point is not the one "
                 "of --wifi-credentials (scripts/wifi_settings.py provision)")
            return 1
        joined = True
        try:
            in_subnet = ipaddress.ip_address(address) in \
                ipaddress.ip_network(f"{ap_ip}/24", strict=False)
        except ValueError:
            in_subnet = False
        record("dhcp-lease-from-device", in_subnet,
               f"{address} is on {ap_ip}'s subnet")

        # 3b. IPv6 on the access point: the router advertisement gives the host an
        #     address, and the access point's own two answer - its link-local one
        #     (the router the advertisement names) and its global one, which once
        #     did not: every reply to a global address was dropped for want of an
        #     on-link prefix.
        check_ipv6(dev)

        # 4. The portal, on the access point.
        status, body = get(ap_ip, "/")
        record("portal-served-on-ap", status is not None and "200" in (status or ""),
               status or "no response")
        state = parse_kv(get(ap_ip, "/status")[1])
        record("device-reports-serving",
               state.get("role") == "ap" and state.get("state") == "serving",
               f"role={state.get('role')} state={state.get('state')}")
        record("portal-offers-the-way-back", f"value=sta" in body and home in body,
               f"button offers to rejoin {home}")

        # 5. The captive portal: what makes a phone open this page by itself.
        dug = run(["dig", "+short", f"@{ap_ip}",
                  "example.com", "A"], timeout=15)
        # dig prints its own remarks (";; communications error ... timed out" before a retry that is answered) among
        # the answers: only the answer lines are compared
        printed = dug.stdout.split("\n") if dug else []
        answers = [line.strip() for line in printed if line.strip()
                   and not line.startswith(";")]
        remarks = [line.strip() for line in printed if line.startswith(";")]
        record("captive-dns-answers", answers == [ap_ip],
               f"example.com -> {', '.join(answers) or '(nothing)'}" + (f" ({'; '.join(remarks)})" if remarks else ""))
        probe = run(["curl", "-s", "-m", "8", "-o", "/dev/null",
                     "-w", "%{http_code} %{redirect_url}",
                     "--resolve", f"connectivitycheck.gstatic.com:80:{ap_ip}",
                     "http://connectivitycheck.gstatic.com/generate_204"], timeout=20)
        out = probe.stdout.strip() if probe else ""
        record("probe-url-redirects", out.startswith("302") and ap_ip in out,
               out or "no response")

    finally:
        # 6. Back to its own network, over HTTP, from the access point side -
        #    and this is the teardown as well as the last assertion.
        if joined:
            status, _ = post(ap_ip, "/mode", "to=sta")
            record("mode-sta-answers", status is not None and "200" in (status or ""),
                   status or "no response")
            leave(dev, ap_ssid)
        else:
            note("never joined; asking the device to go back over its own network")
            post(args.host, "/mode", "to=sta")

        came_back = False
        deadline = time.time() + args.return_timeout
        while time.time() < deadline:
            time.sleep(5)
            back = parse_kv(admin(args.host, "status") or "")
            if back.get("ipv4") == args.host and back.get("role") == "sta":
                came_back = True
                break
        record("returns-to-station", came_back,
               f"back on \"{home}\" at {args.host}" if came_back
               else f"NOT back after {args.return_timeout}s")

        # And EVERY service with it, not just the admin port that answered.
        #
        # This is what scripts/net_mode_cycle.py was written for - "each bug
        # that produced was SILENT: the device stayed pingable, TCP kept
        # working, and only the UDP services quietly stopped answering". The
        # round trip above already puts the device through exactly the switch
        # that breaks them, so the check belongs here rather than in a second
        # suite that would have to arrange the same thing again.
        if came_back:
            after = parse_kv(admin(args.host, "services") or "")
            missing = [k for k in ("mdns_started", "dns_started", "ptp_started")
                       if after.get(k) != "1"]
            record("services-rebound-after-switch", not missing,
                   f"missing {missing}" if missing else "mdns, dns and ptp all restarted")
            slook = parse_kv(admin(args.host, "slook") or "")
            record("slook-rebound-after-switch", bool(slook),
                   "slook answers after the round trip")

        # A SECOND round trip, deliberately, and lighter than the first.
        #
        # net_mode_cycle.py's whole point is that once is not enough: a socket
        # that is released and rebound wrongly frequently survives the first
        # switch and fails the second, because the first leaves a handle behind
        # that the second then overwrites. One cycle would miss exactly the bug
        # class this is here for. No captive-portal assertions this time - those
        # were proved above and do not depend on how many times we have switched.
        if came_back and not args.skip_failed_join:
            check_failed_join(args, dev, ap_ssid, ap_ip, home)
            came_back = False
            deadline = time.time() + args.return_timeout
            while time.time() < deadline:
                time.sleep(5)
                back = parse_kv(admin(args.host, "status") or "")
                if back.get("ipv4") == args.host and back.get("role") == "sta":
                    came_back = True
                    break
            record("recovers-after-failed-join", came_back,
                   f"back at {args.host}" if came_back else "still lost")

        for cycle in range(2, args.cycles + 1):
            if not came_back:
                break
            post(args.host, "/mode", "to=ap")
            if not record(f"cycle{cycle}-ap-up", ap_on_air(dev, ap_ssid) is not None,
                          f"{ap_ssid} back on the air"):
                break
            address, why = join(dev, ap_ssid, args.ap_pass)
            if not record(f"cycle{cycle}-host-joins", address is not None,
                          f"{dev} got {address}" if address else why):
                break
            post(ap_ip, "/mode", "to=sta")
            leave(dev, ap_ssid)
            again = False
            deadline = time.time() + args.return_timeout
            while time.time() < deadline:
                time.sleep(5)
                back = parse_kv(admin(args.host, "status") or "")
                if back.get("ipv4") == args.host and back.get("role") == "sta":
                    again = True
                    break
            record(f"cycle{cycle}-returns", again, f"back at {args.host}")
            if again:
                after = parse_kv(admin(args.host, "services") or "")
                missing = [k for k in ("mdns_started", "dns_started", "ptp_started")
                           if after.get(k) != "1"]
                record(f"cycle{cycle}-services-rebound", not missing,
                       f"missing {missing}" if missing else "all restarted")

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n  --> {passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
