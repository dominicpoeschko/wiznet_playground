#!/usr/bin/env python3
"""The WiFi provisioning portal: the scan, the page, and the captive-portal redirect.

    ./scripts/net_portal.py 192.168.1.237
    ./scripts/net_portal.py 192.168.1.237 --skip connect

Radio builds only - a wired board has no `portal` command and no port 80, and the
suite says SKIPPED rather than FAILED there.

What this covers that a browser cannot. The page is built from SSIDs that arrived
in beacons from access points nobody here controls, so the one check that matters
most is that a network whose name contains HTML reaches the document escaped. That
cannot be arranged over the air, so it is asserted two ways: the escaper itself is
proved on the host (kvasir_devices/test/net/test_http_text.cpp), and here every
SSID the device reports through the admin port is looked for in the page in its
escaped form and rejected in its raw form.

`connect` is destructive - it makes the board leave the network this suite is
talking to it over - so it is NOT run by default. `--only connect` asks for it,
and it deliberately submits a network that does not exist, so the board fails to
join and the provisioning fallback brings it back within about half a minute.
"""

import argparse
import html
import re
import socket
import sys
import time

# The admin port lives in devlib: this file used to carry its own copy of
# `admin()`, and the eight copies had drifted apart in ways that mattered.
# See devlib.py.
from devlib import ADMIN_PORT, admin, http_request
HTTP_PORT = 80
GREEN, RED, YELLOW, RESET = "\033[32m", "\033[31m", "\033[33m", "\033[0m"

results = []


def record(name, ok, detail=""):
    results.append((name, ok, detail))
    tag = f"{GREEN}PASS{RESET}" if ok else f"{RED}FAIL{RESET}"
    print(f"    [{tag}] {name:<24} {detail}")
    return ok


def request(host, method, path, body=None, timeout=8, attempts=2):
    """devlib's retrying http_request - the docstring there is this suite's
    original one, moved so net_ap.py and net_switch.py stop drifting from it."""
    return http_request(host, method, path, body, timeout, attempts)


def parse_kv(text):
    out = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line == "end":
            continue
        parts = line.split(None, 1)
        out[parts[0]] = parts[1] if len(parts) > 1 else ""
    return out


def scan_table(host):
    """The `portal` reply, as (ssids, state)."""
    text = admin(host, "portal")
    if text is None:
        return None, {}
    ssids = []
    for line in text.splitlines():
        if line.startswith("net "):
            # `net <rssi> <channel> <security> <ssid>` - the SSID is last
            # because it is the only field that may contain a space.
            parts = line.split(None, 4)
            if len(parts) == 5:
                ssids.append(parts[4])
    return ssids, parse_kv(text)


# --------------------------------------------------------------------------


def check_scan(host, wait):
    started = admin(host, "portal scan")
    if started is None:
        record("scan-command", False, "no reply on the admin port")
        return []
    if "scan started" not in started and "already running" not in started:
        record("scan-command", False, started.strip().splitlines()[:1])
        return []
    record("scan-command", True, started.strip().splitlines()[0])

    started = time.time()
    ssids, state = [], {}
    while time.time() - started < wait:
        time.sleep(1.0)
        ssids, state = scan_table(host)
        if state.get("scanning") == "0" and state.get("heard", "0") != "0":
            break

    record("scan-completes", state.get("scanning") == "0",
           f"scanning={state.get('scanning')} after {time.time()-started:.0f}s")
    # The count that makes the answer legible. A scan of air holding one named
    # network on three channels is CORRECT and reports "1 network" - which reads
    # as a failure unless the number of access points actually heard is next to
    # it. This board is 2.4 GHz only, so a laptop beside it will always list
    # more.
    record("scan-heard-access-points", int(state.get("heard", "0")) > 0,
           f"{state.get('heard')} heard, {state.get('hidden')} unnamed, "
           f"{len(ssids)} named network(s)")
    # A bench with no access points in range is not a device fault, so this is
    # reported rather than judged - but say so loudly, because every check below
    # is weaker without networks to look at.
    if not ssids:
        print(f"    [{YELLOW}NOTE{RESET}] no NAMED networks in range; the page checks "
              f"cannot see a populated list")
    else:
        record("scan-finds-networks", True,
               f"{len(ssids)} networks: {', '.join(ssids[:4])}")
    return ssids


def check_page(host, ssids):
    got = request(host, "GET", "/")
    if not got:
        record("page-served", False, "no response on port 80")
        return
    status, headers, body = got
    record("page-served", status.startswith("HTTP/1.1 200"), status)
    record("page-content-type", headers.get("content-type", "").startswith("text/html"),
           headers.get("content-type", "(absent)"))
    # A body shorter than Content-Length means the drain stopped early, which is
    # the failure mode a response assembled across poll passes actually has.
    declared = headers.get("content-length")
    record("page-content-length",
           declared is not None and int(declared) == len(body.encode()),
           f"declared {declared}, received {len(body.encode())}")
    record("page-has-form", 'action="/connect"' in body and 'name=ssid' in body,
           "the connect form is present")
    record("page-has-rescan", 'action="/scan"' in body,
           "the rescan form is present")
    # The button and the counts are driven by the poll, never by what was true
    # at render time - that was the bug where "Scanning..." stuck for ever.
    record("page-button-is-live", "getElementById('b')" in body and "b.disabled=sc" in body,
           "the scan button is driven by /status, not by the render")
    # A COMPARISON against a baked-in generation, not an edge on `scanning`.
    # The edge version is broken because a sweep is faster than the poll
    # interval, so the page showed a live count of N above a dropdown listing
    # one. Assert the mechanism, not just that some reload exists.
    record("page-reloads-on-finish",
           "location.reload()" in body and "const g0=" in body
           and "+v.generation!==g0" in body,
           "a new scan generation re-renders the list")
    record("page-has-manual-ssid", 'name=other' in body,
           "a hidden network can be joined by typing its name")
    # The mode button, and specifically that it offers the REVERSE of the
    # current role - a control that can only be pressed one way is how a device
    # ends up with no way back.
    record("page-has-mode-button", 'action="/mode"' in body and 'name=to' in body,
           "the role toggle is present")
    role = parse_kv(admin(host, "status") or "").get("role")
    if role in ("sta", "ap"):
        wanted = "sta" if role == "ap" else "ap"
        record("mode-button-offers-the-way-back", f'name=to value={wanted}' in body,
               f"role={role}, button posts to={wanted}")
    record("page-not-truncated", "page truncated" not in body,
           "the body fitted in the writer")

    # The check this suite exists for.
    for ssid in ssids:
        escaped = html.escape(ssid, quote=True).replace("&#x27;", "&#39;")
        if not record(f"page-lists-{ssid[:12]}", escaped in body,
                      "the SSID appears in its escaped form"):
            continue
        if any(c in ssid for c in "<>&\"'"):
            record(f"page-escapes-{ssid[:12]}", ssid not in body,
                   "and never in its raw form")


def check_generation(host):
    """The dropdown must not be able to go stale against the live counters.

    This is the bug this check exists for, reproduced exactly: render the page,
    run a scan, and require that the generation the page was built with is no
    longer the current one - which is what makes the page reload itself. A sweep
    finishes in about a second, faster than the page's poll interval, so any
    mechanism that depends on CATCHING the radio mid-scan misses it.
    """
    got = request(host, "GET", "/")
    if not got:
        record("generation-in-page", False, "no page")
        return
    body = got[2]
    m = re.search(r"const g0=(\d+)", body)
    if not m:
        record("generation-in-page", False,
               "the page bakes in no scan generation")
        return
    before = int(m.group(1))
    record("generation-in-page", True, f"page rendered at generation {before}")

    admin(host, "portal scan")
    started = time.time()
    while time.time() - started < 20:
        time.sleep(1.0)
        state = parse_kv(admin(host, "portal") or "")
        if state.get("scanning") == "0" and int(state.get("generation", before)) > before:
            record("generation-advances", True,
                   f"{before} -> {state.get('generation')} after a sweep")
            # And the freshly rendered page must agree, or a reloaded page would
            # immediately decide it is stale again and reload for ever.
            again = request(host, "GET", "/")
            m2 = re.search(r"const g0=(\d+)", again[2]) if again else None
            record("generation-settles",
                   m2 is not None and m2.group(1) == state.get("generation"),
                   f"a re-rendered page carries {m2.group(1) if m2 else '?'}")
            return
    record("generation-advances", False,
           "the generation did not move after a scan")


def check_provision(host):
    state = parse_kv(admin(host, "provision") or "")
    if not state:
        record("provision-command", False, "no reply")
        return
    record("provision-command", True,
           f"available={state.get('fallback_available')} "
           f"triggered={state.get('fallback_triggered')} "
           f"grace={state.get('grace_ms')}ms")
    # Both roles ship in this firmware, so the fallback must be compiled in. A 0
    # here means Roles was narrowed and the portal can never be reached from a
    # board that cannot join anything - the exact situation it exists for.
    record("provision-available", state.get("fallback_available") == "1",
           "both radio roles are compiled in")


def check_status(host):
    got = request(host, "GET", "/status")
    if not got:
        record("status-served", False, "no response")
        return
    status, headers, body = got
    record("status-served", status.startswith("HTTP/1.1 200"), status)
    record("status-plain-text", headers.get("content-type", "").startswith("text/plain"),
           headers.get("content-type", "(absent)"))
    state = parse_kv(body)
    # The keys the page's poll script reads. A rename here breaks the page
    # silently - the div just stops updating - so it is asserted.
    missing = [k for k in ("role", "state", "ssid", "ip", "error", "scanning",
                           "networks", "heard", "hidden", "scanned_once", "generation")
               if k not in state]
    record("status-keys", not missing,
           f"missing {missing}" if missing else "all present")
    record("status-role", state.get("role")
           in ("ap", "sta"), f"role={state.get('role')}")


def check_redirect(host):
    # The OS connectivity probes, by their real paths. Every one of them has to
    # be redirected to the page, and the Location has to be ABSOLUTE - a
    # relative one would send the phone back to Google's host, not to us.
    for path in ("/generate_204", "/gen_204", "/hotspot-detect.html",
                 "/ncsi.txt", "/connecttest.txt", "/library/test/success.html"):
        got = request(host, "GET", path)
        if not got:
            record(f"redirect-{path}", False, "no response")
            continue
        status, headers, _ = got
        location = headers.get("location", "")
        ok = status.startswith(
            "HTTP/1.1 302") and location.startswith("http://")
        record(f"redirect{path}", ok,
               f"{status.split(' ', 1)[-1]} -> {location or '(none)'}")


def check_bad_requests(host):
    got = request(host, "POST", "/connect", body="ssid=&pass=x")
    record("connect-empty-ssid", got is not None and "400" in got[0],
           got[0] if got else "no response")

    # Refused, not truncated: the whole reason Field::Status exists.
    got = request(host, "POST", "/connect", body="ssid=x&pass=" + "y" * 200)
    record("connect-long-pass", got is not None and "400" in got[0],
           got[0] if got else "no response")

    got = request(host, "POST", "/connect", body="ssid=x&pass=%zz")
    record("connect-bad-escape", got is not None and "400" in got[0],
           got[0] if got else "no response")

    # An empty pick with an empty typed name must be refused, not joined.
    got = request(host, "POST", "/connect", body="ssid=&other=&pass=x")
    record("connect-no-network", got is not None and "400" in got[0],
           got[0] if got else "no response")

    # An unknown mode must be refused rather than acted on - this endpoint can
    # take the network away, so it is the last place to be liberal.
    got = request(host, "POST", "/mode", body="to=nonsense")
    record("mode-rejects-unknown", got is not None and "400" in got[0],
           got[0] if got else "no response")
    got = request(host, "POST", "/mode", body="")
    record("mode-rejects-empty", got is not None and "400" in got[0],
           got[0] if got else "no response")

    got = request(host, "PUT", "/")
    record("method-not-implemented", got is not None and ("501" in got[0] or "405" in got[0]),
           got[0] if got else "no response")

    # A request whose headers never end must be answered rather than left to the
    # idle deadline - ten seconds of silence reads as a dead device.
    try:
        with socket.create_connection((host, HTTP_PORT), 12) as s:
            s.sendall(b"GET / HTTP/1.1\r\n")
            s.sendall(b"X-Pad: " + b"a" * 4000 + b"\r\n")
            s.settimeout(12)
            raw = b""
            while True:
                data = s.recv(4096)
                if not data:
                    break
                raw += data
        record("oversized-headers", raw.startswith(b"HTTP/1.1 4"),
               raw.split(b"\r\n")[0].decode(errors="replace") if raw else "closed silently")
    except OSError as e:
        record("oversized-headers", False, str(e))


def check_serial_requests(host, count=5):
    """The port is a single slot. Requests must queue, not be refused for ever."""
    ok = 0
    for _ in range(count):
        got = request(host, "GET", "/status", timeout=10)
        if got and got[0].startswith("HTTP/1.1 200"):
            ok += 1
    record("back-to-back-requests", ok == count, f"{ok}/{count} answered")


def check_connect(host, ssid):
    """Destructive: asks the board to join a network that does not exist."""
    got = request(host, "POST", "/connect",
                  body=f"ssid={ssid}&pass=not-the-passphrase")
    if not got:
        record("connect-accepted", False, "no response")
        return
    record("connect-accepted", got[0].startswith("HTTP/1.1 200"), got[0])
    print(f"    [{YELLOW}NOTE{RESET}] the board is now leaving this network; "
          f"waiting for the provisioning fallback")

    started = time.time()
    while time.time() - started < 90:
        time.sleep(5)
        state = parse_kv(admin(host, "status") or "")
        if state.get("role") != "ap":
            continue
        record("fallback-returns-ap", True,
               f"back in AP mode after {int(time.time()-started)}s")
        # Being in AP mode is not the same claim as HAVING FALLEN BACK to it -
        # the board could have been asked. `provision` is the only place that
        # distinguishes them.
        prov = parse_kv(admin(host, "provision") or "")
        record("fallback-was-automatic", prov.get("fallback_triggered") == "1",
               f"fallback_triggered={prov.get('fallback_triggered')}")
        return
    record("fallback-returns-ap", False, "still not in AP mode after 90s")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host")
    ap.add_argument("--scan-wait", type=int, default=12,
                    help="seconds to let a scan finish (default 12)")
    ap.add_argument("--only", default="", help="comma separated: scan,page,status,generation,provision,"
                                               "redirect,requests,serial,connect")
    ap.add_argument("--skip", default="")
    ap.add_argument("--connect-ssid", default="no-such-network-xyz",
                    help="the SSID --only connect submits; it should NOT exist")
    args = ap.parse_args()

    only = {s for s in args.only.split(",") if s}
    skip = {s for s in args.skip.split(",") if s}

    def wanted(name):
        return (not only or name in only) and name not in skip

    print(f"\n  portal on {args.host}")

    identity = parse_kv(admin(args.host, "status") or "")
    if not identity:
        print(f"    [{RED}FAIL{RESET}] the admin port did not answer")
        return 1
    if "wifi_" not in identity.get("build", ""):
        print(f"    [{YELLOW}SKIP{RESET}] not a radio build "
              f"(build={identity.get('build', '?')}); the portal is radio only")
        return 0

    ssids = check_scan(args.host, args.scan_wait) if wanted(
        "scan") else scan_table(args.host)[0]
    if wanted("page"):
        check_page(args.host, ssids or [])
    if wanted("status"):
        check_status(args.host)
    if wanted("generation"):
        check_generation(args.host)
    if wanted("provision"):
        check_provision(args.host)
    if wanted("redirect"):
        check_redirect(args.host)
    if wanted("requests"):
        check_bad_requests(args.host)
    if wanted("serial"):
        check_serial_requests(args.host)
    # Never by default: it takes the board off this network.
    if "connect" in only:
        check_connect(args.host, args.connect_ssid)

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n  --> {passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
