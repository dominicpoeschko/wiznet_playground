# The WiFi provisioning portal

Radio builds only (`wifi_*`). Three small services that let you choose the network the board
joins from a web page instead of by reflashing it.

## Why it exists

WiFi credentials were compiled into `src/main.cpp` when this was written, and the only way to
replace them at runtime was `mode sta <ssid> <pass>` on the admin port, which requires already
being on a network. A board carried to a different WiFi had to be reflashed. That is the gap
this closes. Since then the board's own networks are stored on it, set by `wifi sta` / `wifi ap`
on the admin port (src/services/WifiSettings.hpp, docs/TESTING.md "WiFi credentials") - never a
config member or a build flag; what the portal joins is not stored.

## The three parts

| File | What it is |
|---|---|
| `src/services/WifiPortal.hpp` | The HTTP server on TCP 80: the page, the form, `/status`, and the catch-all redirect. |
| `src/services/CaptiveDns.hpp` | UDP 53, bound only while the board is an access point: every name resolves to this device. |
| `src/services/ProvisionFallback.hpp` | A station that has not joined for 30 s (or was refused outright) becomes an access point - unless the network is one it has been on since boot: then it keeps trying. |

Plus, in `kvasir_devices`: scanning in the driver (`Cyw43Scan.hpp` + `Cyw43Raw::start_scan`,
documented in [Cyw43.md](../../kvasir_devices/docs/Net/Cyw43.md)) and the HTTP text helpers
(`Net/HttpText.hpp`, [HttpText.md](../../kvasir_devices/docs/Net/HttpText.md)).

`WifiPortal` is shaped like `LineCommandServer` on purpose — one connection at a time from a
`TcpConnectionPool::Port`, an idle deadline, a reply assembled into a `TextWriter` and drained
across poll passes. That file had already solved every one of those problems; only the framing
differs, and the framing lives in `HttpText.hpp` so it can be tested on a host.

## How you use it

Normally you do not have to do anything. The board boots as a station; if it joins, the portal
is simply also reachable at `http://<its address>/`. If it *cannot* join — wrong passphrase,
or the network is not there — `ProvisionFallback` starts the access point after about thirty
seconds, and the SSID and passphrase are the stored ones (`wifi ap`; an access point without a
passphrase is refused, docs/TESTING.md "WiFi credentials"). Join that from a phone or laptop,
and the captive-portal DNS should make the page open by itself; if it does not, browse to `http://192.168.42.1/`.

**A station that has been on its network does not fall back from it** (dominic, 2026-11-27). The
access point is for a board that has not joined the network it is asked to join since it booted:
carried somewhere new, given a wrong passphrase, or sent by this page to a network that is not
there. A board that HAS been on the network keeps looking for it for as long as it takes - a
router that reboots, an access point without power - and is back when the network is. `provision`
says which it is (`joined_this_network`) and counts the times the thirty seconds ran out on such a
network and the board stayed a station (`kept_station`). The network is its name and its passphrase:
another passphrase given for the network in use - on this page, by `mode sta` or `wifi sta` - has
joined nothing yet, and a mistyped one brings the access point. What this gives up: a passphrase changed
at the router. The board retries until it is power-cycled; then it has never joined, and thirty
seconds later the page is there.

**A radio that falls silent does not use the thirty seconds up.** A chip that answers and sends nothing
any more - its supply dipped, its firmware died - is restarted by the driver within about four seconds
([Cyw43.md](../../kvasir_devices/docs/Net/Cyw43.md), `chip_silent_restarts`), and the thirty seconds count
from that restart: until then nobody was looking for the network. A radio that falls silent at every
join has three minutes in all (`silentLimit`); then the access point is tried, which may work where the
join does not. Both rules above hold beside it: a wrong passphrase still brings the page, and a station
that has been on its network stays one.

**The access point of the fallback is left again when nobody uses it** (`ProvisionFallback::apUnused`,
five minutes without a frame from anybody on it): the station looks for its network for one grace, and
the access point is back if it is not there. A network that was only late - after a power cut the
board is up before the router - is joined that way, and so is one given by `wifi sta` over the access
point, without a reboot. The page asks every 1.5 s, so the access point stays under anybody who is on
it. One that was asked for (`mode ap`, the page's button) and came up is left to whoever asked.

By hand, over the admin port:

```bash
nc 192.168.1.237 8083 <<< "portal"        # the scan table and the portal's state
nc 192.168.1.237 8083 <<< "portal scan"   # start a sweep
nc 192.168.1.237 8083 <<< "provision"     # did the fallback fire, or was the AP asked for?
nc 192.168.1.237 8083 <<< "mode ap"       # get the portal without waiting for a failed join
```

## Routes

| Request | Response |
|---|---|
| `GET /` | The page: a `<select>` of what the last scan found, a text field for a network that is not in it, a passphrase field, a rescan button, and two `<div>`s the poll updates. The first visit of a boot starts a scan by itself. |
| `POST /connect` | `ssid` (from the list) and/or `other` (typed), plus `pass`, form-urlencoded. A typed name wins. Calls `connect()` and answers before the link goes away. |
| `POST /scan` | Starts a sweep, `303` back to `/`. |
| `POST /mode` | `to=ap` or `to=sta`. Switches the radio's role, deferred like `/connect`. Anything else is a 400. |
| `GET /status` | `text/plain`, the same `<name> <value>` shape the admin port uses: `role`, `state`, `ssid`, `ip`, `error`, `scanning`, `networks`, `heard`, `hidden`, `scanned_once`. |
| anything else | `302` to `http://<our address>/`. |

That last row **is** the captive-portal integration. Android asks for `/generate_204`, Apple
for `/hotspot-detect.html`, Windows for `/ncsi.txt`, and each vendor adds more; enumerating
them is a list that is always one release out of date, while "the page is over here" in answer
to anything we do not serve is not. The `Location` is absolute, because the probe URL belongs
to somebody else's host and a relative redirect would send the phone back to it.

## The page is driven by the poll, never by the render

This is worth stating plainly because the obvious implementation is wrong and looks right.

Pressing **Scan again** posts to `/scan`, gets a `303`, and the browser re-fetches `/` — all
of which happens *while the sweep is still running*. So a button whose label is chosen when
the HTML is generated renders "Scanning…" and then **never changes again**, because nothing
re-renders a static page. It reads as a scan that never finishes. That was the first version.

Now the rendered HTML is only a starting point. The poll reads `/status` every 1.5 s and sets
the button's label and disabled state from `scanning`. While a sweep runs the status line
counts up — "Scanning… 3 so far" — so there is visible evidence it is working rather than a
frozen label.

**The list refreshes on a generation number, not on an edge**, and that distinction is the
second bug this file records. Watching `scanning` for a 1 → 0 transition is the obvious way to
notice a finished sweep, and it is wrong: a sweep here takes about a second and the page polls
every 1.5, so the poll routinely never sees `scanning` true at all. The transition is missed,
no reload happens, and the page shows a live count of three networks above a dropdown listing
one — reported exactly that way. So the page bakes in the `scan_generation()` it was rendered
with (`const g0=…`), compares it against the `generation` field in `/status`, and reloads when
they differ. A value cannot be missed the way an event can, and it works no matter who started
the scan — pressing the button, the automatic first-visit sweep, or `portal scan` on the admin
port.

`net_portal.py`'s `generation-in-page` / `generation-advances` / `generation-settles` checks
reproduce that bug directly: render the page, scan, and require the baked-in number to have
moved and a re-render to settle on the new one (a page that never settles would reload for
ever).

## "Only one network" is usually the truth

The second line under the status box reads, for example, *"1 network(s) from 22 access points
heard, 4 unnamed. 2.4 GHz only."* Every part of that sentence is there because its absence
caused a wrong diagnosis:

- **Networks are deduplicated by name**, so one SSID served by six access points on three
  channels is one row. The row count alone therefore says very little.
- **`heard`** is every result before deduplication. If it is large and `networks` is 1, the
  scan is working and the air really does hold one named network.
- **`hidden`** counts access points that suppress their SSID. They cannot be listed, which is
  what the *"Or a network not listed"* field is for — type the name and it is used instead of
  the selection.
- **2.4 GHz only** is a property of the CYW43439. A laptop beside the board will list networks
  this radio physically cannot see. Compare against a 2.4 GHz-only view before suspecting the
  scan: `nmcli dev wifi list` shows the channel, and anything above 14 is out of reach.

## Two bugs the first hardware run of the full flow found

Both were found by doing the obvious thing — join network A, then use the page to move to
network B — and neither was in the HTTP or the scan code.

**Changing SSID kept the old network's addressing.** The board associated with the new access
point perfectly and then reported `DHCP lease: 192.168.1.186` — an address from the network it
had just left — along with that network's SLAAC prefix, and `net status: IPV4 + IPV6` as though
everything were fine. It was reachable from nowhere. `Cyw43Raw::connect()` now calls
`forget_addressing()` when the SSID actually changes, which is what `switch_role()` had always
done for a role change. See [Cyw43.md](../../kvasir_devices/docs/Net/Cyw43.md). The healthy log line
after a move is `net status: LINK (no address)` followed by a lease from the *new* subnet.

**The fallback was a trapdoor.** `ProvisionFallback` fell back to the access point and, by
design, never left. Two things then went wrong at once: it fired on `join_error() == badauth`
after the board had been happily joined for two and a half minutes — a deauthentication and
re-association looks like a rejected authentication — and the access point it started never
came up, leaving the board in a chip-restart loop with no station link, no access point, and no
way back. It had to be recovered over SWD.

Both halves are fixed. The `badauth` fast path is off once a join has succeeded this boot
(`ever_joined` in `provision`), because a passphrase that worked a moment ago has not become
wrong. And a fallback that does not produce a *working* access point within `ApGrace` (20 s) is
undone; after `maxApAttempts` in a row the device stays a station, because a station that keeps retrying
recovers by itself when its network returns, and tries the access point once every ten minutes
(`apRetry`). `provision`
reports `ever_joined`, `ap_attempts` and `gave_up` so a test can see which path ran.

**And an access point that DID come up was a trapdoor of its own** (2026-11-27). The fallback
fired for any station without link for thirty seconds, also one that had been on its network for
hours, and a working access point is never left ("a person is on the portal"). Twice in one
afternoon a lost link and three failed joins ended there, the network itself fine throughout,
and the board served its page to nobody for 9 and 13 minutes until something reset it. A router
that reboots would do that to every board. Now the fallback asks whether the station has been
on this network since boot, and if so it stays a station (above). The `dhcp-client` suite takes
its access point away for the grace plus twenty seconds and looks: no access point of the
board's on the air, the board back by itself, `kept_station` one higher.

**The reply outran the link it travelled over.** `POST /connect` called `connect()` inline, and
on a station-to-station SSID change nothing holds the link up: it dropped on the spot and the
response died in the send queue. The page hung and the browser eventually timed out, so the
person who pressed Connect could not tell whether it had worked. (An access-point-to-station
switch was fine, because the driver's `RoleSwitchDelay` holds *that* back — the two paths only
looked interchangeable.) The join is now deferred: credentials are validated immediately, the
reply is written, and `apply_pending()` runs `ApplyDelay` (300 ms) after the response has been
handed to TCP.

The first attempt at that fix did nothing at all, in an instructive way: the deferred call sat
after `service()`'s `if(!conn_) return`, and a pending join becomes due exactly when there is no
connection any more. The log said "will join X once this page has been sent" and then nothing.
It now runs at the top of `service()`, before every early return.

**Resolved, and it was not the access point.** `cyw43: AP never came up (bss reads down)`
restarted the chip every 1.8 seconds while `pico-chaos` was beaconing at full signal the whole
time. The *readback* was malformed: per-BSS state wants the bsscfg index in the request payload
with the ioctl addressed to interface 0, and the driver was sending a zeroed payload to
interface 1. See [Cyw43.md](../../kvasir_devices/docs/Net/Cyw43.md). The check that exposed it was
only added the same day, which is why AP mode had appeared to work before — nothing looked at
the value.

## Testing the page from a phone

A phone cannot reach a device that is not on a network the phone is already on, so to try this
the way a real user would, the board has to *become* the network. The page's mode button does
that: in station mode it reads **"Become an access point (pico-chaos)"**, and once serving it
reads **"Rejoin <the old network>"**. The label and the direction come from the poll, so it is
correct whichever role the device is in, and the reverse is always the offer — a control that
can only be pressed one way is how a device ends up with no way back.

Two guards make it safe to press:

- `ProvisionFallback` supervises **any** access point that never reaches `ready()`, not only
  ones it started itself, and returns the radio to station mode after `ApGrace` (20 s). Verified
  on hardware: `portal: switching to access point` → `AP never came up` → twenty seconds later
  `provision: the access point did not come up - back to station mode`, and the board was back
  on the LAN by itself.
- The reply is sent before the switch happens, so the phone or browser sees the instructions
  (which SSID to join, which address to browse to) rather than a dead connection.

Verified end to end from a laptop standing in for the phone: joined `pico-chaos`, got
192.168.42.100 from the device's own DHCP server, loaded the portal on 192.168.42.1, every name
resolved to the device, and Android's `/generate_204` returned a 302 to the page — which is what
makes the "Sign in to network" sheet appear. `net_ap.py` runs exactly that on every pass.

**Scanning while serving does not drop clients.** This was flagged as an unverified assumption
when the portal was designed and is now measured: a sweep while the AP was serving heard 19
access points and the joined client stayed associated at -36 dBm with 3/3 pings throughout. The
chip goes off-channel briefly and the association survives it.

## Things worth knowing

**It is unauthenticated, and cannot really be otherwise.** Somebody who cannot get on the
network yet cannot log in either. In AP mode the exposure is whoever is in radio range and
knows the AP passphrase; in station mode it sits on the LAN beside the admin port, which has
never had authentication either. Do not ship this on anything that leaves a bench — the same
sentence `Traits::faultInjection` carries.

**What the portal joins is not stored.** It lives in RAM. A reboot returns to the stored
networks: `wifi sta` / `wifi ap` on the admin port (src/services/WifiSettings.hpp), kept in
two flash sectors of their own and never in the source or the build. The tests rely on the
difference: they move the board with the portal or `mode`, and a reboot brings it home.

**SSIDs are attacker-controlled text.** Each one is 32 bytes chosen by whoever put that access
point there, and it reaches the page twice — inside an attribute and as element text. Every
one goes through `Kvasir::Net::http::put_escaped`, and the driver additionally reduces an SSID
to printable ASCII before it ever leaves `Cyw43Scan.hpp`. `net_portal.py` asserts both halves:
the escaped form must appear and the raw form must not.

**A form field that does not fit is refused, not truncated.** `Field::Status::too_long` gets a
"that passphrase is longer than this device can store" page. Clamping instead is how a 96-byte
command buffer once accepted a long passphrase, reported success, and joined nothing.

**Rescanning while serving the AP has not been proven on hardware.** An escan is asynchronous
and does not change the radio's role, so it should ride alongside the AP with only a brief
off-channel gap. If clients turn out to drop during a sweep, the fix is to scan only in station
mode and say so on the button.

**The portal costs stack, not `.bss`.** Like every other service it is a local in `main()`, and
its request and response buffers are about 6.5 KB. Measured peak stack before it was 16824 B
against a 32 KB `MIN_STACK_SIZE` floor; re-measure with `src/StackUsage.hpp` before assuming
the margin is still what the comment in `CMakeLists.txt` claims.

## Testing

```bash
./scripts/net_portal.py 192.168.1.237                  # in run_all.sh, non-destructive
./scripts/net_switch.py 192.168.1.237                  # in run_all.sh, device joins our AP
./scripts/net_ap.py     192.168.1.237                  # in run_all.sh, device IS the AP
./scripts/net_portal.py 192.168.1.237 --only connect   # destructive: takes the board off this LAN
```

Two suites cover the two directions of the only thing the portal is for, and **both run on
every radio test pass**, both driven through the web page rather than the admin port, because
that is how a person drives them:

| Suite | Direction |
|---|---|
| `net_switch.py` | The device **joins** an access point this host serves, and comes back. |
| `net_ap.py` | The device **becomes** an access point, this host joins it, and it comes back. |

`net_ap.py` asserts, in order: `POST /mode to=ap` is answered *before* the link it arrived over
goes away; the access point actually appears on the air (configured-but-not-beaconing reads
identically from the device's own side — that is how a malformed BSS readback once hid a working
AP for an afternoon); a real client joins and is addressed by the device's own DHCP server; the
portal answers there and reports `role ap`; the captive portal resolves every name to the device
and redirects a phone's connectivity probe; and `POST /mode to=sta` brings it home. That last
step is the teardown as well as an assertion — a suite that can leave the board serving an
access point nobody is joined to has stranded it, so the restore runs in a `finally` and is
checked rather than assumed.

It reads the access point's SSID and address from `/status` (`ap_ssid`, `ap_ip`) rather than
keeping its own copy of `kApConfig`, because a copy drifts and the symptom of drift is "the AP
never appeared", which reads as a radio fault. The passphrase cannot be read — the driver has no
getter for it, deliberately — so that one value comes from `--wifi-credentials`, the mode-600 file
the board's networks were stored from (`scripts/wifi_settings.py`).

`net_switch.py` is the other half. It stands up a real 2.4 GHz access point on the host, drives the device's own
page to join it, and then requires that the device is on the **new** subnet with a **different**
address, that the old network's IPv6 global is gone, and that it can actually be talked to
there — ping, admin port, `services`. Then it puts the board back.

It needs no credentials from you, and that is what lets it live in the repository: it restores
the board with `reboot` on the admin port, and because what the portal joins is deliberately not
stored the device comes back on its stored network (`wifi sta`). It skips itself,
loudly, on a wired build or on a host with no spare WiFi interface.

`--only connect` on `net_portal.py` deliberately submits a network that does not exist, so the
join fails and `ProvisionFallback` brings the access point back within about half a minute. It
is not in `run_all.sh` for that reason. On a wired board that suite reports SKIPPED and passes.

The parts that cannot be arranged over the air are tested on the host instead, in
`kvasir_devices/test/net/`: `test_cyw43_scan.cpp` throws malformed beacons at the escan parser
under ASan and UBSan, and `test_http_text.cpp` covers the request parser, the form decoder and
the escaper, including an SSID shaped to break out of an attribute.
