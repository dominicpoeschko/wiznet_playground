# Deferred work

Things that are understood and worth doing, parked so they are not lost. Each
entry says what the evidence is, so none of them has to be re-derived.

## 000021. 2026-11-26: transfer checks that can see a lost block, the two mechanisms on, the application as a Linux process - and what the board runs found

Four changes, each with a short run on the boards (W5500 board on the EDU: `dual_`; Pico 2 W on Base Black: `t1s_`,
`ch390_`, `wifi_`; sanitize images, every suite, `devcheck.sh`). No soak: that comes last, with nothing else running.

**1. The download check agreed with the device by an accident of buffer layout, and could not see a lost block.**
`TcpSourceService` started its table again at every refill of the send queue and the table repeated every 256
octets; `net_test.py` checked one periodic stream. The two agree only while every refill is a multiple of the
period (arena blocks of 2048: always), and a run of 256 * k octets missing, doubled or swapped reads the same.
Now: one table of 2039 octets (a prime) from `scripts/checked_stream.py`, the position kept per connection in the
service, echo and upload send the same stream by position, `frag-single` / `frag-interleave` compare content, and a
new case `download-4` (four downloads at once: nothing else tells a position per connection from one for all). The
suite `test` has 24 cases. Proof of each piece (mutants of the service, of the stream module, a reassembly that
swaps words): kvasir_work plans/net_host/source_pattern.

- Boards: ALL GREEN on all four images. `download-4`: 17.3 (W5500), 6.8 (T1S), 12.7 (CH390), 12.3 Mbit/s (radio).
- Cost (release images): flash +216 .. +672 B, of it 152 .. 600 B code that runs from SRAM; the T1S image's main
  stack bound 26112 -> 26232 B.
- The new service costs no download speed: same build with the old and the new service on the W5500 board
  (sanitize, 4 runs of 4 s): download 17.48 -> 17.55 nocopy, 13.64 -> 13.96 copy. Echo read 3-4 % higher with the
  new one although nothing of echo changed: that is this board's build-to-build placement, as ever.

**2. `features.lossProbe` and `neighborReachability` are on in all four traits** (dominic). The tail loss probe
with loss detection by time (RFC 8985), and neighbour unreachability detection (RFC 4861 section 7.3).
(2026-12-13: `neighborReachability` is the library's default since; the four lines are out of the traits, nothing else
changed.)

| image | flash | static RAM | of the RAM, the probe's state |
|---|---:|---:|---:|
| `dual_release` | +3,024 B (+2.0 %) | +2,536 B | 640 B (20 connections x 32) |
| `t1s_release` | +2,964 B (+1.9 %) | +2,468 B | 640 B |
| `ch390_release` | +2,972 B (+2.0 %) | +2,524 B | 640 B |
| `wifi_release` | +3,128 B (+0.8 %) | +2,520 B | 512 B (16 connections) |

The rest of the RAM is code that runs from SRAM. `footprint()`: wired 158472 -> 159112, CH390 158392 -> 159032,
T1S 124264 -> 124904, radio 229304 -> 229816 - **the radio's `ramBudget` was 72 B from its 224 KiB before this and
went to 228 KiB** (ApplicationConfig.hpp says so at the number).

- Throughput, W5500 board, `dual_release_log`, off -> on, median of 4 runs of 4 s (bands do not overlap):
  download 34.69 -> 34.24 nocopy (-1.3 %), 30.18 -> 29.52 copy (-2.2 %); echo 19.60 -> 19.19 / 19.48 -> 19.10
  (-2 %); upload 38.02 -> 38.10 / 37.40 -> 37.62 (nothing). In the sanitize image the same switch reads about
  -6 % on download (17.5 against 18.6): the checks weigh on the added code.
- Boards: ALL GREEN on `dual_`, `t1s_`, `ch390_`; the radio image failed three DNS cases - see 4.
- Not looked into: today's sanitize images are about 5 % slower in download and echo than the images of
  2026-11-25 even with both switches off (W5500: 18.6 against a median of 19.65 over 82 soak cycles). A release
  baseline from that day does not exist; the library changed in thirty places in between.

**3. The application as a Linux process: `host/`, `scripts/hostcheck.sh`** (`just hostcheck`). `netMain` and what
belongs to it moved, as text, from `main.cpp` into `src/NetMain.hpp`; the head of `main.cpp` - what the
application stands on - into `src/rp2350/Platform.hpp`; the wired board's traits into `src/NetTraitsWired.hpp`.
NetMain.hpp includes `<Platform.hpp>`, and each build has exactly one on its include path: `src/rp2350` here,
`host/` for the Linux build, which is NetMain.hpp on kvasir_devices' link over a file descriptor with the same
traits, ASan and UBSan. docs/TESTING.md, "Without a board".

- The firmware did not change: 24 images, the same section sizes before and after, flash total 5,574,944 B both
  times, `netMain` the same size in each (`healthTurn` is an `inline` function of the platform header now, same
  size). `just build-all`: all twenty-four targets warning-free. `scripts/clangd_check.py --show src/NetMain.hpp`:
  0 diagnostics - the header stands alone.
- `hostcheck.sh`: `test` 24/24, `limits` 3/3, `robustness` 12/12, `ipv6` 9/9, `scenarios` 20/20, `dhcp` 12/12,
  `raw` 23/23 - one process for all of them, no sanitizer report, 7 minutes. Seen failing: one position for every
  connection in the source service -> `download-4` fails, exit 1.
- Not in its list, reasons in the script: `services`, `faults`, `slaac`. To do: `tools/slook_query` built by
  `host/` and a namespace without Internet cases for `services`; the stack's own fault kinds for `faults`; a
  namespace without dnsmasq's router advertisement for `slaac`.
- No undo script: taking it out again means putting NetMain.hpp's and Platform.hpp's text back into main.cpp.

**4. Found by the radio's run: a DNS server named by hand was dropped one pass later.** `services dns <ip>
<port>` answered "dns server set" and the resolver went on asking the lease's server (`dns/question`: "our server
was never asked"). kvasir_devices' HostServices looks at the network's servers on every pass since 2026-11-25 (an
IPv6 resolver from a router advertisement, a second server) and put the lease's back wherever it was another
host than the one named. On the lab networks the lease's server IS this PC, only the port differs, and the
comparison is by address - so the three wired images passed, and so would the Linux process. Fixed in the library
(a named server is the one asked, and the only one, until `followNetworkDnsServers()`); here `services dns auto`
hands the choice back, and the suite restores with it. `wifi_sanitize`, `dual_sanitize`: `services` 37/37.

**5. Two changes in the stack's loss recovery (kvasir_devices), with `features.lossProbe` on here.** A recovery
begun by time (after one duplicate acknowledgement) was begun again by its third duplicate - every hole sent a
second time; fixed. And a retransmission that is lost in its turn is sent again when data sent after it is
reported held (RFC 8985 figure 1), instead of waiting for the retransmission timer - for the hole at SND.UNA
only. Cost: 24 B a connection, release images flash +648 .. +992 B, static RAM +580 .. +900 B (`footprint()`
wired 159592, radio 230200 of 233472). Worth, at this board's window: the simulation's 5 % loss cell goes from 45
to 44 timeouts over 30 seeds - nearly nothing; whether the second one stays is open.

- T1S, `t1s_release_log`, mechanisms off -> on, 4 runs of 4 s: download 8.76 -> 8.76, echo 4.53 -> 4.53, upload
  9.50 -> 9.44 Mbit/s (bands overlap): on this segment they cost nothing.
- T1S `mixed` (the open finding of the soak) in a loop of twelve: 11 passed, the twelfth had a reset of the board
  inside (below).
- The final state, sanitize, every suite, all four images: every suite green but for one case an image, each
  with a reset of the board inside its run - `dual_` `scenarios/slow-reader`, `t1s_` and `wifi_`
  `scenarios/idle-resume`, `ch390_` `portal` ("the admin port did not answer" where it says SKIP on this
  build). `scenarios` alone on `dual_` and `t1s_`: 20/20, no reset.

**6. (2026-11-27) A soak is judged by a script: `scripts/soak_judge.py <soak directory>`.** It reads the runs, the
device log and the printer's log of the soak's own span - by the time of each line - and gives PASS, FAIL or
INCONCLUSIVE: every boot by its reset cause (a suite's, the firmware's own, or from outside through the reset
line), every failed run with what lay inside it (a reset from outside makes it void), the reports in the device
log, whether the printer kept the image. Written because the first script of the night counted reset lines by
the time of the FILE and reported ten resets for a soak that had none. `--self-test` runs in the host checks;
13 of 13 mutants are noticed. On the 4 h soak of the W5500 board: FAIL, one failed run stands (item 8).

**7. `hostcheck.sh` runs ten suites, not seven.** `services`, `faults` and `slaac` were left out with reasons; the
reasons are gone: the namespace's dnsmasq answers the name the application looks up at start and
`scripts/host_time_server.py` answers SNTP there (`dns/boot-lookup`, `sntp/sample`); five kinds of `faults` are
W5500 driver counters and named in `ALLOWED_SKIPS`, the six of the stack run; `slaac` runs in a namespace where
nobody else advertises a prefix. 155 cases, 17 minutes. Found on the way: `net_slaac_ra.py` compared address
TEXT (the device writes every group out, `inet_ntop` shortens two zero groups - a spelling the Linux program's
hardware address produces and no board's has), fixed; and `services dns auto` (below).
- `services dns auto` gives the choice of resolver back to the network (`HostServices::followNetworkDnsServers`):
  the suite ends with it, where it used to name the router by hand - which, with item 4's fix, now sticks.

**8. A ping that goes unanswered says whose it was.** The one failed run of the W5500 board's 4 h soak was
`ping/copy`, 1 of 20 small pings without an answer; the device had counted every request, and nothing said
whether it answered. The stack now counts `icmp_echo_replies` and `icmp_echo_replies_unsent` (and the `icmpv6_`
pair); `scripts/echo_blame.py` reads them around a ping run and the case's line says "never reached the stack",
"left unanswered" or "handed to its link, lost behind it". Self-test, 7 of 7 mutants.

**9. A UDP echo is compared with what was sent.** `udp-echo` counted echoes; `net_ipv6.py` compared, but one octet
repeated. Both send a cut of the checked stream that begins elsewhere for every datagram and compare the echo
with the datagram of its number. Tried on the Linux program with an echo service that swaps two octets: "7288
DAMAGED", exit 1 - the suite had been green on it. UDP upload and download still only count.

**10. The stack's `pipe` follows RFC 6675, and clang-tidy is at zero again.** A hole with more than two segments'
worth held above it counts as lost, not as in the network; what lies above every reported block is no hole; a
lost tail gets one rescue retransmission a recovery (kvasir_devices `docs/Net/Tcp.md`). Simulation, 100 seeds,
roomy windows: 1 % loss 162 -> 147 timeouts, 5 % 7661 -> 7367; at this board's 4 KiB window nothing moves.
clang-tidy over what changed: 1 finding here (`netMain` stood in an unnamed namespace of a header; taken out,
images move by inlining), 92 in kvasir_devices (85 in tests), none left, no NOLINT. Release images against the
evening of 2026-11-26: `dual_` +556 B, `t1s_` +1,044, `ch390_` +656, `wifi_` +332; all twenty-four targets
warning-free.

**11. The four soaks of 25 minutes, and three defects of the harness they found.** One board at a time, nothing
else on the PC, `soak_judge.py` after each. `dual_sanitize` and `t1s_sanitize`: PASS, 2 cycles, 25 of 25 runs, 4
planned boots, none from outside. `ch390_sanitize` and `wifi_sanitize`: FAIL - and of what failed them, this was
the harness's:

- **The reply reader took the letters `end` for the sentinel** (`devlib._read_reply`: "the union of every
  termination test the eight copies used", `endswith(b"end")` after a strip among them). A reply arrives in
  segments; with the five counters of this entry the table had grown until `net.udp_send_refused` lay on the
  second segment's boundary, a read ended after `net.udp_send`, and `services/diag-metrics` said "DRIFTED: http
  has 157, admin has 105" - once in sixteen runs of that night, on whichever board the digits fell that way. The
  test is now "the last LINE is `end`" (`devlib.reply_complete`, used by `net_metrics.py` too), with a
  self-test of segments cut at such places.
- **`soak.py` counted a suite that cannot run whole on an image as a failed run.** Exit status 3 is "skipped"
  to `run_all.sh` and was `rc != 0` to the soak: on the radio's build `dhcp`, `faults` and `slaac` failed every
  cycle by construction (no DHCP server control, no `drv.stage_drops`) - its first soak could not pass. Now a
  column of its own; a suite or case skipped in SOME runs only still fails the soak.
- **A trend from two samples, and a counter counted twice.** "Throughput fell over the run" compared one cycle's
  number with the other's (a radio link: -15 % is weather); six samples from now on. And a malfunction counter
  that `mixed` had moved was listed again, negative, under the next `services` (its reboot set it back).

What is left after that, and is the device's or the bench's:

- **`ch390_`: `drv.rx_pointer_resets` +2 in each `mixed` run.** Not new - the soak of 2026-11-24 had it in 50 of
  95 cycles (48 of them in `mixed`), and entry 000019 describes it (after a receive overflow the chip's write
  address lies below the ring; the driver's pointer reset recovers it). The judge now fails a soak for it, as
  `soak.py` always did. **Closed 2026-11-27 (item 15 below): two causes, both handled in the driver
  (`drv.rx_reset_repeats`, `drv.rx_ready_stale`); 7 of 7 `net_soak.py` runs with `rx_pointer_resets` 0.**
- **`wifi_`: one failed case a soak, and both in the seconds after the radio ROAMED.** `services/slook/asks`
  "device found nothing" in the first soak, `test/udp-upload/nocopy` "sent 0 pkts" in the second. The home WLAN
  is a mesh of five nodes; the chip changes node about every five minutes (its events 32, 87, 88, 9, 1, 125 in
  one burst, which the driver does not handle and only traces - 12 times in the hour, never a `link down`).
  After four of the twelve the board sent nothing for 10.6, 18.7, 22.5 and 23.8 s (`frames_sent`,
  `drv.tx_drops` and `udp_send_refused` all stand still while `frames_received` goes on with broadcasts; after
  the other eight 0.3 .. 4.3 s), and once it had been silent for 11 s before the roam as well. Both failed
  cases lie in such a gap. Shown for one of them: the gap ended with a frame of the board's own (a DHCPv6
  solicit), and the `STAT` request that had waited 22 s was answered 0.6 s after it - as if the mesh went on
  forwarding to the old node until it heard the station from the new one. For the other three the log does not
  say what the first frame was, so that reading is not proven. The station announces itself after a roam since
  the same day (item 12). "About every five minutes" was the soak's rhythm, not the chip's: a suite reboots the
  board, and a roam follows a boot (item 13) - a station left where it is does not roam. "Multicast is lossy
  through the home router" (2026-11-24) may have been this.

**The two reruns (08:03 - 09:11), with the corrected harness.** `ch390_sanitize`: 25 of 25 runs, no failed run;
FAIL for `drv.rx_pointer_resets` alone (+2 `mixed`, +1 `scenarios`, +3 `mixed`). `wifi_sanitize`: 19 of 25 runs
passed, 5 could not run whole on the image (counted apart now), 1 failed: `udp-upload/nocopy`, above. That case
printed "sent 0 pkts, device got 0 pkts, 0.00 Mbit/s RX, loss 0.0%": the send window ran from before the `STAT`
handshake, five unanswered tries used it up and the baseline defaulted to zero. It now says "the device did not
answer STAT before the upload (10 s)" and the window begins after the answer (tried on the Linux program with
a sink that never answers).

**12. The radio's roams are supported (dominic, 2026-11-27: "Roam needs to be fully supported").** The chip
keeps roaming by itself; the driver follows it (kvasir_devices `drivers/Cyw43/Cyw43Roam.hpp`, `docs/Net/Cyw43.md`
"Roaming"). From the chip's events 32 (a roam begins), 9 (reassociated, or not), 125 (the new access point) and
the key exchange it knows when the station stands on another access point, and then the stack is told
(`NetStack::attachmentChanged`): an ARP announcement, an unsolicited neighbour advertisement for every address,
the multicast reports again, the DHCP lease asked for at once, a router solicitation - and the announcement once
more 2 s later. Counted: `drv.roams`, `drv.roam_failures`, `net.attachment_changes`. Host tests
`test_cyw43_roam` and `test_attachment_change` (30 mutants killed), example test_examples `76_wifi_roam`, the
bench tool `scripts/roam_probe.py` (docs/TESTING.md "Roaming"; self-test in `run_host_checks.sh`, 35 mutants).
`wifi_release` +1,488 B flash, +536 B RAM for it; the wired release images +84 .. +108 B.

**13. Two defects that turned a roam under load into a lost station - found by accident, fixed.** A probe run
that was to take 20 minutes hung on a bug of its own (below) and flooded the board every 45 s for four hours.
In that time the station was given up for the access point twice (`provision: no network joined - starting the
access point`), after `cyw43: connection lost - rejoining` with NO event logged before it:

- *An ICV error event ended the association, silently.* `Event::icvError` set the rejoin flag and logged
  nothing - the one path to "connection lost" without a line. The Pico SDK's driver does it (there the rejoin
  only sets the SSID again and stays up); Infineon's own host driver passes the event over. The chip sends it
  around its own roam, and the join the driver then started fought the chip's: `setSsid` refused, `auth
  rejected (status 4)`, the chip's roam events arriving in the middle of the join, three failed joins in 30 s,
  the fallback. Now the event is counted (`drv.integrity_errors`) and logged, and the association stands; a
  station whose keys are really gone hears nothing and the silent-link watch restarts the chip.
- *A rejoin that worked was thrown away.* The chip ends the old association when it is given the SSID and
  reports that 10 ms after the join began; the loss flag stood through the join and ended the new association
  in the pass that completed it (`associated` and `connection lost - rejoining` at one timestamp). The second
  join then failed three times. The same double join is in every device check: the `portal` suite's move to
  another network. Now the join's own link-up event clears a loss recorded before it.

Neither can be tested on the host (the driver's harness models the chip up to its firmware download, not its
events). `wifi_release` +228 B flash, +88 B RAM for both. On the board, 2026-11-27 15:19 - 16:11, `wifi_sanitize`:

| run | what it showed |
|---|---|
| `devcheck.sh wifi_sanitize --skip-host` | ALL GREEN; boots: 1 by the flash, 5 asked for, none from outside |
| ... the stale loss | `portal: joining "pico-dhcp-test"` is followed by ONE `associated` (before: `associated` and `connection lost - rejoining` at one timestamp and a second join) |
| ... two roams | `roam begins` -> `roamed to [..] - announcing` 40 and 50 ms later -> `net: attachment_changes = 1` |
| soak, 25 min, `soak_judge.py` | PASS: 25 suite runs, 2 cycles clean, 4 planned boots, none from outside, no report (the two radio soaks of the morning each failed one case in a roam gap) |
| ... `roam_probe.py --no-counters` beside it | 6 roams; the outages near them 0, 0 (a reboot's 9.2 s), 1.1, 4.2, 6.1 and 7.2 s - each inside `faults` (its injected drops, at the same second of both cycles) or a throughput case (the board sending thousands of frames), the 7.2 s begun 20 s BEFORE its roam. None of the 10 - 24 s of the morning. The probe's own verdict is FAIL at its 5 s limit: beside a soak it cannot tell the suites' doing from the roam's |
| test_examples `76_wifi_roam_release_log` | two boots, each one roam 18 s after the association: `roam begins`, `reassociated with`, `roamed to .. - announcing` 44 ms after the begin, `dhcp: renewing`, `dhcp: bound` 140 ms later |

Not shown: an ICV error event did not come in these runs, so "counted, logged, the association stands" has
been compiled and not seen. And there is no before/after of one method - the "before" image met no roam while
the corrected probe watched it (8 boots).
Since 2026-11-28 both rules have a host test: kvasir_devices `test/net/test_cyw43_events.cpp` hands the driver's
event handler the chip's events one by one (72 checks, 29 of 29 mutants), through one `friend` line at the end
of the driver's class. That line changed no image: the four radio images compare identical section by section
but for 26 or 27 bytes of build time and build id (`.vectors`, `.text`, `.data`; a control against another
image differs). The event still has not been seen on the board.

**14. A station that has been on its network does not fall back from it** (dominic, 2026-11-27 by dialog: "Stay
a station once joined"). `ProvisionFallback` made an access point of any station without link for 30 s, also one
that had been on its network for hours, and a working access point is never left: that is where both lost
stations of item 13 ended, 9 and 13 minutes with the network itself fine, and where a router that reboots would
leave every board. Now it remembers the name of the network the station joined (by value) and, when the grace
runs out on that network, keeps the station trying - for as long as it takes. The access point is for a station
that has not joined the network it is asked to join since boot: somewhere new, a wrong passphrase, a network
given over the portal that is not there (so the `ap` and `portal` suites stand as they were). `provision` reports
`joined_this_network` and `kept_station`. Given up, and said in docs/WifiPortal.md: a passphrase changed at the
router - the board retries until it is power-cycled, then it has never joined and the portal comes.

| run on the Pico 2 W, `wifi_sanitize` | result |
|---|---|
| `devcheck.sh --only portal,switch,ap,dhcp-client` | ALL GREEN: portal 40 of 40, switch, ap 26 of 26 (`fallback-raises-ap` from a network never joined: still fires), dhcp-client 18 of 18 |
| ... the new case, `dhcp-client` | the suite's access point is taken away for the grace + 20 s: `gone-network-raises-no-access-point` (50 s of scanning), `gone-network-rejoined-by-itself`, `gone-network-kept-the-station` (`fallback_triggered=0 kept_station=1`) |
| the same with the rule switched off in the firmware | 15 of 18: the board's access point came on the air, it did not come back by itself; the suite's recovery fetched it. The case sees the defect |
| all twenty-four targets | warning-free; `wifi_release` -180 B flash (the inlining moved), `wifi_release_log` +180 B |

**clang-tidy had never looked at the radio's unit.** `just tidy` takes, of the commands that compile one source,
the debug one with the fewest defines - for `src/main.cpp` a wired target. What only a radio build instantiates
(this fallback's station branch, the portal, the driver's glue) was outside "at zero". Run on the four link
targets by name (`just tidy --variant wifi_debug --only 'wiznet_playground/src/main.cpp'`, and `t1s_debug`,
`ch390_debug`, `dual_debug`): clean.

**15. The CH390's `rx_pointer_resets` under load: two things the part does, neither of them a lost ring**
(2026-11-27; open since entry 000019, a failed soak since the judge counts malfunction counters). The counter
had three causes behind it, and the log line's own fields told them apart: the fault suite's injection
(expected), and two more.

- **The reset of the receive addresses met a frame that was still arriving.** After an overflow the driver
  switches reception off, resets the addresses (MPTRCR.RST_RX), waits 1 ms and switches reception on - WCH's own
  sequence. Reception off does not stop a frame that has begun, and the reset then leaves the chip's write
  address not at 0C00h but at the number of that frame's octets that came after it, counted from 0000h (0x016f ..
  0x0432 seen): below the ring, in the transmit area. With reception on, the status said "a record waits" (the two
  addresses differ), the driver read what an earlier pass had left at the ring's start as a record and handed it
  to the stack, found nothing parseable behind it (always "read address 0x11f2", one full record on), and reset
  again. In one of five cases a received frame had been stored from the wrong address meanwhile - in the transmit
  memory. So "the driver's reset recovers it, counted" (000019) was true and not the whole of it.
  Now the write address is read back after the pause and the reset issued again with reception still off
  (`drv.rx_reset_repeats`, a debug line); four repeats that fail re-initialise the chip.
- **The status bit stays set over an empty ring** where traffic stops: read address, write address and the
  driver's own account at one place, 00h under it, "a record waits" for 64 turns (25 ms). Nothing is stored, so
  nothing is lost; it was counted as a ring thrown away. Now `drv.rx_ready_stale`, no malfunction; the addresses
  are still reset, since that ended the state each time it was seen (3 times).

How it was found: a temporary probe in the recovery (two reads of the write address, one line) and `net_soak.py`
after a commanded reboot, five times - five events, each behind a probe line and none without one. The model of
the chip in the host tests does both now.

| | |
|---|---|
| before, 5 x (reboot, `net_soak.py --seconds 120`) | 5 unparseable rings, each after a reset that left the write address below the ring |
| the fix for the first, the same 5 runs | 5 resets repeated, 0 unparseable rings after them (31 overflows); 1 reset of the second kind, named by the new line |
| final image, `devcheck.sh ch390_sanitize --skip-host` | ALL GREEN, 19 min, no reset from outside; the one `rx_pointer_resets` is the fault suite's |
| final image, 7 x (reboot, `net_soak.py`) | `rx_reset_repeats` 5, `rx_ready_stale` 1, `rx_pointer_resets` 0; 7 x PASS |
| host | `test_ch390_raw` 483 checks (7 new tests), 17 of 17 mutants (kvasir_devices `test/net/mutants/test_ch390_raw.py`); `fuzz_ch390` with the new chip state, 31 047 runs, nothing; clang 107 / 107, gcc 90 / 90; clang-tidy clean (`--variant ch390_debug` too) |
| all twenty-four targets | warning-free; `ch390_release` +620 B flash, +100 B RAM; no other image changed |

Not shown: a soak of the image (25 min, on dominic's go); the re-initialisation after four failed repeats on the
board (host test only - the part never needed a second repeat); what ends the stuck status bit by itself, if
anything does.

**16. The radio after a reset it did not announce: associated, and no broadcast for a minute** (2026-11-28;
found because the closing soak's device check failed - `mdns/conflict-cleared-by-reboot` waits 120 s for the
board, and the board had no address 17 minutes later).

- **What the board was in.** Associated and keyed (`auth did not complete (status 2 ..) - the chip tries again`
  just before), ping to its IPv6 link-local address 30 of 30, the admin port answering there - and `dhcp:
  discover` every 64 s with no reply. Of 300 UDP broadcasts from the PC at most 3 arrived; after a new join 300
  of 300. A client without an address asks for its replies by broadcast, so no OFFER can arrive. The firmware
  had nothing that noticed: frames come in, the silent-link check is content.
- **What sets it off.** A station that resets without telling its access point - `reboot` did (the ROM reboot
  400 ms after the reply), and a flash, a watchdog or a power cut does. The access point still holds the
  association when the station is back 4 s later; its first authentication goes unanswered, and the
  association made on top of the old one gets no broadcast. Six commanded reboots of six: back after 65, 66,
  65, 37, 66, 66 s. With the station leaving first, six of six: 6 s, no authentication repeated, the lease on
  the first DISCOVER. Boots after the board had been away from the network for minutes were clean too.
  Before this day the same resets cost a second DISCOVER in 19 of 118 boots (the saved device logs) and a
  roam some minutes later; what the access points do with a stale association is theirs and changes. It was
  so from 06:08 to 07:34 - 16 resets of 16, and two returns from another network inside the radio suites - and at
  08:00 no longer: four resets through the probe (test_examples `76_wifi_roam`), the lease at once each
  time. The two kinds of reboot were compared inside that time, back to back (07:04 - 07:24: six without
  leaving, six leaving, five without).
- **`reboot` leaves the network first** (`RebootCommand`, 150 ms before the reset, through `Eth::disconnect`
  where the link driver has one - the radio's disassociation; the reply is out by then).
- **A reset that could not say so recovers by itself** (kvasir_devices): the DHCP client says when it has asked
  for 30 s and nobody answered, the radio driver joins again (`drv.dhcp_silence_rejoins`, `cyw43: associated
  and no DHCP reply - joining again`), and the client asks 50 ms after every association that completes,
  instead of at the end of a backoff of up to 64 s. On this network the new association is without broadcast
  too until about a minute after the reset - the access point's own clock, it seems: leaving the old
  association with a disassociation before joining again made no difference (65, 39, 67, 69, 66 s against 65,
  66, 65, 37, 66, 66 s) and is not in. The association of the first join never got broadcast by itself (17
  min watched); the one made at 34 s does.

| | |
|---|---|
| before, the image of the failed check | no address for 17 min, until a join was forced through the printer |
| abrupt reset (a flash, or the old `reboot`), with the fix, 9 boots | rejoin at 34.1 s every time; lease at 36 s (2 boots) or 63 - 65 s (7 boots) |
| `reboot` that leaves first, 6 boots | lease at 4.8 s, back for the suite after 6 s |
| `dhcp-client`, new cases `silent-server-*` | the suite's server silent, the lease taken (`fault dhcp_expire 1`): DISCOVER at 0, 3.0, 11.6, 27.3 s, the join, then 30.9, 34.7, 42.5 s; `drv.dhcp_silence_rejoins` +1; 23 of 23 |
| host (kvasir_devices) | `test_dhcp_client` 138 checks (10 new tests), 29 of 29 mutants; clang 108 / 108, gcc 91 / 91 |
| the application as a Linux process | `hostcheck.sh --quick --only services,test`: 37 / 37 and 24 / 24 (`reboot` there has no link to leave) |
| all twenty-four targets | warning-free; wired images +92 .. +348 B flash, the radio's +652 and +1112 B |

Not shown: which access point the board was with and what state the chip's power save was in (the driver has no
query for either); why the association made at 34 s gets its broadcast after a minute and the first one does
not; the driver's reaction in a host test (the chip model ends with the firmware download - it runs in
`dhcp-client` on the board). A WLAN without any DHCP server now costs a station that runs the client a join
every 4 minutes at most (`Traits::dhcpSilence`, 0 switches it off).

**17. The same association behind a lease: a station that keeps its address did not notice either**
(2026-11-28, read out of the device log of the soak that followed item 16 - which passed).

- **What the log had.** The fault suite's `send_ok_lost` stalls the transmit path; after 2 s the driver restarts
  the chip and joins again. That is a station gone without a word too, and the access points answered it the same
  way - but the station keeps its lease through a chip restart, so no DHCP exchange ran and item 16's watch had
  nothing to watch. ARP requests that reached the station per 20 s (the network sends 27), by association:

  | association of the soak's log | came after | first authentication | ARP requests per 20 s |
  |---|---|---|---|
  | 08:22:46 | the flash (item 16's case) | unanswered | 0, 0 - item 16's verdict at 30 s, lease at 36.1 s |
  | 08:23:17 | that verdict's join | answered | 28, 24 |
  | five more | `reboot`, leaving first | answered | 22 .. 32, lease at 4.80 .. 4.83 s |
  | 08:32:00 | chip restart, lease kept | unanswered | 0, 0, 1, 0, 0 - for 102 s |
  | 08:33:46 | chip restart | answered | 22, 30, 27, 28, 28 |
  | 08:47:56 | chip restart, lease kept | unanswered | 4, 4, 17, 21, 26 |

  The 102 s ended by accident: the next fault case (`rx_drop`) drops received frames, with next to none arriving
  the silent-link check restarted the chip, and the case took 34.1 s where it takes 1 to 9 s. The soak's judge
  does not judge counters of a run that injects faults; nothing failed.
- **A station that holds a lease now asks for it on every association** (kvasir_devices,
  `DhcpClient::attached`): the REQUEST of INIT-REBOOT - the address in option 50, no server named, `ciaddr`
  zero, from 0.0.0.0 to everyone - with the address kept in use. With `ciaddr` zero and the BROADCAST flag the
  server answers by broadcast (RFC 2131 section 4.1); a renewal's acknowledgement comes to the address and
  proves nothing. No acknowledgement is item 16's verdict and item 16's join, in the same doubled windows. The
  driver did not change; `reboot`, `RebootCommand` and the suites of item 16 are as they were.

| | |
|---|---|
| the home network's server | acknowledges the request, to every station (capture on the PC's LAN port: 9 requests, 9 ACKs to ff:ff:ff:ff:ff:ff) |
| 9 chip restarts on the home network, 10:54 - 11:07 | the question 50 .. 54 ms after `associated`, `dhcp: bound` 57 .. 122 ms after it; once the first ACK did not arrive and the repetition 4.0 s on was acknowledged; no join (all nine associations had their broadcast, seven of them after an unanswered authentication) |
| `dhcp-client`, new cases `held-lease-*` (the suite's server, an hour's lease) | acknowledged: one question, no join. Silent: asked at 0, 4.0, 12.0, 28.0 s, the join, then 30.9, 34.9, 42.9 s; the address in use 15 s in; `drv.dhcp_silence_rejoins` +1 and no second join once the server answers; 33 of 33 |
| the same suite on an image that does not ask (the line taken out, identity proven) | 28 of 33: `held-lease-is-asked-for`, `-acknowledged-once`, `-unanswered-is-repeated`, `-unanswered-joins-again`, `-joined-again-once` fail |
| `devcheck.sh wifi_sanitize --skip-host`, every suite | ALL GREEN in 24 min, no UB report |
| host (kvasir_devices) | `test_dhcp_client` 178 checks (6 new tests), 47 of 47 mutants; clang 179 / 179, gcc 162 / 162; clang-tidy clean |
| here | all twenty-four targets warning-free (the wired release, release_log and sanitize images +264 .. +544 B flash, the radio's release and release_log +392 and +684 B); host checks with the coverage floors; `hostcheck.sh --quick --only services,test` 37 / 37 and 24 / 24 |

Not shown: the join for want of an acknowledgement on the real fault - the access points were answering again
when the image was ready (nine restarts, nine hearing associations); it runs against the suite's silent server.
A roam asks as before, with a renewal (`attachmentChanged`): whether an association made by a roam can be
without broadcast was not seen and is not watched. A lease whose T1 is nearer than 30 s is not watched (T1 ends
the question). A station with a static address has no question to ask. Where the address server is down while
the network stands, a station that was associated anew joins again every 4 minutes at most until the server
answers - about a second without the link each time, addresses kept.

**What resets the boards under test: the probe's library.** `Reset cause: runLow` in the device log, the printer
only logs `caught JLINK_ReadMemHW: 1` and connects again - SEGGER's library pulls nRESET when a read fails
(kvasir_work notebook, kvasir-bench/usb-faults.md, known since 2026-09-20). Since about 15:25 on this day it
happens several times an hour, on both probes within seconds, under load and with everything idle (the W5500
board: 10 in 70 idle minutes); the 24 h soak of 2026-11-24 had none. Why the reads fail is open - a bench matter
(the EDU probe also leaves the USB bus by itself, 13 times this day). Before a failed run is read: `grep -a
'Reset cause:' build/rtt_log/<target>/*.rttlog`.

**The two soaks that ran from 2026-11-25 are void** (dual 20 h 46 min, 978 of 981 suite runs; T1S 20 h 19 min,
1002 of 1009): the images they ran were rebuilt in `build/` under their printers, thirty times - no device log
after the first half hour, and the printers reset the boards through the reset line. 7 of the 10 failed runs have
such an event inside. One that has not is open: T1S `mixed`, "TCP throughput collapsed over the run" (11.2 -> 2.7
MB a third), once in 84 cycles - to be chased with `mixed` in a loop. A soak's target is not built while it runs.
**That one closed 2026-12-02:** a limit cycle of the stack's out-of-order table (8 blocks, smaller than one window: data
already reported held was evicted), not the wire. With the receiver's two fixes (reported SACK blocks kept, drained when
there is room) `mixed` on `t1s_sanitize` passed 12 of 12 at 46.8-49.8 MB a run (a collapse read 2.7 MB; 1 in 10 the day
before). kvasir_work `plans/net_test_strategy/BOARD_RUNS.md` step 2, notebook kvasir-net/soak.md.

## 000020. 2026-11-24: the health-gated watchdog and the stack's silent-link watch - run on both boards: every image escalates as designed, two driver bugs and a suite bug found on the way

kvasir_devices (plans/net_into_devices S6/S7 in kvasir_work): the stack asks the neighbour it heard from last when
frames have gone out for 30 s with nothing in, and unanswered three times has the driver restart its chip
(`net.link_silence_probes`, `net.link_silent_restarts`; Net/LinkSilence.hpp); `Node::poll()`'s tick says `live`
except while such a verdict stands. Here: `src/NetHealth.hpp` - every network image has a Health supervisor
(`Health` in main.cpp, hand form) and the RP2350 watchdog gated on it, 10 s; check `net.link` (5 min) beats on
`tick.live`, the dual build's `net.loop` (2 s, judged on core 0) on every core 1 pass. The SDK's gated-feed default
(plans/README.md decision 07) is unchanged: this firmware wires it itself.

To run with a board (none was handed over):

- an idle link: no `link_silent_restarts` over an hour, `link_silence_probes` about one per 30 s of our own
  traffic, `health:` lines none;
- the silent link: `fault rx_drop 100000` on a quiet link (the injector drops every received frame) - after ~33 s
  `link_silent_restarts 1` and the driver's "nothing received" line, then 60, 120, 240 s windows; five minutes after
  the first, `health: check 'net.link' silent ...: watchdog reset follows` and the next boot's starvation line;
- the dual build: core 1 held (a debugger halt of core 1 alone, or `silentMs_` of the supervisor poked as
  kvasir-sdk health.md says) - `net.loop` starves in 2 s;
- every image boots and runs devcheck green with the watchdog armed (a pass longer than 10 s would bite: the radio's
  ioctl timeouts are the candidate), and a flash through the printer still works with it armed.

**Run on the boards, 2026-11-24** (sanitize images; W5500 board on the EDU: wired and `dual_`; Pico 2 W on Base
Black: `ch390_`, `t1s_`, `wifi_`; `usb_tty_` has no network stack). Scripts of the run: the session's scratchpad
(`silent_link.sh`, `rtt_scan.py`, `dual_loop.sh`), the steps by hand below.

| image | devcheck battery | idle (no test traffic) | silent link: restarts after the arm | starved, then reset | next boot |
|---|---|---|---|---|---|
| wired | 22/23 (raw `keepalive-reclaim`: the suite, fixed below); re-run ALL GREEN | **60 min**: probes 28, restarts 0, no warn line | +29 s, then +88, +125 s | 300.0 s after the 1st, reset +11.2 s | names `net.link`, admin up in 7 s |
| dual | ALL GREEN | 10 min: probes 7, restarts 0 | +29 s, +69, +124.5 s | 300.0 s, +11.1 s | names `net.link`, up in 6 s |
| ch390 | ALL GREEN | 10 min: probes 4 | +28 s, +64.6, +124.6 s | 300.0 s, +11.1 s | names `net.link`, up in 6 s |
| t1s | ALL GREEN | 10 min: probes 7 | +29.7 s, +64.0, +124.0 s | 300.0 s, +11.2 s | names `net.link`, up in 1 s |
| wifi (home WLAN) | after the allow list and the net_ap fix: all but one multicast case (below); on the PC's AP all that apply | 10.6 min: probes 0 (the LAN talks all the time), restarts 0 | first image: windows 67/134/67/127 s, starved 8.3 min after the 1st; fixed: +29 s, +66.6, +127 s | 300.0 s, +11.1 s | names `net.link`, up in 7 s |

- Each restart is the driver's own line (`w5500 raw: nothing received - re-initialising`, `ch390: ...`, `tc6:
  nothing received - restarting the chip`, `cyw43: ...`) after three probes 1 s apart; the third window is the
  doubled one (60 -> 120 s), the fourth would have come after the starvation. The crit line is `health: check
  'net.link' silent 300010 ms (allowed 300000 ms): watchdog reset follows`, the next boot's `health: the run before
  this one starved check 'net.link' (#0): silent 300010 ms ...` and `boot guard: failure, 1 failed run(s) in a row
  (last: health check starved), limit 3`. `fault` reads `none` after it: the link works again with no hand on it.
  `kvasir_bench.py ub`: 0 on every image after every test.
- **The radio's escalation took 8.3 minutes**: `rx_drop` was asked only in `pumpRx`; data frames met inside a
  blocking ioctl wait (`Ll::dispatch` -> `onData`, every rejoin after a restart) reached the stack, ended the
  verdict, `tick.live` went true and net.link beat again. Fixed in kvasir_devices `Cyw43Raw::onData` (test below);
  re-run: 300.0 s like the wired drivers.
- **dual `net.loop`**: poking `silentMs_[1]` does NOT starve it - core 1 beats every pass and a beat sets it back to
  0 at the next service (100000 written, read back 0, no starvation in 15 s; kvasir-sdk health.md corrected).
  Stopping core 1 does: PSM FRCE_OFF.PROC1 through the set alias (`kvasir_bench.py poke ... 0x4001a004
  0x01000000`, RP2350 datasheet 7.4.4), released through the clear alias 1 s later (core 1 back in the ROM's pen,
  never relaunched): `check 'net.loop' silent 2020 ms (allowed 2000 ms)`, the watchdog 11.55 s later, the next boot
  names `net.loop` (#1) and core 1 runs again. Left HELD across the reboot, core 0 locked up in the boot ROM - twice
  - and only `reset --line` brought it back (kvasir-chip-rp watchdog-reset-cause.md): the method's, not the
  firmware's. A debugger halt of core 1 alone is not possible through the printer (it is attached to core 0).
- **No pass near 10 s**: the telemetry line every 500 ms never came later than 0.521 s in any battery, idle window or
  silent-link run (a single-core pass of N s is an N s gap there; `worstMs_` cannot see it - it read 0 - because
  the loop that beats also serves). The radio's ioctl timeouts did not happen in these runs.
- **A flash through the printer with the watchdog armed**: wired and ch390 (same image), t1s over the running ch390
  image, wifi over t1s, dual (a rebuilt image) - each `flashed ... through the printer in 0.6-2.6 s`, the next boot
  `coreReset`, no watchdog reset after it.
- **The wifi battery**, at first blocked: on the home WLAN the admin port refused the bench host (192.168.1.0/24 is
  not in the default `WIZNET_ADMIN_ALLOW`, D7). Link-local is admitted (`fe80::8aa2:9eff:fed2:903d%enp0s31f6`): the
  identity was proved by hand and the 000020 tests above were driven that way. In the board's own AP role
  (192.168.42.1) the captive DNS answered 8 of 8 cases (A -> 192.168.42.1, TTL 60, AA, RD copied; AAAA an empty
  NOERROR; UPDATE NOTIMP; a response and class CH unanswered; the longest name 287 B), generate_204 and
  hotspot-detect got a 302 to the portal, and `test,limits,robustness,ipv6,scenarios` passed. `link_silence_probes`
  stayed 0 in the AP role (the watch is off there).
  - **Then (dominic's call, 2026-11-24):** `build/`'s cache adds 192.168.1.0/24, and the radio was also run on the
    PC's AP.
  - **Home WLAN, first run:** 10 suites failed after `ap`. `net_ap.py`'s passphrase default had become
    `$WIZNET_AP_PASSPHRASE`, which nothing set, so it switched the board to its AP, could not join, and left it
    there.
    - Fix: `devlib.build_setting()` takes the environment first, else the build tree's cache (`WIZNET_BUILD_DIR`
      from devcheck). Without a passphrase, `net_ap.py` now skips before switching (checked on the board: skipped,
      role still sta).
  - **Home WLAN, second run:** every suite passes but one multicast case per run (`mdns/conflict-detect` in the
    first run, `slook/answers` in the second). The home router loses multicast from the wired host. `ap` passed
    26/26, `raw` 23/23. `faults`, `dhcp` and `slaac` do not apply off the lab network.
  - **PC's AP** (a scratch tree with `-DWIZNET_WIFI_SSID=kvasir-bench`: a `mode sta` given at run time does not
    survive the suites' reboots): services, portal, switch, ap, test, limits, robustness, scenarios and raw all
    pass, and faults passes 6/7 (one skip). The `rx_drop` case recovered in 41.3 s through the silent-link restart.
    - ipv6 passes 9/9, and slaac 5 of the 5 cases that apply (4 skips), once the profile has `ipv6.method
      link-local` (it was `disabled`; changed for that run, then restored).
    - No UB report, assertion, panic or fault in any boot.
  - **The board's AP role: arp-flood failed 3 of 3; path-mtu passed every time** (its earlier failure was a
    knock-on). The earlier reading "the spoofed replies landed" was wrong: the 200 frames never reached the stack
    (`frames_received` +51 in 32 s, `neighbor_unsolicited_ignored` +0).
    - Through a WiFi station, the forged Ethernet source is the 802.11 transmitter. The board's radio firmware
      answered each frame with a deauthentication (event 5, reason 7: class 3 frame from a non-associated station).
    - A capture on `wlan0` showed the board sending nothing for 16 s, then 34 queued frames at once, about 30 s of
      outage in all. 200 harmless frames with forged source MACs did the same (33 s).
    - The same ARP replies with this host's own source MAC: all 200 reached the stack and were refused, with an
      echo 0.1 s later.
  - **arp-flood's oracle missed a landed spoof on every link.** This host's own unicast ARP re-check of the board
    corrected the poisoned entry inside the 20 s recovery check.
    - Shown with a mutant that took every unbidden MAC change in `NeighborCache::learn`: 40 spoofs taken, the old
      test PASSED.
    - The fix: the board's next reply, a UDP echo right after the flood (one echo just before primes both caches).
      The forgery stays in the ARP payload when this host is a WiFi station.
    - Mutant: FAIL. Restored image: PASS. Also 3/3 on the wired board, 3/3 over the home WLAN and 23/23 for the
      whole raw suite in the AP role.
- Found on the way: `raw/keepalive-reclaim` counted connections by `connect()`, which the listen backlog (S8)
  answers whatever the pool holds ("24 fitted while the ghosts held the pool, 24 afterwards"): it counts a connection
  once it echoes now (0 while held, 20 after; wired and CH390). `device_log.py` read the other board's log when both
  printers ran (`DEVICE_LOG_TARGET`, set by devcheck); after the day's first flash on the EDU the printer devcycle.sh
  started was gone and the verdict would have read nothing - devcheck now fails on a missing printer, and on a
  missing log of any variant that logs.
- Stack (painted, `stack: N of M bytes ever used`; static bound in `build/<t>_stack.txt`): wired 20928 B (23156),
  ch390 20472 (23092), t1s 20560 (23180), wifi **29824** (32060: netMain's own frame is 25 KiB there), dual core 1
  20456 (22792), core 0 688. MIN_STACK_SIZE 32k was 1.07x on the radio image: now 40k (wired, t1s, ch390), 56k
  (wifi), dual CORE1_STACK_SIZE 48k -> 40k (CMakeLists.txt).

## 000019. 2026-11-15: the CH390 backend on the board - the battery is green, three bugs it found on the way, 22-24 Mbit/s at a 31.25 MHz bus

A fourth link backend: a WCH CH390 10/100 Ethernet controller (an Olimex
UEXT-CH390 module, a CH390D) on SPI0, GPIO16-19 (MISO 16, CS 17, SCK 18,
MOSI 19), of the Pico 2 W that also carries the LAN8651. Driver
`kvasir_devices/src/kvasir/Net/drivers/Ch390/` (`kvasir_devices/docs/Net/Ch390Raw.md`); here: the `ch390_`
targets, `USE_CH390`, a board block in `src/HWConfig.hpp`, `Ch390NetTraits` /
`NetCfg` / `Eth` in `src/ApplicationConfig.hpp`. Its own host port and network
(`ch390-lab`, 10.45.0.0/24, `scripts/wired_lab.sh`), so the W5500 board (on the
other port and the other probe) runs beside it.

**State.** `ch390_sanitize` full battery ALL GREEN (services 37, test 22,
limits 5, robustness 12, ipv6 9, scenarios 20, faults 11, dhcp 12, raw 23;
skipped as on every wired board: t1s, portal/ap, dhcp-client, one slaac case).
`ch390_release_log --only test,limits` three times green, below. Chip identity
`0x1c00 0x9151 rev 0x2b`; link up 1.55 s after the software reset; SPI mode 3
with `drv.spi_align_errors` and `drv.spi_overruns` at 0 over every run, at
15.625 MHz at first and at 31.25 MHz since the sweep below.

**The bus rate was the throughput** (dominic: "why only 15 MHz?"). The ceiling
in `HW::SpiCh390Config` stood at 16 MHz - the LAN8651's figure on the same
carrier, taken over unmeasured. Swept on the PL022 (ch390_release_log, the
exact rates a 250 MHz core has), Mbit/s:

| bus | echo | upload | download | udp-upload (loss) | udp-download | |
|---|---|---|---|---|---|---|
| 15.625 MHz | 6.8 | 12.2-13.2 | 12.2 | 13.6 (32 %) | 14.0 | three batteries, within 1 % |
| 25 MHz | 10.0 | 19.4 | 18.1 | 20.0 (0 %) | 21.5 | one run |
| **31.25 MHz** | 11.0-12.3 | 22.6-23.8 | 19.9-21.8 | 20.0 (0 %) | 26.7 | five batteries; the rate now |
| 62.5 MHz | - | - | - | - | - | the identity reads shifted by one bit |

At 62.5 MHz the PL022 samples MISO 8 ns after the edge that changes it, and
the chip's output takes up to 6.5 ns (CH390DS1 9.4.1, T6) before pads and
leads: that rate is the PIO master's, as on the W5500 board, not a wiring
matter. At 25 and 31.25 MHz both ends' checksum counters stay at 0 over a
throughput pass (the device's stack for what is read from the chip, the
host's `nstat` TcpInCsumErrors / UdpInCsumErrors for what is written to it).
The bus is still the ceiling: a full frame is 0.39 ms at 31.25 MHz. The floors
in `scripts/net_test.py` (`CH390_MIN_MBIT`) are two thirds of the lowest
figure at 31.25 MHz; udp-upload sits at the suite's own 20 Mbit/s pace.

Per battery at 15.625 MHz: `drv.rx_overflows` 166-190, `drv.rx_errors` 17-25
(records the chip marked bad under the overflow, read and dropped),
`drv.stage_drops` ~6850 (the UDP floods), and nothing malformed or with a bad
checksum reached the stack: an overflow leaves the ring parseable.
`drv.rx_overflows` is the chip's status bit sampled once a turn - a burst of
150 full frames lost 124 without moving it - so the chip's own dropped-frame
count is read as well (`drv.rx_overflow_frames`; a floor: it showed 106 of
those 124). `ramBudget` stays 160 KiB (footprint 157240 B); `txStagingFrames`
stays the wired board's 24 - not A/B'd.

**Three bugs the board found, none of which the host suite could have** (the
driver's notebook entry: kvasir_work kvasir-net/ch390.md):

1. *A reset of the receive addresses leaves the old ring in the chip's memory.*
   The driver's 500 ms housekeeping turn looked at the ring "anyway" and, after
   a read-address reset, read the old records again as new frames - or, the
   ring having wrapped, read a byte from the middle of an old frame and reset
   the address every 500 ms for as long as the link was quiet. Seen as
   `rx_corrupt_len 1 -> drv.rx_pointer_resets +2` in a fault suite that passed.
   The chip model had the reset write an "empty" byte, which the part does not.
   Now the ring is read only when the chip's status says a record is in it, and
   the status bit is checked against the chip's own write address instead.
2. *A dropped record was read into the packet of the frame before it.* Under an
   overflow the chip stores records marked bad between good ones; the driver
   kept the previous frame's packet and read the dropped record into it. In
   `ch390_sanitize` that is a library assertion (`span::first`) and a reboot -
   inside the raw suite's IGMP flood, which reported "recovered" two seconds
   later. In a release image it is a write past a pool slot.
3. *`devcheck.sh` did not notice.* Its sanitizer verdict read `build/test_logs/`
   - only the windows of suites that failed or had a silence - for `UB:` lines
   only, and a `<x>_sanitize` target run by name got no verdict at all: ALL
   GREEN with an assertion and a reboot inside. It now reads the device's whole
   log since the flash, for every target, for UB reports, library assertions,
   panics and faults (step "what the device reported").

And one in the suite itself: the fault counts. `send_ok_lost` and
`cmd_q_stall` count poll passes on the other drivers and were re-sized three
times as the loop got faster; with 40000 the CH390's `send_ok_lost` ran eight
re-initialisations for one case. On this driver a count is an event:
`send_ok_lost 1`, `cmd_q_stall 1`.

net's host suites (unit and fuzz) now build with the standard library's own
bounds checks: bug 2 was silent there under ASan (the overrun stays inside the
pool's storage) and is the board's exact assertion with them.

**Link.** Every negotiated mode against the host port (100 full, 100 half,
10 full, 10 half) is reported correctly and passes traffic; a partner forced
to a speed without auto-negotiation is parallel-detected as half duplex, as
the PHY's datasheet says. 200 forced re-initialisations (`fault cmd_q_stall 1`
in a loop): 200 of 200 back, one software reset each, link 1.55 s later.
Open: see the list.

**Open.**

- A partner forced to FULL duplex without auto-negotiation (a duplex mismatch:
  the chip then detects half) left the link up and dead in the device-to-host
  direction after 3 of 60 such changes of the host port (210 changes in all;
  none of the 150 others). No reset on the device's side clears it - the
  driver's re-initialisation and an MCU reset both came back to the same dead
  link - and re-forcing the host port does: there is no lever in the driver.
  The vendor's examples run a PHY "link process" (polarity, link acceleration,
  false-link reset) on PHY registers its datasheet does not list; this driver
  has none, and whether it would matter here is not known. Evidence: kvasir_work
  `plans/ch390/refs.md`. Physical cable pulls and a switch as the partner are
  not tested. **The vendor's check: closed 2026-12-19, not ported.** Its false-link
  test reads PHY register 10h bit 9; on the dead link (host port forced 100 full,
  the CH390 at 100 half) that bit reads 1 like on a healthy one, and all four
  registers read the same as on the working 100 half link, so nothing the PHY
  shows tells the two apart. "No lever" stands; `Ch390Raw::watchPhy` and the admin
  command `phy [ms]` stay as the diagnostic. kvasir_work
  `plans/net_test_strategy/BOARD_RUNS.md`, "CH390 forced duplex, PHY reg 10h".
- At 31.25 MHz `drv.rx_pointer_resets` moved four times, in 3 of 13
  throughput passes - all three the first pass after a flash (of 8 such
  passes; the 5 later ones had none, which may be chance) - and never in six
  passes at 25 MHz nor at 15.625 MHz: the driver stands one
  full-size record behind an overflow recovery, the chip's write address
  reads below its ring, payload lies where the next record should start. The
  bus is clean both ways at that rate and the reset recovers it in
  milliseconds, counted; the cause is not known, and rate and "just booted"
  are not separated yet. The dump: kvasir_work `plans/ch390/refs.md`.
  **Answered 2026-11-27 (entry 000021, item 15): the recovery's own reset met
  an arriving frame; neither the rate nor "just booted" had to do with it.**
- Throughput is still the bus: the PIO master at 62.5 MHz next, then fewer requests
  per frame (the chip's auto-transmit burst; several records per request by
  the chip's write address). Register 71h saves nothing: it returns the same
  stale latch as the first read of 70h. **The PIO master: done 2026-12-20**, the
  default of the `ch390_` images at 50 MHz (`Ch390PioSpiConfig`; CMake option
  `WIZNET_CH390_PL022_SPI` goes back to SPI0): upload 23.51 -> 30.96, download
  20.77 -> 28.47, echo 11.44 -> 15.11 Mbit/s. Fewer requests per frame: not tried.
- No flow control (the PHY does not advertise pause by default). **Closed
  2026-12-21:** the driver advertises pause and sends it (`Ch390Raw` trait
  `pauseFrames`, on by default; `test_ch390_raw`
  `testBringUpAdvertisesPauseFrames`); on the board the host port said "Flow
  Control: RX/TX" on 6 of 6 link-ups.
- One unexplained board reset during the re-initialisation loop (`reset cause:
  runLow`, the probe reporting a read error in the same second, not repeated in
  the second hundred): the RUN pin, not the firmware. **Closed 2026-12-20:** the
  same resets on the same board came from a capacitor missing on its RUN pin
  (dominic); fitted that day, no `runLow` in ~4 h of load since. kvasir_work
  `plans/net_test_strategy/OPEN_ITEMS.md`, "Board re-runs after round eight".

**Two traps closed before the first run.** `devcheck.sh` derived the sanitize
target from a list and fell through to `sanitize` - the W5500 image - for any
prefix the list did not name; on this carrier that image drives the W5500's
reset line (GPIO20) into the I2C chain (GPIO20/21). It is derived from the
target's name now. And `soak_runner.sh` asked mDNS for `rp2350-wiznet` whatever
the board was; it asks the device for its hostname.

## 000018. DONE 2026-11-05: the W5500 burst loss is the chip's ring; the drain was XIP-bound, so net's per-frame code now runs from SRAM (+47-54 % TCP)

The question (dominic's pick): about 125 of the 400 datagrams in
`raw/port-unreachable-flood` never reach `frames_received`. Could the faster
PIO bus or the RX drain loop cut that, or is the W5500's RX ring the limit?

**How it was measured.** A host script sends N 60-byte frames, back to back or
paced with a busy wait, and diffs the device's counters around them. The
script is `burst.py` in the session scratchpad, which uses
`net_rawtest.RawSender`. There were three kinds of frame:
- UDP to a closed port (`udp_dropped_no_socket`; the device answers the
  first 20);
- the same with a wrong UDP checksum (`frames_dropped_checksum`; dropped
  silently);
- a foreign destination MAC (`frames_dropped_not_for_us`; the chip's MAC
  filter is off, so these are read in full and dropped at the Ethernet layer).

The W5500 board ran the wired image with the PIO bus at 62.5 MHz.

**The ring is the limit for a burst.**

| burst at line rate, bad checksum | 250 | 300 | 400 | 800 |
|---|---|---|---|---|
| delivered, sanitize | 250 | 271 | 271 | 295 |
| delivered, release_log | 250 | 279 | 287 | 319 |

- The 16 KB socket-0 ring (all the chip has) holds about 264 minimum frames.
- A 400-frame burst is on the wire for about 2.7 ms, and the device drains
  only 20-30 frames in that time.
- The closed-port flood loses the same (271 of 400), so the ICMP replies are
  not the cause.
- The bus is not the lever either. A small frame needs about 9 us of SPI at
  62.5 MHz but costs about 86 us.

**What one frame costs.** Measured with paced floods: the delivered rate stays
flat once the offered rate is above it.
- Sustained rate, bad-checksum frames: 3.6-5k per second on sanitize,
  11.5k per second on release_log. That is 86 us a frame, 70 us of it inside
  the 2 ms drain loop.
- It is not the per-request overhead. `rxBatchMaxFrames` 8 -> 64 (one
  build, reverted) gave 11.5k -> 12.1k per second, within noise.
- Foreign-MAC frames run at 20.1k per second (49.7 us). So the IPv4/UDP drop
  path costs about 37 us more for the same bus work.
- Temporary DWT cycle counters around `stack.onFrame` (reverted) put it at
  4683 cycles per frame for the IPv4/UDP drop and 474 for the Ethernet drop.
  That is far too much for these checks.
- The XIP counters (`kvasir_bench chip ... xip`) explain it:

  | state | misses per second | misses per frame or pass |
  |---|---|---|
  | idle | 2.16M | about 220 per loop pass |
  | bad-checksum flood | 1.78M | about 155 per frame |
  | foreign-MAC flood | 1.09M | about 54 per frame |

  The hot loop's code does not fit the 16 KB XIP cache.

**The A/B: the same source as a RAM-only image.** This was a temporary
`kvasir_executable_variants(ramtmp ... VARIANTS release_log RAM_ONLY)`, since
removed. It needs 345.8 of 520 KB (142 KB text, 210 KB data and noInit).

| release_log, same source | flash (XIP) | SRAM | change |
|---|---|---|---|
| idle loop passes per 500 ms | 4930 | 13061 | 2.6x |
| bad-checksum frames per second | 11.6k | 24.3k | 2.1x |
| foreign-MAC frames per second | 20.1k | 28.5k | 1.4x |
| `stack.onFrame`, IPv4/UDP drop (cycles) | 4683 | 1609 | 2.9x |
| 400-frame line-rate burst, delivered | 287 | **400** | |
| closed-port flood of 400, delivered | 271 | 329 | |
| upload (Mbit/s, 2 x 10 s) | 23.7 | 39.6 | +67 % |
| download | 21.8 | 35.8 | +64 % |
| echo | 12.0 | 20.2 | +68 % |
| UDP download | 35.6 | 42.5 | +19 % |

**What it means.** Every number in 000016 and 000017 was measured with the
code running from flash, and about 40 % of it was XIP stalls. The per-pass
and per-frame CPU work those entries cut is real, but it is the smaller
term. The flash numbers here are release_log; `release` gave 26.8 / 24.6 /
13.5 / 39.4 earlier today.

**Done the same day (dominic's choice: a hot-function linker section, with options in Kvasir, applied in net, and
measured per function group).**
- Kvasir_SDK: `[[KVASIR_HOT_FUNC]]` (`Util/attributes.hpp`) and `target_configure_kvasir(... HOT_FUNCS
  off|flash|ram)`:
  - `off`, the default, leaves the attribute empty, so every other image is unchanged;
  - `flash` groups the marked functions at the start of `.text`;
  - `ram` copies them from flash with `.data` at boot (input section `.hotfunc`).

  It is a speed placement, not a RAM function: it may call flash. clang only. Example: test_examples
  210_hot_funcs, where a cold call costs 594 cycles from SRAM against 7662 from flash.
- net: `[[NET_HOT]]` (`Hot.hpp`, the SDK attribute, empty on the host) on 67 functions.
- Here: the wired image (all four variants) builds with `HOT_FUNCS ram`; the others keep it off, as they were not
  measured.

Chosen by group. Each group was marked under a temporary bitmask, and each configuration built and run on the board
(release_log; idle loop, bad-checksum flood, 2 x 10 s per throughput mode). Every column is one configuration:

| | off | driver | + receive | + transmit | + service | all but driver | all but receive | all but transmit |
|---|---|---|---|---|---|---|---|---|
| hot code in SRAM (KiB) | 0 | 15.6 | 30.0 | 33.3 | 34.5 | 19.4 | 20.2 | 31.1 |
| idle loops / 500 ms | 4934 | 9678 | 10441 | 8724 | 10564 | 7044 | 8827 | 10736 |
| small frames / s | 11.6k | 15.9k | 22.9k | 22.9k | 23.0k | 20.6k | 19.5k | 23.0k |
| upload Mbit/s | 24.5 | 31.9 | 35.3 | 35.9 | 36.6 | 32.0 | 34.0 | 34.7 |
| download | 22.0 | 28.4 | 31.8 | 33.5 | 33.3 | 30.9 | 31.1 | 30.9 |
| echo | 12.3 | 15.5 | 17.7 | 19.0 | 18.8 | 16.3 | 16.7 | 17.2 |
| UDP download | 35.7 | 40.4 | 40.4 | 40.9 | 41.0 | 38.7 | 41.1 | 40.7 |

- **Kept: driver, receive and transmit.** Each takes TCP down by 5-15 % when it is left out.
- **Dropped: the per-pass service** of sockets and listeners (1.2 KiB). No throughput number moved, and its effect on
  the idle loop flipped sign between configuration pairs: that is the layout term.
- **Dropped: the SPI master's request path** (QueueCore, the PIO half, the DMA interrupt; 1.4 KiB). Measured on top of
  the three: upload +0.6, download +0.5, echo -0.1, UDP download -0.8 Mbit/s, all within noise.
- **Not tried: the application's `netMain`.** It is 33 KiB, with its setup and every service inlined. It holds the
  rest of the gap to the RAM-only image (upload 39.6). Moving it is a restructuring of main.cpp, not a placement.
  (Tried later the same day: a placement after all, the whole function, TCP +3.5-4 %; see the end of this entry.)
- `onFrameImpl` alone is 7.7 KiB of the receive group, because it inlines the rare ICMP, ARP and v6 paths. If RAM
  gets tight, that is the first thing to split.

Judged with `devcheck.sh` (W5500 board, 2026-11-05). Host checks, then the release_log and sanitize batteries:
ALL GREEN on both, "sanitize reported no UB". The usual skips: t1s, dhcp-client, slaac. The first run stopped at the
host checks, because net's `check_docs.py` wants every header named by a page; `docs/Layers.md` now names `Hot.hpp`.


**Then (dominic's pick): trim the hot set, and turn it on in the other images.**

- **Trim.** Per-instruction inline chains (`llvm-symbolizer --inlines` over each instruction of a function) showed where
  the size was:
  - `poll()` was 10.2 KiB: `NetStack::serviceSlow` 6.8 KiB and `serviceFast` 1.6 KiB inlined;
  - `onFrameImpl` was 7.7 KiB: `icmpv6OnReceive` 3.3, `Ipv6Layer::receive` 1.4, `Ipv4Layer::receive` 1.1, `onArp` 0.7,
    `icmpOnReceive` 0.5 KiB.

  net's `NET_COLD` (`gnu::cold, gnu::noinline`) keeps ICMP, ICMPv6/NDP, ARP and IGMP out of line and in flash:
  -3.9 KiB, throughput unchanged. `serviceSlow` was tried as a fourth and stays hot: it runs every 4 ms, and from
  flash it cost download 3 % and echo 4 %. Result: 29.4 KiB, upload 36.8, download 33.8, echo 18.9 Mbit/s.
- **Trap on the way:** with its callees out, `W5500Raw::poll` became small enough that clang inlined it into the
  application's flash-resident `Kvasir::Net::Node::poll()`. The symbol vanished and the receive loop ran from flash again.
  A hot entry point called from unmarked code is now `[[NET_HOT, gnu::noinline]]` (the W5500, TC6 and CYW43 `poll`).
- **The other images** (release_log, 2 x 10 s per mode; the TC6 and CYW43 drivers' per-frame steps marked from a
  profile of each):

  | image | SRAM | upload | download | echo | UDP download | idle loops / 500 ms |
  |---|---|---|---|---|---|---|
  | dual (W5500, net on core 1) | 28 KiB | 28.2 -> 37.6 | 25.9 -> 34.8 | 14.1 -> 19.2 | 39.1 -> 41.5 | 5995 -> 11503 |
  | t1s (LAN8651, 10 Mbit/s) | 27 KiB | 9.25 -> 9.36 | 8.53 -> 8.78 | 4.51 -> 4.53 | 9.22 -> 9.22 | 7112 -> 11022 |
  | wifi, station on the PC's own AP (2 rounds) | 30 KiB | 26.6 -> 30.6 | 26.1 -> 28.6 | 13.9 -> 15.1 | 31.7 -> 31.7 | 11022 -> 14915 |
  | wifi, the board the AP (2 rounds) | 30 KiB | 16.9 / 18.6 -> 16.6 / 19.6 | 14.9 / 23.0 -> 15.7 / 23.1 | about equal | 20.5 -> 20.5 | 10445 -> 15990 |

  - On T1S the segment is the limit, and what the change buys there is CPU headroom.
  - With the board as AP, the radio limits it: the rounds differ more than off and ram do.
  - On the home WLAN (noisy) it was upload +13 %, download about +17 %, UDP download +46 %.
  - All four network images build with `HOT_FUNCS ram` now; `usb_tty` has no network stack. The two WiFi setups are in
    `docs/TESTING.md` "Radio throughput on a link of its own".
- **What is left in flash,** by `kvasir_bench profile --addresses 800` (dominic's hint), PCs split by region on the
  W5500 image under download: 24 % of samples in SRAM, 56 % in flash. 47 points of that are the SysTick read in
  `processCommandQ`'s spin on the DMA, a tight, cache-warm loop, i.e. the wait. No other function had over 3 %.
  The SPI path's `transferPolled` (2.4 %) was already measured as noise.
- **Judged** with `devcheck.sh` per image, one after another (2026-11-05; host checks on the first): `dual_release_log`,
  `t1s_release_log`, `wifi_release_log` (on the home WLAN) and `release_log` each ALL GREEN on release_log and sanitize,
  and every sanitize image reported no UB. (Correction, the same evening: the dual run's sanitize pass ran the wired
  `sanitize` image, not `dual_sanitize`. devcheck.sh had no `dual_*` case and fell through; fixed, see below.) The usual skips: t1s, dhcp-client, slaac; on WiFi also dhcp and faults
  (dhcpd not compiled in). The wifi run alone exited 1, in its last step, putting `wifi_release_log` back: its address
  lookup took a stray mDNS answer (192.168.1.225, fritz.localdomain) and kept polling it for 90 s while the board served
  at .240. `devcheck.sh` now asks mDNS again every round. Also: another session edited `Kvasir_SDK/uc_log/CMakeLists.txt`
  between devcheck's build and its flash, so the flashed image had a newer link time than the one it expected. The
  board ran the tree's image (`kvasir_bench status`: firmware match) and served normally.

**Then (dominic's pick): the application's `netMain`.** That profile had put `netMain` at under 1 % of samples, and
"nothing big left" was the verdict above. The A/B said otherwise. Wired board, release_log, net's NET_HOT set in SRAM in
every column, 4 runs each (2 x 10 s, two rounds alternated):

| | SRAM `.data` | upload | download | echo | UDP download | idle loops / 500 ms |
|---|---|---|---|---|---|---|
| netMain in flash (today's hot set) | 29.5 KiB | 36.2 | 33.7 | 18.7 | 40.4 | 9031 |
| split: loop as a hot lambda, setup in flash | 48.1 KiB | 37.1 | 34.3 | 19.1 | 41.7 | 11864 |
| split, loop in flash too | 28.3 KiB | 35.8 | 33.1 | 18.4 | 40.9 | 9640 |
| whole netMain hot | 65.4 KiB | 37.8 | 34.9 | 19.5 | 41.6 | 12122 |
| **whole netMain hot, admin dispatch cold (kept)** | 58.1 KiB | 37.6 | 34.9 | 19.4 | 41.7 | 12240 |
| RAM-only image (above) | | 39.6 | 35.8 | 20.2 | 42.5 | |

- **Where the bytes were** (`llvm-symbolizer --inlines`, by the line of `netMain` each instruction came from): 6.7 KiB
  setup, 26.8 KiB loop. The loop is `group.poll()` 18.2 KiB (`Node::poll` 6.9, the address servers 3.0, slook 2.3,
  the diagnostics page 1.4, control 1.1 KiB, the rest under 1 KiB each), `serveAdmin` 6.4 KiB (almost all of it the
  admin commands' bodies) and the chip's main-loop hooks 1.4 KiB.
- **The split is the worse trade.** In a function of its own, the loop reaches every service through the closure and
  `ServiceGroup`'s reference tuple instead of fixed stack slots. With the loop in flash it fell 1-2 % below the
  unsplit original; with it hot, about 1.5 % of TCP stayed behind the whole function. The image's stack region takes
  whatever SRAM is left (261 KB here, floor 32 KiB), so the 10 KiB the split saves buy nothing (dominic's choice).
- **Kept:** `netMain` is `[[noreturn, KVASIR_HOT_FUNC, gnu::noinline]]`; `noinline`, because `main()` runs from flash
  and is its only caller. net's `LineCommandServer::dispatch` is `NET_COLD`: once per admin line, and 6 KiB of command
  bodies out of the hot loop.
- **Dual image** (`netMain` on core 1; one round each, the runs within 0.8): 35.9 -> 38.5 upload, 34.0 -> 36.2
  download, 18.9 -> 20.1 echo, 41.1 -> 42.8 UDP download, idle loops 9970 -> 14259, for 26.8 KiB.
- SRAM per image now (`netMain` part): wired 58.1 (27.2), dual 56.3 (25.0), t1s 57.8 (27.3), wifi 66.1 (32.8) KiB.
- On the way: a rerun of the series script started while the old one was still in its last measurement. Two
  `net_test` runs at once gave UDP 0.00 and echo 4.9; those two lines were dropped.
- **Judged** (devcheck, 2026-11-05 evening): `release_log` on the W5500 board with the host checks ALL GREEN. The rest of
  the chain (its sanitize pass; dual, t1s, wifi) did not build. Another session's in-progress `chip_rp_common` change
  (20:27-20:31, FlashOps/BootInfo/Watchdog*, a new FlashBusyBoot.hpp) fails post-link `check_ram_funcs` in every image
  of the tree, `usb_tty_release_log` included: "a RAM function mark at 0x00000004 (no section) is inside no function
  symbol". To be re-run once that builds. That session fixed it (a `gnu::used` vector routine, garbage-collected in every
  image, left its mark at 0x4), and the chain ran again:
  - `release_log` with the host checks: ALL GREEN, its sanitize pass ALL GREEN, no UB.
  - `dual_release_log`: ALL GREEN. Its sanitize pass failed one scenario, `client-repeat`: "dial 5/8: the device never
    connected back". That pass ran the wired single-core `sanitize` image, which had passed the same suite 30 min
    earlier: **devcheck.sh had no `dual_*` case for the sanitize target, so `dual_sanitize` had never run in a devcheck.**
    Fixed (`dual_*) SAN_TARGET=dual_sanitize`). No UB (`kvasir_bench ub`: 0 reports since boot). Then
    `client-repeat --client-cycles 40` four times on that image: 160/160 dials. The device takes a new `connect` only
    once its last outbound connection is fully closed, and the test re-invites at once, so each dial costs one 2 s
    retry (78.2 s per 40, every time). A dial fails only if the old connection stays in a closing state for 10 s, e.g.
    a FIN lost to backpressure under the stress scenarios before it (the log has stage drops and SYN-ACK backpressure
    there). Not chased further.
  - `t1s_release_log`: ALL GREEN, `t1s_sanitize` ALL GREEN, no UB (one "Cannot connect to the probe" at the flash,
    retried).
  - `wifi_release_log` (home WLAN): one failure, `faults/send_ok_lost` "recovered in 0.0s but drv.tx_credit_stalls did
    not move ... fired 70000". The case's count spans the driver's 2 s TX-stall deadline only at the loop rate it was
    sized for. With `netMain` in SRAM the radio idles at ~47k loops/s, and 70000 was used up in ~1.5 s, the same
    failure as on 11-04 (20000 -> 70000). Now 150000 (3.2 s at 47k/s). The admin `fault` command takes it:
    `countOrOne` stops only once past 100000.
  - Re-run: `dual_sanitize` (its first devcheck) ALL GREEN, `kvasir_bench ub` 0 reports. `wifi_release_log` with
    150000: `send_ok_lost` passed, but `limits/pool-small-has-headroom` (peak 32 of 32) and `raw/keepalive-reclaim`
    (18 peers still held after 80 s) failed. The same image had passed both an hour earlier. The run after it, on the
    home WLAN again (00:01 build, after the echo experiment was reverted): `wifi_release_log` ALL GREEN, `wifi_sanitize`
    ALL GREEN, no UB. `send_ok_lost` +1 and +5 stalls (sanitize: the leftover count restarts it again, recovered in
    10.9 s); the small pool peaked at 29 and 31 of 32, so on the radio "32 of 32" is the edge of normal, not a new fault.
  - **Verdict for `netMain` hot + the cold dispatch: all four network images ALL GREEN on release_log and their own
    sanitize image, no UB.**
- **WiFi UDP on the PC's AP** with `netMain` hot (one round): udp-download 32.6 Mbit/s (31.8 before), udp-upload 30.0 at
  `--rate 30` with 0.1 % loss and 34.0 unpaced with 1.2 %; TCP upload 31.9, download 29.3, echo 15.8; idle loops
  14915 -> 23466. `udp-echo` collapses above 20 Mbit/s offered: 12.5 back at 20, 1.9 at 30, 0.4 unpaced (93-99 %
  loss), where a plateau would be expected. Investigated the same night (dominic's pick):
  - **Where the echoes die:** `metrics` diffed around each 10 s run (scratchpad `echo_probe.py`). Every datagram reaches
    the socket (`udp_datagrams_received` == sent); the replies die in the CYW43 driver's staging ring:

    | offered | echoed | `frames_sent` | `drv.tx_drops` | `udp_dropped_no_room` | RX + TX on the air (Mbit/s) |
    |---|---|---|---|---|---|
    | 20 | 12.1 | 15557 | 8468 | 398 | 21.2 + 13.5 = 34.7 |
    | 25 | 7.4 | 9530 | 20030 | 967 | 26.5 + 8.3 = 34.8 |
    | 30 | 2.8 | 3573 | 29883 | 2440 | 31.1 + 3.1 = 34.2 |
    | unpaced | 1.1 | 1460 | 29475 | 7442 | 33.3 + 1.3 = 34.5 |

    RX + TX stays at the one-way ceiling (udp-upload unpaced 34.0): the medium is shared, half-duplex.
  - **Not the stack:** the same steps on the W5500 board (the slower `dual_sanitize`) plateau at 10.6 Mbit/s and 27.2k
    sent frames per 10 s at every rate from 20 to unpaced. Wired Ethernet is full-duplex, and the W5500's ring drops
    the excess before the host pays for it.
  - **Not the board's gSPI bus (41.67 MHz):** a profile under the flood is ~55 % SysTick reads in `txrxRun`'s FIFO wait,
    so the CPU waits on the bus. But bounding RX to 4 frames a pass while replies wait (temporary, reverted) made the
    echo WORSE: 12.5 / 6.9 / 1.4 / 0.18 Mbit/s. One-way rates were unchanged. TX waits for the chip's credit
    (`haveTxCredit()`), and reading RX more slowly delayed it further. The limit is the chip and the air: an
    unthrottled UDP flood from the AP takes the medium and the reply direction starves. TCP has congestion control and
    does not collapse (TCP echo 15.8).
  - Not a firmware defect, then.
  - **The board as the AP (dominic's pick), the PC its client** (`mode ap` + `nmcli con up pico-ap`, scratchpad
    `echo_devap.sh`): the echo plateaus with no loss. Offered 20 / 25 / 30 / unpaced; the PC actually sent 10031 /
    10095 / 10245 / 10335 datagrams in 10 s, and got 7.79 / 7.84 / 7.95 / 8.03 Mbit/s back at 0.0 % loss. One-way
    there: udp-upload 14.7, udp-download 19.8. As a client, the PC's WiFi stack holds the sender to what the air
    allows, and the two directions share it (8 + 8, about this link's one-way ceiling). As the AP, nothing held the
    PC's flood back; it took the air and the board's replies never got out. **Airtime, not the chip's buffers, and
    not the firmware.**
- **On the home WLAN "chaos"** (dominic's pick; 2026-11-06 00:50, the image with `netMain` hot, the PC wired through
  the home AP; 2 x 10 s each, the runs within 0.2 Mbit/s at that hour): TCP upload 24.0, download 25.2, echo 13.7;
  udp-download 31.8-31.9 at 0 % loss; udp-upload 29.7 at `--rate 30` (~1 % loss) and 32.1 unpaced (the wired PC sends
  ~1.1 M datagrams, 96.6 % lost before the board); idle loops 21822 / 500 ms. udp-echo has the same shape as on the
  PC's AP, with the home AP doing the flooding: 10.3 at 20 offered, 3.9 at 30, 4.0 unpaced, replies lost as
  `drv.tx_drops`. Against the afternoon's runs there (HOT_FUNCS off -> ram -> + netMain): upload 21.0 -> 23.9 ->
  24.0, download 19.7 -> 23.9 -> 25.2, echo 11.1 -> 13.6 -> 13.7, udp-download 21.0 -> 30.6 -> 31.9. The last step
  is within what the hour of the day changes on that network.
- **The radio's small packet pool: 32 against 48 slots** (dominic's pick; home WLAN, 2026-11-06 early morning; scratchpad
  `pool_series.sh` / `pool_probe.py`: every mode in turn, 2 x 10 s, the pool's high-water marks and drop counters after
  each). 48 needed the traits' `ramBudget` raised inside the temporary toggle (247800 > 229376 B); reverted.

  | run | network | small peak after TCP / UDP / udp-echo@20 | udp-echo@20 | udp-upload@30 |
  |---|---|---|---|---|
  | 32, round 1 | busy | 21 / 21 / **31** of 32 | 0.40 / 0.46 | 29.9 / 30.0 |
  | 32, round 2 | quiet | 17 / 17 / **30** of 32 | 11.1 / 10.9 | 29.8 / 30.0 |
  | 48, round 2 | busy | 21 / 21 / **30** of 48 | 0.48 / 0.24 | 30.0 / 29.9 |

  - Demand is bounded at ~30 slots: with 48 the peak stayed at 30. It comes from the UDP echo overload (the
    16-frame TX staging ring plus the echo socket's receive queue full); every other mode peaked at 9-21.
  - No allocation was refused in any run (`packet_pool_exhausted` +0). Throughput follows the network, not the pool:
    the two busy runs match each other at 32 and 48; the quiet one is higher.
  - So 32 is just enough. devcheck's "peak 32 of 32" is a headroom test landing one or two slots over a bounded demand,
    not a shortage that costs anything. A slot costs 1634 B (`.bss` 240072 -> 266216 for 16 more); 32 leaves 7.7 KB
    under the 224 KiB budget, so 36 is the most that fits without raising it.
  - **Changed (dominic's pick): 36 slots** in `WifiNetTraits` (`.bss` 240072 -> 246608; boot line "net buffers: 222 KiB
    total (tcp 128 KiB, pool 62 KiB)", 228192 of 229376 B). All twenty targets warning-free. `devcheck.sh
    wifi_release_log` (home WLAN): ALL GREEN, `wifi_sanitize` ALL GREEN, no UB; `pool-small-has-headroom` peak 24 of
    36 and 31 of 36.
- **The radio's TX staging ring: 16 against 12 frames** (dominic's pick; the PC's own AP, 36 pool slots, 2 rounds
  alternated, 4 runs per mode; scratchpad `staging_series.sh`). Mean Mbit/s, 16 -> 12: upload 31.13 -> 31.18,
  download 28.92 -> 28.59, echo 15.54 -> 15.65, udp-download 32.74 -> 32.44, udp-upload@30 29.94 -> 29.98,
  udp-upload unpaced 33.58 -> 33.69, udp-echo@20 12.91 -> 12.72. Small-pool peak under the echo overload 30 -> 26 of
  36 (13-17 instead of 17-21 in the other modes). TCP does not move (download -1.1 % is inside the run spread); the two
  modes the board paces itself lose ~1 %. 48 B of `.bss`. **Kept at 16:** the 36-slot pool already has the headroom,
  so 12 would buy nothing and cost a little.

## 000017. 2026-11-04: the follow-ups - W5500 SEND merge, the TCP and IP refactors, the Pico 2 W runs

dominic chose all four follow-ups of 000016 and handed over the Pico 2 W + LAN8651
on `Base Black` ("use it for the wlan tests and also for the t1s test ... make all
outstanding test with this"). W5500 numbers: `release`, 3 runs of 10 s, the board
on `EDU`; every set had 0 `spi_overruns` (the fill byte in RAM, 000016).

| W5500 `release` | fill byte in RAM | + Tcp.hpp split | + SEND merge | + IP dedupe (all) |
|---|---|---|---|---|
| upload | 22.88-22.96 | 22.63-22.78 | 22.63-22.73 | 22.87-22.88 |
| download | 19.06-19.17 | 18.67-18.77 | 18.86-18.95 | 19.22-19.25 |
| echo | 10.31-10.33 | 10.20-10.23 | 10.25 | 10.14-10.36 |
| UDP download | 26.72-26.80 | 26.19 | 27.34-27.39 | 26.71-26.72 |

- **SEND + the Sn_IR clear in one request** (net W5500Raw): Sn_CR and Sn_IR are
  adjacent, so `txCommitStaged` writes `[SEND, 0x1f]` in one burst and `txCheckIr`
  no longer clears separately - 4 requests per sent frame instead of 5. Against
  the split-only build: UDP download +4.5 %, download +0.9 %, echo +0.4 %. The host
  model (W5500Harness) completed SEND within the same byte and so cleared its own
  SEND_OK; it now sets SEND_OK when the CS frame ends and counts a SEND frame that
  ends with the previous SEND_OK still set (`staleSendOks`, test_w5500_raw; a
  driver without the clear fails it with 4).
- **Tcp.hpp split** (3006 -> 2503 lines): TcpOptions.hpp (codec, timestamps),
  TcpSack.hpp (scoreboard), TcpCongestion.hpp (cwnd, MSS, RTO), pure motion,
  checked line by line. Its ~1-2 % dip moved UDP download (no TCP code) by the
  same amount: layout, not the code. On the way: `negotiatedMss` called
  `std::clamp(peer, 216, ourMss)` - undefined with a link MTU under 256.
- **IPv4/IPv6 dedupe + drift**: one PathMtuCache for both families, one ICMP
  path-MTU handler and echo fallback, reassembly in IpReassemblerFor. IPv6 now
  keeps a per-destination path MTU (RFC 8201, floor 1280), learns from any quoted
  protocol, and ignores a Packet Too Big quoting a source that is not ours or sent
  to multicast (tests failed on the old code). And a report never RAISES a live
  estimate any more (RFC 1191 3, RFC 8201 4; a forged 1500 undid a real 600).
- **The scripts** (dominic: "fix the script to support this case better"):
  `devcycle.sh` flashed through the tree's CACHED probe whatever `JLINK_PROBE`
  said - a t1s image landed on the W5500 board; it now flashes through the probe
  asked for. `devcheck.sh` looked for the t1s board once in the neighbour table,
  straight after the flash (failed every time); it now asks mDNS for the board's
  hostname on the right interface, retried through the boot wait (radio too).

**T1S** (Pico 2 W + LAN8651, PLCA node 2 of 3, two EVB sticks): `t1s_release_log`
battery all suites green but one raw test (below); `t1s` suite 28/28 in PLCA and
CSMA (bus integrity 1294/1294, chunk edges 68/68, bring-up clean); `t1s_sanitize`
boots, DHCP in 1.1 s, 28/28, 0 UB. Throughput (final code, 10 s runs):

| | `t1s_release_log` | `t1s_release` | 2026-08-28 (PLCA) |
|---|---|---|---|
| upload | 6.45-6.56 | 3.42-3.57 | 6.1-6.4 |
| download | 7.25 | 6.37-6.38 | 7.75-7.81 |
| echo | 4.38-4.49 | 4.23-4.44 | - |
| UDP download | 7.87 | 6.99 | - |

OPEN: the `release` image is slower than `release_log` on T1S - the opposite of
the wired board. With the bench fixed (below) and 10 s uploads, counters per run:
`release` 4.56-4.63 Mbit/s, 852-868 window updates, 940-984 out-of-order, 345-360
`drv.data_path`; `release_log` 6.25-6.44, 381-490 updates, ~1350 out-of-order,
349-353 `data_path`. The window-update idea is REFUTED: a `release` build with
updates almost off (step = half the buffer) fell to 2.73-2.83 Mbit/s with the
same ~300-340 `data_path`. `data_path` is mostly RXBOE (Tc6Raw.hpp: the MAC-PHY's
receive buffer overflowing, the device's ~7.95 Mbit/s receive ceiling under the
host's line-rate bursts), and it runs at ~35 per second whatever the throughput -
so the faster image loses a larger share of fewer frames. The lever T1S_LAB.md
already names - several chunks per exchange, raising that ceiling - is the next
step; untried. **Closed the same day by the chunk batching below:** `t1s_release`
8.64-8.89 up / 8.32-8.34 down, `drv.data_path` 6077 -> 263; `release` is no longer
the slower image.

DONE, chunk batching (dominic's pick): net `Tc6Raw` now clocks up to
`chunksPerExchange` (default 16) data chunks under one CS_N - as many as the
transmit credits fill, then idle ones up to the last footer's RCA - and takes
each chunk's footer in order. `t1s_release`, 3 x 10 s, Mbit/s:

| batch | TCP up | TCP down | echo | UDP up (loss) | UDP down | `drv.data_path` |
|---|---|---|---|---|---|---|
| 1 | 3.94-4.03 | 6.07-6.08 | 4.25-4.34 | 5.63 (51 %) | 6.64 | 6077 |
| 2 | 5.76-5.94 | 7.11-7.13 | 4.37-4.48 | 7.08 (38 %) | 7.82 | 6192 |
| 4 | 4.41-5.18 | 7.81-7.83 | 4.50 | 8.33 (27 %) | 9.01 | 4436 |
| 8 | 7.12-7.66 | 8.24-8.25 | 4.49-4.51 | 9.00 (22 %) | 9.22 | 1901 |
| 16 | 8.64-8.89 | 8.32-8.34 | 4.51 | 9.39 (18 %) | 9.22 | 263 |
| 31 | 7.80-8.24 | 8.30-8.33 | 4.51 | 9.39 (18 %) | 9.22 | 493 |

16 is the knee (2 x 1088 bytes of buffers). The per-exchange software cost
was the ceiling, not the bus clock: `chunks/exchanges` filled 3.1 at batch 4,
4.9 at 8, 6.4 at 16. Host: the harness answers each 68-byte chunk of a
transfer from the script, five batching tests in `test_tc6_datapath`
(mutation-checked: batch 1 fails 5, a SYNC loss that does not end the batch
fails 1, a bad footer that ends it fails 1), a new `drv.exchanges` counter.
Battery with it (`devcheck.sh t1s_release_log`): ALL GREEN, `t1s_sanitize` no
UB. `t1s_release_log` now 9.1-9.4 up / 7.5-8.5 down - `release` is no longer
the slower image.

FIXED, the "credit gaps" were the transmit-stall watchdog misreading steady
sending (dominic: "keep hunting the gaps"). Under load the 250 ms probe kept
logging footers TXC 0 for 0.25-3 s while OA_BUFSTS said TXC 24, RBA 2, a whole
1514-byte frame staged; once, right after the battery, it reached the 5 s
deadline three times and re-initialised the chip (6 `tx_stalls`, 18 RTOs,
download 7.49). Steps:
- the probe and the stall autopsy read BUFSTS's TXC from bits 7:0, which are
  RBA (DS60001734F 11.1.8: TXC 15:8) - fixed; so the 2026-08-29 "adopt the
  register's credit" attempt had adopted the receive count. The autopsy now
  also logs STATUS0/STATUS1 (TXNER, 11.1.7) and the staged frame's progress;
- every gap had a whole frame staged and none of it sent - not a half frame;
- adopting the register's TXC (experiment, reverted): 267 times in 106 gaps,
  no abort, no overflow, STATUS0/1 0 - and no gap shorter;
- per traffic mode, 20 s each, with gap counters and a PLCA status read at each
  probe: gaps ONLY in TCP download (68 probes), PLCA never down, while download
  ran at 8.47 Mbit/s - the device was sending all along.
The watchdog's "progress" was "stage empty or credit unspent at the check".
With batching the driver fills the chip's buffer, every pass spends its credit
and ends on a footer granting 0, so during a long device-to-host transfer the
check never saw progress; the register's 24 is the chip having sent a frame in
the microseconds since that footer. Fix (net Tc6Raw.hpp): a data chunk out
since the last check is progress too. After: 0 gap probes in every mode;
`test_tc6_datapath` `testSendingAgainstAFullChipBufferIsNotAStall` (8 s of
wire-limited sending: 2 false stalls on the old check, 0 now; the
never-grants-credit and withheld-credit tests still trip it). Battery on the
final code (`devcheck.sh t1s_release_log`): ALL GREEN, `t1s_sanitize` no UB,
`tx_stalls` 0; a throughput set straight after it (where the false re-inits
came before): 9.18-9.37 up, 8.43-8.44 down, echo 4.50-4.52, UDP 9.39 / 9.22,
`tx_stalls` 0, no "no transmit credit" line.

FIXED, the bench: the second EVB stick sat in the host's own network (NM "Wired
connection 4", 10.43.0.148, a default route via 10.43.0.1) - ARP flux; the
device's Port Unreachables could arrive on the stick the raw test does not watch
(`port-unreachable-flood` failed 2 of 4 suite runs). dominic chose IPv4 off on the
profile (link-local IPv6 so NM settles): raw 23/23, `t1s_release` upload 3.5 ->
4.6 Mbit/s.

**Radio** (the same Pico 2 W, station on the LAN, found by mDNS as
`rp2350-cyw43`): `wifi_release_log` battery green apart from two cases -
services 37/37, portal 40/40, switch 18/18, ap 26/26, dhcp-client 13/13, test
22/22, limits 5/5, robustness 12/12, ipv6 9/9, scenarios 20/20, raw 22/23, slaac
5/9 (4 need a router advertisement / dhcpd this LAN has not). `faults/send_ok_lost`
was the cmd_q_stall trap again: its count is in polls, the radio polls ~25k/s now
(12630 `loops/500ms` idle, ~3200 in August), 20000 lasted ~0.8 s against the 2 s
deadline; 70000 -> 2 of 2 pass, two stalls each. `wifi_sanitize`: the same, plus
`limits/pool-small-has-headroom` (peak 32 of 32, no allocation refused) and the
echo scenarios below.

FIXED (the harness), intermittent: `raw/port-unreachable-flood` counted 0
replies inside the full battery on the radio (1 of 3; on T1S before the bench
fix 2 of 4); alone, after each of its predecessors and in two whole raw-suite
runs it passes with 17-21. Cause: `net_rawtest.py`'s one AF_PACKET capture
socket is opened per run, sees every frame on the interface and was never
drained - on the radio's busy home LAN it was full (~200 frames at the default
212992-byte buffer) before the test began, and the kernel dropped the rest.
PACKET_STATISTICS around the test after 30 s unread: 406 frames dropped before,
400 of 435 during (the flood's own outgoing frames), the device's replies
racing the counting loop for room. Fix: `PACKET_IGNORE_OUTGOING` on the capture
socket (no reader wants our own frames - each filters on the device) and
`RawSender.drain_capture()` before every test. After: 0 dropped during the test
in 3 rounds after 30 s unread (203-216 stale frames drained), raw suite 23/23.
This was 000010. It was closed there on 2026-11-05 after three full batteries,
with the device's new ICMP counters showing sent == seen.

FIXED (net, TCP), found on the way: `raw/path-mtu` failed ~2 of 8 alone on
the radio ("connection broke after the path-MTU report: ConnectionResetError");
the failing run was the one where the reduction took effect
(`tcp_path_mtu_reductions` +1, `tcp_retransmit_timeouts` +1,
`tcp_resets_sent` +2 - the device reset), and only when the quoted segment was
still unacknowledged - right after a reset it never was (0 reductions in 8,
then 21 in a capture hunt that never caught one). Cause, shown on the host
(`test_icmp_path_mtu` "an ACK for data sent before the rewind", 2 checks
failing on the old code): `Tcp::onPathMtu` rewinds `sndNxt` to `sndUna`, the
peer - which got the full-size segments, the report being forged - ACKs above
the rewound `sndNxt`, and that ACK was judged "for something not yet sent":
challenge ACK, segment dropped with its data, connection unable to advance.
Fix: `sndMax` keeps the highest sequence sent before a rewind, ACKs are judged
against `highestSent()` (BSD's snd_max), an ACK past the rewound `sndNxt`
moves it up. Unit suite 55/55, tidy clean. Radio battery with both fixes
(`devcheck.sh wifi_release_log`): release_log ALL GREEN (raw 23/23,
port-unreachable-flood 20, path-mtu pass); the sanitize pass had one failure,
`faults/rx_drop` "tcp_retransmit_timeouts did not move" - then 2 of 5 alone.
Not the TCP change (without a rewind `sndMax` never exceeds `sndNxt`): the
count is in FRAMES, the radio's busy LAN spends part of the 15 on broadcasts,
and a lost host ACK mid-stream is covered by the next cumulative one. Radio
list only: `rx_drop 60` - 6/6, recovery 3-7 s; whole fault suite 6/7 (1 skip as
before), `wifi_sanitize` UB 0.

The same TCP change on the other two links, 2026-11-04 evening:
- **T1S** (`devcheck.sh t1s_release_log`): release_log ALL GREEN, t1s_sanitize
  ALL GREEN, UB 0 (slaac `prefixes-do-not-clobber` skipped as always).
- **W5500** (`devcheck.sh release_log`), first run: `scenarios/idle-resume`
  ConnectionResetError, then the battery stopped before its sanitize pass. Not
  the code: the board restarted inside the 75 s idle. Reset cause `runLow` (the
  RUN pin), five times, telemetry steady up to each one. The Pico 2 W's printer
  on the other probe logged `JLINK_ReadMemHW` in the same millisecond twice
  (19:20:42Z, 19:22:39Z), while the bench was being handled: a Base Black USB
  re-plug at 19:18:10Z and a `t1s_release_log` flashed by neither session.
  Second run: release_log ALL GREEN (idle-resume, raw/path-mtu included).
  Sanitize pass 1 failure, `scenarios/arena-starvation`: "the download
  survived (1233 KiB) but the admin port did not answer while the arena was
  full". UB 0. **Open, not reproduced**: 8/8 alone and 2/2 whole scenarios
  suites on the same image passed, so 1 failure in 11. The device log of the
  failed run shows a few frames received in the 5 s admin window and none sent:
  no SYN-ACK, no `tcp_syn_ack_dropped`, no `tcp_connections_refused`,
  `frames_dropped_malformed` 0 (so not `parse()`, which counts its rejects).
  Not `sndMax`: only `onPathMtu` rewinds `sndNxt`, and without a rewind
  `highestSent()` == `sndNxt`. The log could not say more, because three steps were
  uncounted (net, same day): `tcp_connections_accepted` was listed but never
  incremented, a SYN repeated in SYN-RECEIVED was dropped silently (the SYN-ACK
  waits for its timer), and the MAC filter's drop moved nothing. Now
  `tcp_syns_received`, `tcp_duplicate_syns`, `tcp_connections_accepted` and
  `frames_dropped_not_for_us` at the MAC filter (test_tcp_transfer, corpus case
  `tcp-syn-to-another-stations-mac`, mutant-checked). Unit 55/55, tidy clean.
  Third W5500 run with them: release_log ALL GREEN, sanitize ALL GREEN, UB 0,
  arena-starvation passed in both. On the board the counters move
  (sanitize: 429 SYNs received, 156 accepted, 4 duplicate SYNs, 22 frames for
  another MAC). So arena-starvation failed 1 time in 13 runs; the next failure
  will name its step. The run's exit was 127 (`rintf: command not found`)
  because devcheck.sh was edited while it ran. The suites were not affected.
  FIXED the same night: devcheck.sh's body is one `{ ... }` group ending in
  `exit`, so bash parses it whole before running it ("THE BRACES" in its
  header). Proven on the board: the file grew 220 B during a flash run
  (`release_log --skip-host --no-sanitize --only nothing`), which still ended
  ALL GREEN, exit 0; the same edit to an unbraced copy misread a line.
  shellcheck findings unchanged (2).
  The loop (dominic's pick, the same night): the scenarios suite alone
  (`net_scenarios.py`, ~2.6 min) 25 times on the same `sanitize` image,
  stopping at the first arena-starvation failure: **none in 25**, so
  arena-starvation has failed 1 time in 38 runs. The counters read after each
  run agree with each other: every SYN that reached a listener was accepted
  (`tcp_syns_received` == `tcp_connections_accepted`, 178 per suite), 0
  duplicate SYNs, 0 refused; `tcp_syn_ack_dropped` rose 0-1 per suite (7 in
  all), and each of those handshakes still came up on the SYN-ACK's own
  resend. Runs 2-25: 20/20 each. Run 1 failed `idle-resume`
  (ConnectionResetError): the board went down at 22:24:37Z inside the 75 s
  idle (the printer's `JLINK_ReadMemHW` failed and the host's Ethernet link
  dropped in that second) and booted with `runLow`, and at 22:24:40Z the
  desk's whole USB hub tree (keyboard, mouse receiver, webcam, audio, a CH341
  serial) left the bus and did not come back. Someone was at the bench, so this
  is not the code. UB 0 since that boot. Still open, but rarer than 1 in 13:
  if it comes back, the counters will show which step it stopped at.
  The braces in the other long scripts, 2026-11-05 (dominic's pick):
  `run_all`, `soak_runner`, `ap_cycle_test`, `t1s_lab`, `t1s_two_node`,
  `testwatch`, `ndp_watch`, `dev`, `build`, `build_variant`, `configure`,
  `container` and `jlink_auto_accept`, plus net's `test/run_host_checks.sh`
  (ours only `exec`s it). The seconds-long ones (`enable_*`, `expect`,
  `jlink_accept_terms`) were left as they are. `t1s_lab.sh` was replaced by a
  rename, because its PLCA supervisor was running it. One side effect: an
  arithmetic expansion error now ends the whole script with status 1, where
  bash used to skip that one statement. `ap_cycle_test.sh 0` hit it (`times`
  was declared but never set; now `=()`). shellcheck findings are unchanged
  (4), but only with SC2329 off in `.shellcheckrc`: inside a group it flags
  functions called through `trap` or `"$@"`. The scripts ran through short
  paths: usage, `run_all --only nothing`, a 0 s soak, 0 AP cycles,
  `testwatch --once`, `dev.sh admin status`, net
  `--only docs,fatal_sites`.
  The dead-counter audit, 2026-11-05 (dominic's pick): net's 113 counters
  (NetCountersT + the Cyw43/Tc6/W5500 Health tables) all have an increment
  except the radio's `fw_download_retries`. A refused firmware or NVRAM block
  restarted the chip and only `chip_restarts` said so; now it is counted too.
  Proven by a new host test, dominic's pick "count it + bring-up fake":
  `test_cyw43_restart` runs Cyw43Raw from power-on to the ARM start on a gSPI
  model of the CYW43439 (`Cyw43Harness.hpp`, datasheet-cited). The firmware and
  NVRAM arrive byte for byte. That test found a second bug: **the restart
  backoff never waited**. `restart()` set it as `powerOff`'s deadline and
  `powerOff` overwrote that with its own 20 ms, so a chip failing in a loop
  came back every 20 + 250 ms, and `restart_backoffs` counted waits that
  never happened. By the code, the `restart_backoffs 2` of the role-switch
  runs above were such counts. Fixed as the driver's comment intended:
  - the first restart stays off 20 ms;
  - each one that follows before the chip comes up stays off 200, 400, 800,
    ... ms, up to 10 s;
  - an access point that comes up now resets the backoff, as an associating
    station always did.

  On HEAD the test fails 6 of 39 checks (download retries 0; off 20/20/20 ms).
  With the fix: 39/39, net unit 56/56, tidy and docs clean, `wifi_sanitize`
  and `wifi_release` build warning-free. On the board, once the Pico 2 W's
  probe was free: `devcheck.sh wifi_release_log --skip-host --only switch,ap`
  ALL GREEN on release_log and sanitize (switch 18/18, ap 26/26 each), UB 0,
  `fw_download_retries` never moved. The sanitize log shows the backoff
  working, measured from each restart to the chip's next "test pattern ok":
  | restart | logged wait | measured | expected (off + 250 ms) |
  |---|---|---|---|
  | 1-3 | 20 ms | 270-272 ms | 270 ms |
  | 4 | 200 ms | 451 ms | 450 ms |
  | 5 | 400 ms | 652 ms | 650 ms |
  | 6 | 800 ms | 1050 ms | 1050 ms |

  - Restarts 1-2 are the two role switches. The access point that came up
    between them reset the backoff, so the second waited nothing.
  - Restart 3 waited nothing too, because the station had associated just
    before it.
  - Restarts 4-6 came from the suite's join to a network that does not exist;
    the sixth is the fallback to an access point, which now comes up about
    0.8 s later than before.

  `restart_backoffs` 3, the ones that waited.
  The audit as a check (dominic's pick): net `tools/check_counters.py`, the
  `counters` step of `test/run_host_checks.sh` (so in CI, ~2 s). A row passes
  when it is incremented directly, through a positional `return Health{...}`,
  or as a by-reference argument the callee increments. It also fails a
  counter without a row. It fails, naming the counter, on five mutants: net
  before 498350a (`tcp_connections_accepted`), HEAD's Cyw43Raw
  (`fw_download_retries`), `offer()` without `++dropped`, Tc6 without its
  `excessiveCollisions_` count, and a deleted `xcol` row. It passes from a
  lone copy of net.
  A fresh profile, 2026-11-05 (dominic: back to speed). `release`, EDU, 10 s
  per mode: upload 22.71, download 19.62, echo 10.44, UDP download 26.85
  Mbit/s (0 loss), the same as the end of 000016. Loaded profiles have a new
  top: the SysTick clock read (`rawNow`, `pairReading`, `joinHalves`,
  `OverrunCounter::load`) at ~40 % of samples, 51 % under UDP download. That
  is the DMA wait 000016 measured, seen through its loop condition:
  `processCommandQ` reads the 64-bit clock on every pass while a transfer is
  in flight. `now()` is about 3.4x the rest of a pass (~50 cycles), so a
  cheaper check would notice a completion ~0.1 us sooner: under 1 %, not
  worth a change. The link is bus-bound at the 41.67 MHz the PL022 can sample
  on this wiring (50 MHz closed in August).
  **A PIO master gets past that** (dominic's pick, feasibility first):
  test_examples `208_w5500_pio_spi_probe` on this board. It drives the eth_*
  pins from PIO0 and samples MISO at several points of the bit, with the input
  synchroniser on and off. At 150 MHz every variant read VERSIONR 200/200 and
  a 264-byte pattern 0/2640 wrong at 25, 37.5, 50 and 75 MHz, and writes at
  50 MHz were byte-exact (sanitize, 0 UB). MISO changes about 14-18 ns after
  the falling edge as the PIO sees it.

  At this firmware's 250 MHz the practical rate is 62.5 MHz: 4 cycles a bit
  and 8 ns halves, above the chip's 6 ns TWH/TWL, which 3-cycle 83.3 MHz is
  not. That is a third less bus time per frame. UDP download is two-thirds
  bus, so the estimate is up to ~+29 % there and ~+20 % on TCP, before the
  new master's own per-request cost.

  What a driver needs: a PIO Hw half for the queued SPI master (QueueCore),
  with DMA both ways and CS, at 62.5 MHz, its sample point chosen from a
  sweep at 250 MHz.

  **DONE the same day (dominic's pick, "build the PIO SPI driver").**
  chip_rp_common `PioSpiQueued.hpp`: SPIQueued's front and QueueCore over a
  PIO hardware half and two DMA channels. Mode 3 at clk_sys / 4. Each bit is
  sampled during the next one, 5 or 6 machine cycles after its falling edge,
  chosen at compile time from `misoRoundTripMin`/`Max`: 6 = 24 ns here
  (HWConfig.hpp `EthPioSpiConfig`, 14..18 ns from the probe). No separate
  sweep at 250 MHz was needed: the window from the probe's round trip put
  the sample in the middle, and the battery agrees.

  Its rules:
  - The machine waits for its go on IRQ_FORCE, so any FDEBUG TXSTALL or
    RXSTALL inside a frame is reported as an overrun (failed, never wrong).
  - The polled path loads every machine frame whole, at most four bytes.

  `SpiW5500Config` (the PL022 setup) is deleted; its history is in section 5
  and git. Example: test_examples `209_pio_spi_queued` (150 MHz, 37.5 MHz,
  sample 5).

  Two bugs on the way:
  - An explicit `pull` after `mov osr, null` is a no-op with autopull on.
    X became 0 and every frame ran on; found by driving one frame by hand
    through the printer.
  - At 250 MHz the polled path's 3-frame preload left the CPU (sanitize) to
    feed the fourth byte too late: TXSTALL, every bring-up request failed.

  clang-tidy also caught `SupportsWide`: QueueCore reads `supportsWide`, the
  kvasir_devices QueueHw.hpp comment had it wrong (fixed).

  `release`, 2 x 10 s, against the PL022 the same morning:

  | mode | PL022 41.67 MHz | PIO 62.5 MHz | change |
  |---|---|---|---|
  | upload | 22.71 | 26.80-26.83 | +18 % |
  | download | 19.62 | 24.61-24.64 | +25 % |
  | echo | 10.44 | 13.46-13.47 | +29 % |
  | UDP download | 26.85 | 39.43-39.45, 0 loss | +47 % |

  `devcheck.sh release_log` (with its sanitize pass): ALL GREEN, sanitize no
  UB. The usual skips: t1s, dhcp-client, slaac. `drv.spi_overruns` 0; only the
  fault suite's injected `spi_wedge`/`cmd_q_stall` moved their counters.
  All wired targets and wifi_/t1s_ sanitize build warning-free.

  Host test since (dominic's pick): chip_rp_common
  `tests/pio_spi_program_test.cpp` covers the program and the sample-cycle
  choice, moved into `pio/PioSpiProgram.hpp`, which needs no chip. It runs
  the assembled words cycle by cycle for both lags and frames of 8 to 12112
  bits, and checks the edges, the 2/2 duty, MOSI on the falling edge and
  every bit's sample point. The lag choice has fixed points, the two
  refusals among them. Mutant-checked: a longer tail and a 3-cycle bit both
  fail it. The conformance trees (rp2040, rp2350, both gcc) instantiate the
  driver, its half and its front, and compile both headers alone.
  chip_rp_common ctest 33/33, tidy clean.

FIXED, the radio received corrupted frames. Echo scenarios on `wifi_sanitize`
(`full-duplex`, `integrity`, `lossy-link`) returned corrupted data at times; a
plain 4 MiB TCP echo dropped 14-19 (`release_log`) / 23-33 (`sanitize`) of ~4000
received frames for a bad checksum - never on the W5500 board, and the same with
net's committed version. Ruled out first: the bus clock (31.25 MHz as bad as
41.67), netem, the chip's own error report (gSPI interrupt bits, CYW43439
datasheet Table 6: never set), the IP patch.

Found with PIO instrumentation (dominic's pick): per F2 read, FDEBUG.RXSTALL plus
a repeated-word check - 82 stalled reads of 8337, 30 of the 35 bad frames among
them. Interrupts masked around each run: 0 stalls, 0 drops in 3 x 4 MiB. A stall
forced at word 100 and the counter pattern decoded in the driver showed the bits:
bus word 104 (the one in the shift register while the FIFO held 100-103) came
back `...01000010` instead of `...01000011` - its LAST bit replaced by the next
word's first. The fast program's `in pins, 1 side 0` autopushed: stalled on the
full FIFO it had already driven the falling edge (side-set fires on the first
cycle of a stalled instruction) but kept sampling until the push went through
(RP2350 datasheet 11.2.5), by when the chip had put out the next bit. "One word
replaced by its predecessor" was the counter pattern: an odd counter losing its
low bit equals the one before it.

Fix (net `Cyw43PioSpiProgram.hpp`, `Cyw43PioSpi.hpp`): no autopush; `push iffull
block` as its own instruction on the clock-low half, after the sample; the
halves padded with delays at divider 1, `h` PIO cycles each (the chip wants a
45..55 % duty, Table 42, so the extra instruction cannot just lengthen one
half): 250 MHz h 3 = 41.67 MHz, 150 MHz h 2 = 37.5 MHz - the rates are
unchanged. After: 0 `frames_dropped_checksum` in 16 MiB `release_log` echo and
16 + 12 MiB `sanitize` echo (UB 0), 5733 forced stalls at word 100 with 0 drops
(the same forcing broke 4 of 6 runs before), host `TcpInCsumErrors` 0.
`release`, 3 x 10 s, committed driver -> fix:

| | committed | fix |
|---|---|---|
| upload | 17.33-17.41 | 21.66-22.50 |
| download | 22.06-22.35 | 21.61-22.76 |
| echo | 10.30-11.91 | 12.45-12.89 |
| UDP up / down | 19.98-19.99 / 28.50-28.89 | 20.00 / 28.66-28.92 |
| `frames_dropped_checksum` over the set | 582 | 0 |
| `tcp_out_of_order_dropped` | 2891 | 0 |

The fix's set shows device retransmits (~30 SACK, ~46 dup ACKs) the committed
one did not: all from `echo` (download alone 0, twice), the host saw no checksum
error - air loss with both directions busy, not the transmit path (its waveform
is the same: `out side 0 [h-1]` / `jmp side 1 [h-1]` at divider 1 = the old
2-cycle loop at divider h).

test_examples on the same board (149 LG2 P1b): 73_wifi_blink 5 boots, firmware
started at 457.4-458.1 ms, UB 0; 74_wifi_scan `1 networks (34 heard, 10 hidden)`
per sweep (README: 6 of 14); 26_net_hello never joins "chaos" (`join failed
(timeout)`) - while the wiznet radio image joins it on the same board, and the
CYW43 driver's code is unchanged from HEAD. Then, dominic's pick:

- **74's one network is right.** The host's own Wi-Fi (`nmcli dev wifi list`)
  hears only "chaos" too: 10 BSSIDs, 5 of them on 2.4 GHz, the CYW43439's only
  band. "heard" counts every escan report (each BSS several times), the table
  is deduplicated by name; the README's 6 were somewhere else. wiznet's own
  `portal scan` says the same (1 of 24, 4 hidden).
- **26 never joined because of the PIO corruption above**: the WPA key
  exchange runs over received frames, and at 150 MHz under `sanitize` a wrong
  bit hit every attempt. With the fix it joins (sanitize, 3 + 3 + 1 boots).
- **The two `ioctl timeout`s at every boot (both images) were WLC_DOWN and
  WLC_UP** - the warning now names the command. Their replies have no payload,
  a frame of exactly the SDPCM and CDC headers, and the control parser's bound
  `headerLen + CdcHeader::size >= size` refused that as a bad header, so both
  waited out 500 ms (still with 3 s). Fixed (`>`), host test
  `test_cyw43_ll_control` (fails 3 of 8 on the old bound; it also showed that
  `Cyw43Ll.hpp` was not self-contained: `<algorithm>`). "chip ready" 1.69 ->
  0.72 s (wiznet), 1.75 -> 0.78 s (test_examples), `drv.ioctl_timeouts` 0.
- **The first join, measured again** (see "Known, benign" below): the
  chip reports WLC_E_AUTH status 2 (timeout) ~3.2 s in - and authenticates on
  its own ~7 ms later, keyed 60 ms after that. The driver's rejoin threw that
  away: 1 s `pmkDelay`, a fresh `setSsid`, another ~2.9 s of scan, associated at
  7.9 s, link at ~9.0 s (6/6 boots). Waiting instead (experiment, 8 boots): link
  4.9-5.2 s, but 13.6 and 30.5 s in two boots after the chip's own retry - the
  first DHCP exchange went unanswered, and the client resent only after 8 s,
  then 16 s. That was a second bug: the client waited `retry` for the answer and
  then `backOff` waited another `retry` before resending - twice RFC 2131 4.1's
  4 s, 8 s, 16 s between transmissions.

  FIXED (dominic's pick, "let the chip finish + 4 s DHCP"): `Cyw43Raw` keeps
  waiting on auth status 2/5 (`joinWait`'s 8 s deadline still guards);
  `DhcpClient`'s wait for an answer is the retransmission delay
  (`awaitResponse`: retry +-1 s) and a timeout resends at once (`backOff`),
  pinned by `test_dhcp_client` `testRetransmissionsFollowRfc2131` (fails on
  the old double wait). `sanitize`, 12 boots each:

  | | before | after |
  |---|---|---|
  | test_examples 26 link up | 9.0-9.1 s (10.0 with the ioctl timeouts) | 4.86-5.15 s in 10, 8.36 / 10.03 s in 2 (one DHCP resend each) |
  | wiznet `dhcp: bound` | ~9.0 s (9.96 with the ioctl timeouts) | 4.81-5.11 s, all 12 |

  Auth status 2 came on every other boot (6 of 12 on both images, strictly
  alternating), never a failed join, UB 0. `net_dhcp_client.py` 13/13 on the
  radio (NAK -> rediscover 0.1 s); the wired board (`sanitize`, EDU) lost its
  first DISCOVER after link-up as before and was bound at 6.2 s (resent 3.5 s
  later; the old schedule ~8.7 s).

## 000016. 2026-11-04: profiled per traffic mode - two sizings were the real limit, then the per-pass costs

dominic: "profile and analyse the net code and find ways to make it faster and the
code better maintainable". `release`, W5500 board on `EDU`, 3 runs of 10 s each:

| | 000015 end | + sizing, slot reset, accept | + idle buffers, keepalive, fault check | final (all of it) |
|---|---|---|---|---|
| upload | 20.3-20.7 | 22.21-22.29 | 22.47-22.57 | 22.79-22.94 |
| download | 14.5 | 18.61-18.76 | 19.19-19.26 | 19.13-19.21 |
| echo | 8.8-8.9 | 10.04-10.06 | 10.25-10.26 | 10.31-10.33 |
| UDP download | 24.4-24.6 | 25.09-25.10 | 27.21-27.25 | 26.60-26.70 (26.72-26.80 with the DMA fill byte in RAM, 0 overruns) |

**The PC profile could not have found the biggest two.** Under load it is
45-68 % spinning on the frame DMA; the counters, diffed around one run per mode,
said why the link was slow:

- Upload: `tcp_out_of_order_parked` +334 in 10 s. The W5500's 16 KiB RX ring holds
  10 full-size frames (1514 B + the 2-byte MACRAW length); a 16384 window let the
  peer have 11.3 segments in flight, and whenever the loop fell behind, the chip
  dropped the eleventh. `rxBytes` is now derived from the ring (14480): +334 -> 0-16,
  upload 19.97 -> 21.44 with only this changed.
- Download: 1228 B per segment and the host ACKing every one. An 8192 send ring is
  under six segments: one ring per round trip, the remainder held by Nagle.
  16384: +26 % download, segments full (1444 B). 24576 measured 18.55-18.68 / echo
  10.29 and was not taken (one connection's pair would be 20 of the 32 arena
  blocks). The host still ACKs every segment (`ss -ti`: 6288 data segments in,
  6186 ACKs out) - its choice, and an RX chain per ACK here.

Then the fixed per-pass costs (net), each with a test or a counter that shows it:

- `Tcp::service()` reset every closed, released slot on every pass (40 % of an idle
  pass): now once (`pristine`, cleared by `alloc()`). `alloc()` also resets a slot
  freed earlier in the same receive batch, which used to inherit RCV.ADV and offer
  65535 in the next SYN-ACK (test_tcp_options, mutation-checked).
- `accept()` swept 20 slots per listening port per pass for nothing: skipped until
  a handshake completes (test_tcp_options, mutation-checked).
- mDNS, DNS and `UdpSocket::drain<N>` zeroed a 512 B buffer every pass before
  asking whether a datagram waited: `pending()` first.
- `keepalive()` divided a 64-bit tick count per connection per pass: compared in
  clock units now. `FaultInjectorT::armed/fire` inlined (~1 % of every loaded
  profile, nothing armed).
- Here: `Telemetry` read the whole painted stack (344 KiB, ~2 ms) every 500 ms;
  `PaintSweep` reads 8 KiB per tick, and the first report arrives after ~20 s
  (agreed with `status`'s exact `stack_used`, 20984 B). Same for core 1 in `dual_`.

Idle `loops/500ms` (`release_log`): 2446 (000015 before) -> 4324 -> 4944.

The faster loop broke one test, not the driver: `faults/cmd_q_stall` failed 3 of 3
("drv.cmd_q_stalls did not move"). Its count is in poll passes, a stalled pass is
now ~16 us (100000 consumed in under 1.7 s), so 4000 lasted ~66 ms and the queue
recovered before the 250 ms watchdog looked. 40000 in `net_faults.py`: 3 of 3 pass,
`drv.cmd_q_stalls +1` each.

Two things the final measurements taught, both about placement:

- **SPI overruns depended on where code and data land - root cause found and fixed.**
  The same source measured ~105 `spi_overruns` (each a resync) per 15-run set with
  one new member in Telemetry, 0 without it, 7 after an unrelated `always_inline` -
  TCP 3 % lower in the bad layouts. The polled path cannot overrun (flow-controlled);
  the DMA path's fill byte could: a read's TX side is QueueCore's `fillBytes`, which
  as a `const` lived in flash (0x1001ae94), so every frame was a DMA read through
  the XIP cache, and a miss stalls the WHOLE DMA, the RX channel too (RP2350
  datasheet 4.4.3) - RX FIFO overrun, a dropped byte, the transfer waits for it
  until its timeout fails it (0e's "wedge", the 7-147 per set of 000015 and the
  ~100 per battery of mode 3 in August). `fillBytes` now in RAM (kvasir_devices):
  the ~105 layout 0, the final one 0 (was 7); final set upload 22.88-22.96,
  download 19.06-19.17, echo 10.31-10.33, UDP download 26.72-26.80, no overrun.
- `Ipv4Layer::writeHeaders` (net, the dedupe of four header writers) as a call
  cost UDP download 25.2 -> 26.6 Mbit/s against the inline writes on the
  zero-copy path; `[[gnu::always_inline]]` gives both.

Battery on the final code: `release_log` ALL suites green except `faults` (above,
fixed) and the known `slaac` skip; `sanitize` ALL GREEN, run twice, the second time
with the printer attached across the suites' reboots: no `UB:` line, 0 reports.

Still open, measured: UDP download is two-thirds bus now (68 % of samples in the
DMA spin); the queued master's per-request overhead (`submitBus` -> `QueueCore` ->
`transferPolled` -> callback) is ~12 % of all samples under load, a quarter of the
CPU work, with 5 requests per sent frame (payload, TX_WR, SEND, IR read, IR clear)
- Sn_CR (0x0001) and Sn_IR (0x0002, write-1-to-clear) are adjacent (datasheet 1.1.0,
4.2), so SEND and the IR clear could be one request; untried. **Done the same day
(000017): `txCommitStaged` writes both in one burst, 4 requests per frame, UDP
download +4.5 %** (`test_w5500_raw`, `staleSendOks`).

## 000015. 2026-11-03: the queued SPI master on the board - two -Oz costs fixed, the dual image repaired

The first board run of the W5500 driver on `SPIQueued` (LG2 P2a: one request per
access, the header as the request's command, resync at once on a failed request),
on the W5500 board now on the `EDU` probe. No A side was built (dominic: test the
current state, improve where slow); the yardstick is 000013's same-board numbers.

Battery (`devcheck.sh release_log`, sanitize pass included): ALL GREEN, no UB, the
known `slaac` skip. One harness fix on the way: `net_services.py` built
`tools/slook_query.cpp` against `~/repos/slook`, gone since the checkouts moved;
it now finds slook as CMakeLists.txt does (`$SLOOK_ROOT`, else `../slook`).

**UDP download was 13-17 % down** (release 21.8-21.95 Mbit/s against 26.4 in
000013), TCP within drift. `kvasir_bench.py profile` found two fixed costs, both
`-Oz` code in `net`:

- `allocateZeroed()` (every 1024-byte datagram of UdpSourceService) used
  `std::ranges::fill`, which `-Oz` keeps as a byte loop in flash - 6.8 % of all
  samples. `std::memset` now: UDP download 22.85 -> 24.2 (release_log).
- An IDLE profile showed 47 % of every service pass in `Tcp::service`
  re-resetting 20 clean connection slots: `HybridRxQueue::dropPackets()`
  move-assigned an empty `Packet` into each chunk, two out-of-line calls each.
  It now skips empty chunks (same state): idle `loops/500ms` 2446 -> 4324,
  UDP download -> 25.0.

`release`, 3 runs each, before -> after: upload 19.0-19.6 -> 20.3-20.7, download
13.8 -> 14.5, echo 8.57 -> 8.8-8.9, UDP download 21.8-21.95 -> 24.4-24.6, UDP
upload 20.0 (the pacing). Still OPEN: the per-pass `State{}` reset of every idle
slot (`memset` + `resetState`, ~27 % of the now shorter idle pass), and the
~205 us per datagram the core spins through the frame DMA (000013's overlap prize).
**The `State{}` reset: closed 2026-11-04 (000016).** `Tcp::service()` resets a closed,
released slot once (`TcpConnection::pristine`, cleared by `alloc()`), not on every
pass; `test_tcp_options`. The DMA spin is not closed by it.

**The dual image did not work at all** (built since LG2, never run): bring-up
fine, then every DMA transfer "spi0 transfer of 3 frame(s) lost: 2003 us", no
ping. `Spi::turn()` ran in core 0's loop while core 1 owns the bus; the queued
master's lock is one depth counter over the CALLING core's PRIMASK, so the
interleaving left core 1 masked for good. `turnEthBus()` is now in netMain (the
owning core) and gone from core 0's loop. `dual_release_log` ALL GREEN;
`dual_release` 3 runs: upload 22.1-22.5, download 15.5, echo 9.3-9.4, UDP
download 25.9 - each above 000013's dual numbers.

Fault soak, 10 min each, `spi_wedge` / `cmd_q_stall` alternating
(`net_faults.py -t ... --skip-reboot`): `sanitize` and `dual_sanitize` 23/23
each, counters moved by exactly the injected faults (dual: one real overrun
besides), UB 0. test_examples 26/28 (`build_pico2`, the same pins) run on this
board too: two fixes there - net's formatter for `SubnetMask`/`Gateway`
(logged as `@TYPENAME(...)`) and LinkWatcher logging at link-up, before DHCP. Under TCP upload the master fails a few
requests per second at times (RX FIFO overruns in mode 3, 0e's old wedges, now
resynced at once instead of after 5 ms): 7 to 147 per 15-run set, throughput
not affected. One unexplained reboot of the release image while idle (counters
back to 0, crash records empty, CHIP_RESET HAD_RUN_LOW - also what a flash
leaves); not seen again.

## 000014. FIXED 2026-09-04: `reboot` from core 1 parked core 1 in the bootrom

Two device tests failed on every `dual_` image and on no single-core one:
`faults/reboot-under-load` and `services/mdns/conflict-cleared-by-reboot`, both
of which end with the admin `reboot` and wait for the device to come back. It
never did, and the pre-change dual image from the morning failed the same way,
so it was not the compile-time-check work.

What it was, halted through the probe after a `reboot` (no reset, `h` + `regs`
on each core): core 0 at `main.cpp:383`, its watch loop, VTOR the flash table,
`PSM.DONE` = 0x01FFFFFF; core 1 at PC 0xDA with SP 0xF0000000, R4 = SIO base,
R7 = VTOR - the bootrom's `wait_for_vector` holding pen. The admin service runs
on core 1 in the dual build, and `RebootCommand` fired
`SystemControl::SystemReset`, i.e. AIRCR.SYSRESETREQ. On the RP2350 (and the
RP2040: datasheet 2.4.2.9, pico-feedback #329) that signal is a warm reset of the
core that writes it and of nothing else: core 1 went back to the bootrom, core 0
kept watching a partner that was gone, and the network - which lives on core 1 -
was simply switched off. On the single-core image the same write happens to
work because the one core re-runs the bootrom and `FirstInitStep` puts every
peripheral back into reset by hand; it was never a chip reset there either.

The fix is `Kvasir::Bootrom::reboot()` in `chip/rp_common/BootromReboot.hpp`: the
bootrom's own `reboot()` (datasheet 5.4.8.24, the pico-sdk/picotool path, which
also switches POWMAN off clk_ref before the clock generators reset) with a raw
watchdog trigger as the RP2040 path and fallback. Both cores and every peripheral
restart from the bootrom; `PM::resetCause()` says `watchdog_timer`.
`RebootCommand` and the USB reset interface use it; `SystemReset` keeps its
Cortex-M meaning and a comment saying what it is not.

Measured on the W5500 board, `dual_release_log`, printer attached (it survives
the reset and logs the new boot banner 0.4 s after `admin: reboot requested`):

| | before | after |
|---|---|---|
| `reboot` from the admin port | never back (core 1 in the bootrom) | down 0.9 s after the reply, serving again 10.4 s later |
| `faults` | 10/11 | 11/11 |
| `services` | 36/37 | 37/37 |
| single-core `release_log` `reboot` | back after 9 s (core-only warm reset) | down 0.9 s, serving again 11.2 s later, `Reset cause: watchdog_timer` |

Two things worth keeping: a `reboot` that "works" on one core and not the other
is the signature of a core-local reset, and the halt-and-read-both-cores probe
session cost ten minutes where the A/B of images cost an hour. The bench also
grew a second J-Link the same day; `docs/WORKFLOW.md` §5 has the `JLINK_PROBE`
story.

## 000013. DONE 2026-09-04: the network on core 1 - and the one number it lost

The first user of the SDK's multicore support outside the display demo: a
`dual_` target family (`USE_DUAL_CORE`, `CORE1_STACK_SIZE 48k`) that runs the
whole network body (`netMain()` in `main.cpp`: driver, stack, services, admin
port, LED, telemetry) on core 1 and leaves core 0 the ADC, the log and a
heartbeat watch. What differs from the wired build is listed in
`src/ApplicationConfig.hpp` next to the two Startup lists: TIMER0 for the clock
(SysTick is per core), the SPI's DMA channels on `DMA_IRQ_1` in core 1's NVIC
and the ADC's on `DMA_IRQ_0`, four RTT up buffers (channels 2/3 are core 1).

Measured on the W5500 board, `net_test.py -t -m all --api both` and
`net_robustness.py --api both`, same afternoon, same cable:

| | single-core `release_log` | `dual_release_log` |
|---|---|---|
| throughput / robustness | 22/22, - | 22/22, 24/24 |
| echo nocopy/copy | 8.76 / 8.64 Mbit/s | 8.65 / 8.57 |
| upload | 18.96 / 20.19 | 21.41 / 20.86 |
| download | 14.01 / 12.69 | 14.26 / 12.91 |
| UDP download | 26.41 / 27.95 | 23.36 / 24.96 (21.6 / 22.8 before the queue change below) |
| UDP echo loss | 35 / 37 % | 41 / 42 % |
| spi_wedges over the battery | 38 | 21-64 |
| core 1 stack high-water | - | 21.7 KB of 48 |

Two things learned on the way:

- **A core that busy-waits costs the other one.** With core 0 spinning on
  TIMER0 between heartbeat checks, UDP download was 19.7/21.3; with a `wfi()`
  in that loop (woken by the ADC's DMA completion every ~20 ms) it is
  21.6/22.8. Both cores fetch from one flash through one XIP cache and share
  the bus. Anything core 0 does in this variant should sleep between turns.
- **The five "TCP listener could not be opened: out of TCP listener slots"
  lines on every boot were false**, single-core included: the drivers refuse
  `tcp_listen()` until `ready()`, every service opens its port at construction
  a second before the link is, and the pool reported the refusal as a full
  table. `TcpConnectionPool::Port::open()` now leaves the streak alone while
  the driver is down and `failure()` says `BindFailure::not_ready`; the
  listener registers on the first pass after `ready()`, as it always did. The
  boot log is quiet again.

The UDP download gap (21.6 vs 26.4 Mbit/s, the one path that is purely "how
fast can this core stuff frames into the W5500"), half closed: the W5500
command queue is on that path, many commands per frame, and in a multicore
build `Atomic::Queue` defaults to a `dmb` per push and pop. Both ends of that
queue are the same core's thread and interrupt whichever core it is, so it now
names `Atomic::SyncSignal` explicitly (`W5500_raw.hpp`): 23.4/25.0 Mbit/s,
echo unchanged. OPEN, the rest of it (~2.5 Mbit/s): TIMER0's three APB reads
per `Clock::now()` against SysTick's one register, and XIP contention from
core 0's wake-ups every 20 ms. Neither measured.

Not done, on purpose: relaunching core 1 after a stall. `netMain()` keeps its
`Node` in a function-local static that a re-entered `core1Main` would meet
half-constructed; the SDK has the hooks for it (`primaryPrepare`,
`SecondaryCore::reset()`), the application does not yet.

## 000012. DONE 2026-08-30: the socket API uniformity pass - Tick everywhere, one Datagram, ports that service themselves

The proposal and its nine rules are `docs/NET_API.md`; this is the record
of what it cost and what it found. Four steps, each landed with all twelve
targets warning-free and the host checks green; three repos touched
(kvasir_devices, this one, and `slook`, whose `kvasir_net.hpp` turned out to
be a fourth consumer of the handle API that no inventory had listed).

- **Tick, not now.** `Net/Tick.hpp`; `ServiceGroup` accepts one shape.
  The carve-out that kept `now` on library components ("that is how the
  host tests inject time") was false: `FuzzClock` IS the stack's Clock, and
  `KvasirFuzz::tick()` builds a Tick from it. 13 library components, 14 app
  components, 16 test files migrated; `connect/open/lookup/start` lost their
  `now`. What keeps `now` is what the stack's own `service_slow` drives
  (DhcpClient, Dhcpv6Client, Slaac, RouterAdvertiser, TcpLayer,
  NeighborCache) - they produce `Tick::ready`; a Tick there is circular.
- **Names.** Raw handle `UdpPort<Stack>` -> `UdpSocket`; the self-binding
  `UdpPortBinding` -> `UdpPort<Eth>`; `Port::listen()` -> `open()`;
  `tx_free_space/rx_free_space` -> `send_space/receive_space`;
  `TcpStream::open()` (Established|CloseWait) replaced three
  "not established(): CloseWait..." paragraphs in LineCommandServer,
  DiagnosticsPage and WifiPortal with one predicate. Forced along the way:
  Udp.hpp's storage class was already called `UdpSocket` -> `UdpSocketSlot`.
- **One Datagram, `port.service(fn)`.** `Datagram{from,to,data,pkt,
  arrived_ns,truncated}` for both paths; the queue stores a slimmer
  `Queued` (64 B, identical to the old slot) so RAM did not move - the API
  type is 88 B and is built on pop. The five UDP services lost their
  `if(!port_.open()) return;` preamble and their second receive loop; the
  mutation that removes `open()` from `service()` fails `test_udp_port`.
- **`SendResult` and `ClientFailure`.** UDP sends say `queued / not_open /
  no_packet / refused`; `refused` is deliberately one value because
  `Ipv4/Ipv6::send` and the ARP/NDP resolve path fold no-route, no-address,
  staging-full and still-resolving into one bool. A no-headroom packet and
  an unregistered socket, both `false` before, are now told apart. Both
  clients share `ClientFailure` (failure() = "was a connection ever held",
  reason() = how it ended) and take `NameOptions{.want_v6}`; three
  mutation-verified tests (`no_packet`, the AAAA lookup, the
  `connection`/`link_lost` boundary).

Verification: host suite 51/51 + 9 fuzz replays, `check_docs.py` clean,
12/12 targets silent after every step; sizes release_log 140240 B text
(t1s), 391656 B (wifi), ramBudget ratchets untouched. Hardware, T1S board
(`devcheck.sh t1s_release_log`): release_log and sanitize passes, 13 suites
pass, dhcp-client/slaac skip as always on that segment. The `services`
suite failed ONCE, in both passes of the first full battery, and its output
was lost to a `tail`; three reruns (standalone, run_all order, and
`devcheck --only services` twice, i.e. fresh-flash) all pass 37/37. Not
reproduced, not explained - filed beside 000010 (raw suite flakes late in a
long battery), and the next full battery should be watched for it. Not
measured: a throughput A/B of the single-shape dispatch (Rule: 3+ runs,
padding sweep - kvasir-net `measuring.md`); the dispatch code is byte-identical
in shape to what was measured on 2026-08-28, but that is an argument, not a
number.

Trap found on the way: the wired `devcheck.sh` flashed the board on the
J-Link and then queried a DIFFERENT board on the wired network, which
answered with an image from 2026-08-22 and failed the identity step. The
identity step did its job; check which board is on the probe first.

## 000011. DONE 2026-08-28: the composability pass - ServiceGroup, and the usability backlog behind it

`docs/API_COMPOSITION.md` went from proposal to implemented the same day; its
backlog section is the itemised record. The short form, all host-tested and
the new mechanisms mutation-verified:

- **ServiceGroup** (`Net/ServiceGroup.hpp` + `test_service_group`): pump
  order, ready gate, link-loss resets and the admin handler list all derive
  from ONE list of references. `Pump::always` replaces three "pumped OUTSIDE
  the ready() branch" comments with declarations on the types
  (reboot/provision/linkState/led/telemetry); `reset_on_link_loss` replaces
  the per-service LinkEpoch preamble in AddressWatch/Slook/Control (resets
  run BEFORE the ready gate, on the not-ready pass that notices the loss);
  `serve_admin(admin, now, extras...)` derives the handler set, extras being
  command-only components listed exactly once. main.cpp rewritten on it for
  all three backends; the mode services hold FunctionRef<ApiMode()> and
  speak the canonical service(Tick).
- **pipe()** (Handles.hpp): the zero-copy echo/relay loop packaged, owning
  the write-view-first rule from TcpEchoService's comment. The mutation that
  reverses the order loses received-but-unforwarded bytes and the new
  test_tcp_transfer case catches it.
- **UdpClient** (+ `Node::udp_client()`, `test_udp_client`, UdpClient.md):
  TcpClient's shape for datagrams - what SNTP and slook each assembled
  privately.
- **TCP listeners report through BindReporter** like UDP binds (BindEvent
  gained `proto` and moved beside BindFailure): a full listener table is a
  log line now, not an unexplained connection refused.
- **The admin `end` terminator is the server's** (LineCommandServer appends
  it, usage line included - which used to go out UNTERMINATED and hold the
  client to the idle deadline); ~20 handler-side copies deleted;
  TextWriter::kv() replaces the three-put line assembly.
- **Guard rails**: validate_config rejects traits-only members in the Config
  (the dhcpServerControl flash-cycle mistake) and requires an explicit
  Traits alias (the silent-DefaultNetTraits two-boards-two-failures trap);
  non-TC6 drivers reject Config::tc6Link; `Traits::ramBudget` turns quiet
  buffer growth into a build error (t1s/wired/wifi budgets set against
  measured 123112/157160/221688 B - a ratchet, like coverage).
- **Port classes are declared by the service** (WifiPortal, DiagnosticsPage,
  CaptiveDns, ControlService) and checked at construction
  (`check_port_class`); compile-time enforcement rejected - the services are
  templates over the very Port type the check would need first.
- **examples/echo_node.cpp**: the minimal application (Node + a pipe() echo
  + ServiceGroup, over the test suite's fake TC6 driver), compiled AND RUN
  by the host checks so it cannot rot.

- **std::apply on the hot path cost a measured 1 Mbit/s.** The first
  ServiceGroup::poll() used std::apply; at -Os the plumbing stayed outlined
  and T1S download dropped 7.8 -> 6.8 (three runs per build; .bss AND .text
  padding sweeps ruled layout out; the hand-written loop restored it, and a
  direct index_sequence fold with [[clang::always_inline]] matches the hand
  loop at 7.77-7.82). The Tcp.hpp lesson again: on this image the inlining
  of the hot path is load-bearing, and "zero-cost abstraction" is a
  measurement, not a property.

Deliberately not done: the remaining service(now) signature migration
(mechanical, the group accepts both shapes) and bundles (wait for a second
application). Rejected again for the record: CRTP mixins, traits presets
(00000y G), std::expected.

## 000010. DONE 2026-11-05: raw suite flaked late in a long battery - the harness's undrained capture socket (fixed 2026-11-04); the ICMP budget has its counters

Seen while closing out the T1S session below; NOT resolved, and whether it
predates that session's changes is unknown (deciding needs clean-HEAD full
batteries, several per arm - it is intermittent).

**Signature.** In a full `run_all.sh` battery the `raw` suite can fail
`port-unreachable-flood` with "no Port Unreachable at all" while
`isn-predict` and `path-mtu` SKIP with "captured 0" - i.e. every check that
OBSERVES device transmissions through the ghost packet socket comes up
empty, while socket-level behaviour in the same run (blind-rst,
keepalive-reclaim, tcp-reorder) passes. Once, on the sanitize image, the
`dhcp` suite failed in battery context instead.

**What is established:**
- isolation always passes (5/5 today: 4-20 unreachables of a 20/s budget);
- full battery failed 2 of 2, `faults,dhcp,slaac,raw` failed 1 of 2,
  `faults,raw` and `dhcp,slaac,raw` passed - so no deterministic pair, and
  probability grows with what ran before;
- it is NOT a leftover armed fault: `fault` reports `none remaining 0`
  afterwards, and net_faults.py's disarm always runs;
- even in passing isolated runs the margin is thin (4 of 20 tokens twice),
  so background drain plus battery-context noise reaching zero is the
  leading theory - but "device suppressed the errors" vs "the errors never
  reached the ghost socket" cannot currently be told apart, because
- **the device has no counter for ICMP errors sent or suppressed.** The
  icmpErrorsPerSecond bucket (2026-08-21 audit, H1) is the one budget in
  the stack with no accounting. That counter pair (v4 AND v6 - the two
  paths drift, see 2026-08-10) is the first thing to add before chasing
  this further; it decides the split above from the device's own log.

Reproduce: `./scripts/run_all.sh <t1s-device>` in full, read the raw
section. Full logs of today's failing runs are in the session scratchpad
and `build/test_logs/20260828T*-raw.rttlog`.

**The counter pair exists since 2026-11-05** (dominic's pick, net):
`icmp_errors_sent` / `icmp_errors_rate_limited` and
`icmpv6_errors_sent` / `icmpv6_errors_rate_limited`. A "sent" error passed
the destination guard and the budget and was handed to IP (parked behind
ARP/ND if need be); "rate limited" means the budget refused it. Pinned by
test_rate_limit (v4: 1000 datagrams -> 20 sent, 980 limited) and
test_icmpv6 (v6, new: 200 -> 20 + 180, 20 frames on the link;
mutant-checked). net unit 56/56, fuzz replay, counters check (117), tidy.

First board reading (W5500, sanitize, one `-t port-unreachable-flood`,
counters diffed around it): 400 datagrams sent, `frames_received` +282,
`udp_dropped_no_socket` +263 = `icmp_errors_sent` +21 + `rate_limited`
+242. So 137 of the 400 never reached the stack: they were lost before
`frames_received`, in the W5500's RX ring under the burst (the chip drops
without telling the host) or on the host's side. The suite saw the 21. UB 0.

What a failing run will now say: `rate_limited` up with `sent` flat means
the device suppressed them; `sent` up means it answered and the capture
missed them; both flat means the datagrams never arrived.

**Closed 2026-11-05: the capture missed them, and that is fixed.** The cause
was found on 2026-11-04 without this entry being named (the "FIXED (the
harness)" paragraph in 000017 above: `raw/port-unreachable-flood`
counted 0 inside the full battery, on the radio and earlier on T1S). The one
AF_PACKET capture socket was never drained. It also received the flood's own
400 outgoing frames, which overflowed its 212992-byte buffer before the
device's replies arrived. The fix was `PACKET_IGNORE_OUTGOING` plus
`drain_capture()` before every test. That is exactly this entry's signature:
every check that watches device frames through the capture came up empty
(`port-unreachable-flood`, and `isn-predict`/`path-mtu` "captured 0"), while
the socket-level checks passed.

The counters now confirm it from the device side. Three full batteries ran
back to back (W5500, sanitize, `run_all.sh --skip raw`, then the raw suite,
with counters diffed around the raw suite). Each was about 18 minutes, and
the batteries were green apart from the usual skips (t1s, dhcp-client, slaac):

| round | raw | unreachables seen | `icmp_errors_sent` | `_rate_limited` | `udp_dropped_no_socket` |
|---|---|---|---|---|---|
| 1 | 23/23 | 21 | +21 | +250 | +271 |
| 2 | 23/23 | 22 | +22 | +257 | +279 |
| 3 | 23/23 | 22 | +22 | +256 | +278 |

- The suite saw every error the device sent, and none was suppressed
  outside the budget.
- Sent plus rate limited equals the no-socket drops exactly, so every
  closed-port drop reached the budget.
- The v6 pair stayed at 0.
- About 125 of the 400 datagrams never reached `frames_received`, in every
  round as in isolation (the W5500's RX ring under the burst).
- `dhcp` and `services` passed in all three batteries. Those are the
  battery-context failures filed beside this entry.
- UB 0.

Not re-run on T1S (where it was seen 2 of 2), because that board was held
by another session's printer. The outgoing-frame half of the cause does not
depend on the interface.

## 00000z. DONE 2026-08-28: the T1S session - runtime PLCA, the two-constraint download cap, and the counters that were never read

The segment ran PLCA end to end for the first time, and the session's real
lesson is methodological: two of its findings were invisible to one-variable
measurement, and two of its bugs were tests that could not fail.

- **Runtime PLCA control.** `Tc6Raw::configure_link()` / `link_options()`
  (generic - the driver stores `decltype(Device::options())` and hands it
  back to the policy; `link_status_register` now takes the current options),
  `link plca on <id> <count>` / `link plca off` on the admin port with the
  RebootCommand deferral (reply first, re-initialise 400 ms later), and
  `t1s_lab.sh plca-hold [total]` so the sticks can leave room for the device
  in the cycle. Host test `test_configure_link_applies_at_the_next_bringup`,
  mutation-verified (begin_reset reverted to `Device::options()` - caught).
- **Why TCP was slow on a clean segment: collision loss.** Under CSMA/CD a
  bulk TCP run IS two talkers (data one way, ACKs the other): the host
  retransmitted ~400 segments per 10 s run, and the device counted 65 fast
  retransmits + 1350 cwnd_limited per download. Under PLCA: zero, and echo
  round-trip went 1.28 -> 4.46 Mbit/s. The Tier 1 contention A/B predicted
  exactly this; the TCP-level confirmation is new.
- **The two-constraint download cap.** With loss gone, download froze at
  6.99 +/- 0.005 Mbit/s. tx window 8->16 KiB alone: +1 %. chunkBudget
  2->6 ms alone: +1 %. BOTH: 7.76-7.81 (+11 %). Two constraints bound the
  same rate; each alone had been measured "no effect" and nearly discarded.
  backpressurePoll 50->10 us was ~1 % everywhere and stays default; budget
  10 ms is flat against 6. Grid at `T1sDriverTraits`, wire-capture method in
  T1S_LAB.md. arena.peak hit 31/32 at 16/16 windows; arena-starvation and
  pool-saturation re-run and pass.
- **The pump is the RX ceiling.** New `drv.chunks`/`chunks_tx`/`chunks_rx`
  counters (counted, so no placement sweep) put one data-path exchange at
  ~70 us against the wire's ~52. That retires the old "batching cannot
  matter" arithmetic - it ignored software cost per exchange - and makes
  multi-chunk transactions the remaining known throughput lever.
- **An accounting counter in a health record poisons the fault channel.**
  The first battery after `drv.chunks` landed logged its movement as
  `UC_LOG_C("driver health: ...")` three times per report interval - the
  "healthy device is silent" property gone, on the instrumented image at
  real cost. `CounterField` now carries an `accounting` flag, the walks
  accept a field-aware visitor, and the ChangeReporter skips accounting
  movement (unit test, mutation-verified). The counters stay on the admin
  port and the diagnostics page, where always-moving numbers belong.
- **Two checks that could not fail, fixed.** net_t1s.py watched
  `drv.footer_parity_errors` etc. - names the device never prints - and
  `.get(k, 0)` turned each into a permanent zero: 8 of 13 watched counters
  were dead while the PASS line claimed them (the stage_overflow/tx_drops
  family again; the suite now refuses a name absent from the dump -
  mutation-verified). And `devcheck.sh` step 6 asked 10.42.0.65 - the wired
  board - for a t1s build's identity; it now finds the t1s board in the
  neighbour table by its MAC.
- **The reflash-under-PLCA trap** is written down in T1S_LAB.md: runtime
  options do not survive reboot, so a reflash under a stick PLCA hold comes
  back CSMA on a PLCA segment and looks like a flash failure. Release,
  flash, re-arm (device first).
- Also from this session, design only: `docs/API_COMPOSITION.md` - the
  composable-features proposal (one canonical `service(Tick const&)`,
  `Pump::always` as a declaration, `ServiceGroup` over a tuple of
  references, bundles as composite services). Three open decisions listed
  at its end; no code yet. (Implemented the same day: 000011.)

## 00000y. DONE 2026-08-22: the convenience layer (Node, TcpClient, the line-text layer)

The second usability pass, after 00000u. The friction left was above the
handles: every application repeated the boot sequence, every TCP service made
two calls per pass, every UDP service carried a three-line log helper, the
outbound connection was hand-assembled, and the admin port's text layer was
application code a second application would have copied. All additive; the
existing API is unchanged and `main.cpp` is rewritten on top as the proof.

- **A. `Kvasir::Net::Node<Eth>`** owns the driver, the `TcpConnectionPool`
  (sized from `Eth::TcpPoolSize`, `static_assert`ed) and `HostServices`; logs
  the footprint; `poll()` pumps driver + stack + host services and returns a
  `Tick{now, ready, link_changed}`. Factories: `tcp(port, class)`,
  `udp(port, class)`, `tcp_client(cfg)`. `test_node`: the ready gate is the
  node's own (HostServices would start on an address alone) - mutation-verified;
  a loss is reported once; the factories listen/bind.
- **F.** `main.cpp` reads the clock from the tick; the `HostServices` and
  `TcpConnectionPool` objects and the footprint block are gone from it.
  327 -> 314 lines, and the part that moved is the part that was copied.
- **B. `Port::service()` accepts first.** One call per pass; the overload
  `service(serve, on_accept)` keeps the "connected from" line (one helper,
  `services/ConnectionLog.hpp`, instead of six copies); `serve_all()` is the
  old no-accept pass. Mutation (drop the accept): 4 checks fail.
- **C. `UdpPortBinding` reports through a `BindReporter` hook** (`BindEvent`
  {port, recovered|failed, failure}); `Node::udp()` supplies the log line, so
  `services/UdpBinding.hpp` and `bound()` are deleted and a UDP service is
  `if(!port_.open()) return;`. Mutation (report every open): 3 checks fail.
- **E. `TextWriter`, `CommandLine`, `LineCommandServer` moved into the
  library**, and the accumulate-until-newline buffer is its own `LineReader<N>`
  so a client can hold one. First host test of the admin server
  (`test_line_server`): a command in two segments, usage from the handlers,
  the truncation trailer, the idle deadline. Mutation on the reader: 3 fail.
- **D. `TcpClient<Eth>`**: connect by name or address, `State` {idle,
  resolving, connecting, established, closing, closed, failed}, `Failure`
  {not_resolved, no_slot, refused, connect_timeout, link_lost, aborted},
  `DnsLookup` held only while unresolved, link epoch checked every pass.
  `test_tcp_client` (red-first, 10 scenarios); four mutants all caught after
  the link-loss-while-resolving test was added - the established case is
  covered by the stack's own abort, which is why the first epoch mutant
  survived. One real finding from the test: after our FIN went out the client
  still said `established`; hence `closing`. `ControlService` now holds one and
  lost `outbound_`, `outbound_deadline_` logic, the greet flag reset, and its
  `reset()`.
- **G. `validate_config<Config>()`** in `NetStack`: `mac` missing / a function
  / multicast / zero, `ipConfig` wrong type, `hostname` missing with DHCP on
  or not one DNS label, `enableDhcpv6` not bool - each a one-line message
  instead of a template diagnostic inside `Dhcp.hpp`. Verified by compiling
  three bad configs on the host. NOT done: a shared `NetCfg` template across
  the three backends - the three structs differ in exactly the members that
  are content (traits, MAC, hostname, pools), and the 700 lines of
  `ApplicationConfig.hpp` are the traits' measurement comments, which is the
  right place for them.

Verification: host suite 48/48 (three new files), docs check clean, the twelve
targets warning-free, `devcheck.sh release_log` on the wired board (see the
session notes below for the numbers).

## 00000w. FIXED 2026-08-21: two harnesses that could not report a result

Both found while trying to measure H6, and both had been in the tree unnoticed
because nothing routine exercised the path that trips them.

**`devcheck.sh` could not verify a `release` build at all.** Step 6 failed
against a device running exactly the right image. `strings` emits a run of
printable bytes and stops at a NUL - and in an optimised build there is no NUL
between the build-identity string and the hex lookup tables beside it, so the
whole-line `grep -E` returned ~980 characters as "expected". `release_log` and
`sanitize` happen to lay out with a separator, which is why only `release` was
affected, and `release` is the target you would reach for to measure anything.
Now anchored on the parenthesised payload with `grep -oE`, compared as a suffix.
Mutation-verified: it accepts the right image and rejects a one-second timestamp
change, a `.dirty` flip, and the other two targets.

**`net_test.py` had three unbounded waits, and one of them ate the result.** An
8-stream echo run of 6 seconds took over 200 s and was killed by the outer
timeout having printed no number at all - which reads as a hung suite rather
than as the congestion measurement it is. The cause was NOT the obvious one:
`await writer.drain()` and the echo-tail loop are both genuinely unbounded and
both are now bounded, but the 200 s was `await writer.wait_closed()`, the last
thing each stream does, flushing megabytes of buffered backlog through a device
that was not draining it. Bounded, the same run takes 7 s and reports
10.46 Mbit/s with 7/8 streams byte-exact.

Two things worth keeping:

* **`-p 1` never hits any of it**, which is why the suite has run clean for
  months. The bug lives exactly where the suite does not go.
* The first two fixes were wrong in instructive ways. Counting bytes *after* an
  early-broken drain undercounts what `close()` still flushes, so the device
  echoes back more than the sender recorded; counting *before* it deadlocks the
  receiver against bytes sitting in the sender's own buffer. And bounding drain
  by "time left until the deadline" makes the last write of every run time out,
  so a healthy 6 s echo reports itself as stalled. The working shape is a fixed
  grace period plus the `stalled` flag the download path already used.

## 00000u. DONE 2026-08-21: the API usability pass (seven points)

The consumer-side review (`main.cpp`, every service, slook, the handles) found
seven things the application paid for on every service and that had each
already produced at least one bug. All seven landed, each behind a host test
that fails on the old code where the change is testable:

1. **The half-close rule lived in every service.** `!established() &&
   !closed() && available()==0 -> close()` was written three times, and
   `ControlService` needed an extra `up_` flag to tell CloseWait from SynSent
   (and held a slot 20 s before it had one). `TcpConnectionPool::Port::service()`
   now finishes a drained half-closed connection itself (`PeerClose::
   finish_when_drained`, default; `leave_to_service` for a reply-after-FIN
   service). `test_connection_pool`: unread bytes keep it open, a draining pass
   moves it to LastAck; mutation-verified.
2. **The link-loss list in `main.cpp` is gone.** Thirteen `x.reset()` calls
   whose omission was silent. `NetStack::link_generation()` counts losses
   (bumped in `on_link_lost`), `LinkEpoch<Eth>::changed()` is the component-side
   half, and every component that holds state learned on a link (HostServices,
   slook, ControlService, AddressWatch, CaptiveDns) asks it in its own
   `service()`. Seven services dropped `reset()` outright because the stack
   already aborts every connection and UDP sockets are port-bound, not
   address-bound. `test_host_services`: five link cycles with nobody calling
   reset(); mutation-verified. `test_link_cycle`: two losses between polls read
   as one change.
3. **DNS lookups own their slot.** `DnsLookup` (from `DnsClient::lookup()`) is
   move-only and releases in its destructor; `done()`/`address()`/`reset()`
   replace the resolve/status/address/release choreography that HostServices
   and ServicesCommand each re-implemented. `test_dns_resolver`: eight dropped
   lookups, slot still free; the destructor mutation fails 9 checks.
4. **`now` is gone from the handle APIs.** `UdpPort::send_to`, `connect_tcp`,
   `Mdns::stop` and the slook server read `Clock::now()` themselves; 23 call
   sites lost an argument and five library functions lost a parameter whose
   only job was forwarding it (slook cached a `now_` member for this alone).
   Found on the way: all three driver `connect_tcp` wrappers DROPPED the
   `timeout` argument, so the connect timeout the audit added was unreachable
   from any application. They forward it now.
5. **Text is a first-class payload.** `bytes_of(string_view)`, `as_text(span)`,
   and `send(string_view)` / `send_to(to, string_view)` overloads; the services'
   `std::as_bytes(std::span{x.data(), x.size()})` and `reinterpret_cast<char
   const*>` are gone.
6. **An empty handle says why.** `BindFailure {port_in_use, no_socket,
   no_listener}` rides in the empty `UdpPort` (`failure()`), on
   `UdpPortBinding`, and `Port::listen_failure()`; `describe()` gives the log
   line its text. "port X could not be opened (out of sockets?)" was a guess
   that covered two different bugs.
7. **Small things.** `accept()`/`take()` register the listener, so `(void)
   port_.listen();` left five services (test: a port opened while the listener
   table was full comes up once a slot frees, with nobody calling listen).
   The raw `tcp_accept`/`tcp_release`/`udp_bind`/`udp_release` are private
   behind the handles - one way to open a connection. `NetCfg` spells its
   members one way: `mac`, `hostname`, `ipConfig` are all values.

Not done, deliberately: the `Net/README.md` rewrite (point 8 of the review) -
it still describes a stack without DAD/MLD or reassembly. That is a docs task
on its own.

## 00000v. FIXED 2026-08-21: one lost NTP reply left the device clockless for 64 s

Found by the sanitizer pass of a routine devcheck: `sntp/sample` failed on the
instrumented image while the triggered exchange straight after it passed end to
end. The device log showed why - `pool.ntp.org` resolved fine, the boot query
went out, no reply came (a public pool server dropping one request is the
ordinary case on a NAT'd bench), and the next query was scheduled a full
`sntpPoll` (64 s) later, against a harness that waited 12 s. Nothing to do with
the sanitizer; it just happened to be the run that lost the packet.

`Sntp.hpp` cleared `outstanding_` at `sntpTimeout` - that part was fixed on
2026-08-12 for the socket leak - but left `next_query_` where a *successful*
exchange puts it. Now an unanswered query is retried from `Traits::sntpRetry`
(15 s, RFC 4330 §10's floor), doubling per miss up to `sntpPoll`, and a reply
resets the backoff. `test_sntp.cpp` asserts the first retry lands at
timeout + 15 s and the second at timeout + 30 s; both failed before the fix.

`net_services.py` now waits `sntpTimeout + sntpRetry + 5` for the boot sample,
i.e. allows exactly one lost reply, and says so in the failure text. The old 12 s
was the harness asserting the network never drops a packet.

## 00000x. MEASURED 2026-08-21: what H6 (the no-shrink receive window) actually does

H6 made `Tcp::receive_window()` advertise the edge we already promised
(`rcv_adv`) when actual free space has fallen below it, instead of shrinking.
RFC 9293 section 3.8.6 requires it, so it stays either way - but nobody had
measured what it does to a running board, and the risk is specific: advertising
more than is free is *precisely* the fault `Counters.hpp:22-27` says
`tcp_rx_window_closed`, `tcp_rx_no_chunk` and `tcp_rx_short_accept` were added
to catch - "a receive queue advertising a window it could not honour, which
dropped segments silently while every existing counter read zero".

Measured with counters rather than throughput, because a counted quantity has no
variance and needs no padding sweep. Two `release` builds, one variable (that
one branch), 8 parallel echo streams for pressure, four bursts each, runs 2-4
compared (identical shape), normalised per 1000 segments received:

| per 1000 segments | H6 ON | H6 OFF | |
|---|---|---|---|
| `tcp_rx_window_closed` | 49.7 - 80.8 | 265.1 - 271.8 | **4.13x fewer with H6** |
| `tcp_window_updates_sent` | 42.4 - 44.6 | 86.2 - 95.9 | **2.09x fewer with H6** |
| `tcp_rx_no_chunk` | 27.1 - 28.1 | 11.3 - 14.9 | **2.05x MORE with H6** |
| `tcp_rx_short_accept` | 49.1 - 53.8 | 38.2 - 45.0 | 1.20x more with H6 |

All four bands are disjoint, so all four are real.

**H6 does what it is for, and it costs what the RFC says it costs.** The window
stops slamming shut - a quarter of all ACKs advertised zero before, now about a
sixteenth - and the window-update chatter halves with it. The price is that the
promise is sometimes not honourable: `tcp_rx_no_chunk` (the queue took *nothing*
from a non-empty segment) doubles. That is not a bug in the fix; it is the
trade RFC 9293 describes, since a receiver that does not shrink must be willing
to drop what it can no longer hold and let the peer retransmit. Keep H6.

**The open question is sizing, not this branch.** The only way to promise a
window and always honour it is for the arena to back the window - and the arena
is already the window budget (see the port-classes work). If the ~2.7% of
segments now dropped outright is ever worth recovering, that is where to look,
not in `receive_window()`.

### The throughput half: no measurable difference

`receive_window()` is called per segment and H6 widened the *acceptance* test
too, not just the advertisement, so the cost had to be measured in the direction
where the device is the receiver - upload, which is also the 12%-layout-sensitive
direction. Padding-swept per kvasir-net `measuring.md`: a
`[[gnu::used]] static volatile unsigned char layout_pad[N]` immediately before
`static Eth eth{}` in `main.cpp`, N in {0, 64, 256, 1024}, both arms, 8 builds,
3 upload runs each, every build flashed through `devcheck.sh` so each number is
provably from the image just built. Placement shift confirmed per build from the
`eth` symbol address, not assumed (`(void)layout_pad;` is not enough - it emits
no access and `--gc-sections` drops the array).

| Mbit/s | pad=0 | pad=64 | pad=256 | pad=1024 | build-mean band |
|---|---|---|---|---|---|
| H6 ON  | 23.24 22.44 22.89 | 23.55 23.51 23.42 | 23.41 23.68 23.50 | 23.28 23.48 23.49 | 22.86 - 23.53 |
| H6 OFF | 22.93 22.98 23.15 | 23.58 23.74 23.78 | 23.79 23.58 23.86 | 23.14 23.56 23.58 | 23.02 - 23.74 |
| `eth` addr | 200552c0 | 20055280 | 200551c0 | 20054ec0 | |

**Bands overlap, so the verdict is "no measurable difference".** Arm means are
23.32 (ON) and 23.47 (OFF): 0.6% apart, nominally in OFF's favour, and smaller
than the 2.9-3.1% each arm moves under padding alone. Anything under ~3% on this
board is placement until a sweep says otherwise, and this sweep says otherwise
in the wrong direction to matter.

The sweep also re-demonstrates why it is mandatory here: `pad=0` was the slowest
build on *both* arms, by more than the arms differ from each other. A single
build per arm at pad=0 would have "shown" H6 costing 0.7%, and a single build at
pad=256 would have "shown" it costing 1.3% - both from the same data, both wrong.

Note for anyone repeating this: those three counters read ZERO under a plain
4-stream upload, across 16 666 segments. That is not "clean", it is "the sink
drains too fast to ever fill". They only move under echo pressure, which is
what makes the zeros above meaningful and would have made a naive upload-only
run report a false all-clear.

## 00000y. CLOSED 2026-11-06 (opened 2026-08-21): the three NetTraits diverge on txStagingFrames

**Closed:** every trait set names its value now - wired and CH390 24, T1S 12, radio 16
(`ServiceSizing services` in `src/NetTraitsWired.hpp` and `src/ApplicationConfig.hpp`) -
and the radio's 16 is a decision: measured against 12 on 2026-11-06 (000018), TCP
unchanged, ~1 % lost on the two modes the board paces itself, kept (dominic). T1S sets
`serviceDatagrams` and `serviceSockets` too. What follows is the entry as written.

Not a claimed bug - a question that deserves a deliberate answer, because it is
the same shape as the arena floor that was missing on the radio.

`ServiceSizing::txStagingFrames` (outbound frame staging depth) is:

| traits | value | where |
|---|---|---|
| `WiredNetTraits` | 24 | `src/ApplicationConfig.hpp:603` |
| `T1sNetTraits` | 12 | `src/ApplicationConfig.hpp:385` |
| `WifiNetTraits` | **16, by default** | no `services` override at all; inherits `BaseNetTraits` (`NetTraits.hpp:301,322`) |

So the wired build got a tuned value, the T1S build got a tuned value, and the
radio - the link with the least headroom - sits on the library default because
`WifiNetTraits` never declares `services`. That may well be correct. It has just
never been decided on purpose, and the last time a wired tuning was not carried
across to `WifiNetTraits` the result reproduced only on the radio.

The same comparison shows `serviceDatagrams` / `serviceSockets` set in Wired
and Wifi but not T1s, which matters less since that board does not exist.

Found with the key-set diff now written up in kvasir-net `traits.md`.
Note the two false positives that check produces if done carelessly - a
line-anchored regex "loses" `.connections` from `WifiNetTraits`, and unstripped
comments turn prose into settings. Both were hit before the numbers above held up.

## 00000z. FIXED 2026-08-21: clangd was blind, and it was a data problem

`WORKFLOW` §7 said for a long time that "clangd diagnostics in this tree are
frequently wrong ... Trust the compiler, not the editor squiggles." True, and
worth root-causing rather than living with, because every tool that reads the
same index is affected - the editor, `clangd --check`, and Claude Code's LSP
tool, which reports diagnostics back after each edit.

Two independent causes, neither of them clangd's fault:

* **This repo's headers had a correct compile command and no prelude.** The
  stack is header-only. `main.cpp` includes `HWConfig.hpp` first, which defines
  `Kvasir::Chip::part`; clangd opens a header standalone as
  `-x c++-header`, so the definition is absent, `core/SystemControl.hpp` fails
  on its first line, and `-ferror-limit` fills the file with cascade noise.
* **The Net headers had no compile command at all.** `build/compile_commands.json`
  has 1368 entries: 12 project TUs, all of them `src/main.cpp` once per variant,
  and **zero** header TUs. Nothing in it mentions `kvasir_devices`, and
  `CMAKE_EXPORT_COMPILE_COMMANDS` was off in `test/unit`, so the one build that
  does compile those headers natively was invisible. clangd fell back to bare
  defaults - no include path, and a standard old enough to reject `constexpr` on
  a defaulted constructor.

Fix: `.clangd` in this repo adds `-include HWConfig.hpp`; `kvasir_devices/.clangd`
points `CompilationDatabase` at `test/unit/build`, and both test CMakeLists now
export it. Both `.clangd` files are checked in (`.gitignore` used to hide them).

Measured with the new `scripts/clangd_check.py`:

| | files clean | diagnostics |
|---|---|---|
| before | 12/38 | 364 (22 files capped by `-ferror-limit`) |
| after | 38/38 | 0 |

Two things worth keeping:

* **clangd's own error count is not a metric.** "All checks completed, N errors"
  counts every error-level log line, and in a header-only stack those are
  overwhelmingly `tweak: DefineOutline ==> FAIL` refactor-availability probes.
  `Address.hpp` reported 64 "errors" while parsing perfectly cleanly. The first
  version of `clangd_check.py` used that number and would have reported a much
  larger and entirely fictional win. Count `[diag_name] Line N:` lines instead.
* **TRIED AND NOT NEEDED: merging the compilation databases.** The plan was a
  `tools/gen_clangd_db.py` that filtered the firmware DB to one variant, merged
  the host DBs, and synthesised a `-x c++-header` entry per header. Two
  ten-line `.clangd` files got to 0 diagnostics without any of it. Do not build
  the merger unless a measurement asks for it.

The exercise also found six real defects the green build was hiding - five
headers that are not self-contained (`AdminCommands.hpp` names `Kvasir::Net::to_text`,
`WifiPortal.hpp` names `CYW43::Security`, `CaptiveDns.hpp`/`UdpSinkService.hpp`/
`UdpSourceService.hpp` name `Kvasir::Net::UdpEndpoint`, `UdpPortBinding.hpp` names
`Kvasir::Net::PortClass`, `Telemetry.hpp` calls `readVbus()`), plus a
`-Wunused-parameter` in `ProvisionFallback.hpp` that fires in the six non-log
variants because `why` is only read inside `UC_LOG_C`. All fixed. The includes
in `main.cpp` are sorted, so a rename was all it would have taken to break one.

## 00000. 2026-08-18: the packet-pool slot-class dedup costs 2 % of download

`PacketPool`'s three slot classes were deduplicated into one `SlotClass`
template (nine operations each written once instead of three times, plus a
zero-count specialization that saves 360 bytes of `sizeof(PacketPool)` -
libc++'s `std::array<T, 0>` is not empty). It costs **about 2 % of download
throughput**. Kept anyway, deliberately; the number is here so it is not
rediscovered as a mystery.

Measured with the layout controlled on BOTH arms, which is the only way this
board can be measured at all (see WORKFLOW "Throughput numbers move with binary
layout"). Same tree, same session, same board, `Packet.hpp` the only variable:

| build | download (Mbit/s, 3 runs each) |
|---|---|
| pre-refactor, pad 0 / 64 / 256 | 16.27 16.14 16.15 / 16.31 16.16 16.17 / 16.26 16.16 16.14 |
| SlotClass, pad 0 / 64 / 256 / 1024 | 15.77 15.83 15.79 / 15.96 15.89 15.87 / 15.93 15.87 15.88 / 15.90 15.87 15.88 |

Five pre-refactor builds span 16.10-16.31, four SlotClass builds span
15.77-15.96, and **the bands do not overlap**. Upload is unaffected (22.4-23.1
either way).

Two things worth keeping from how this was measured:

* **Download is far less placement-sensitive than upload.** The 12 % swing in
  the WORKFLOW table is an UPLOAD number; padding moves download by about 0.6 %.
  So the "an A/B is only trustworthy above 12 %" rule is calibrated on upload and
  is too pessimistic for download - but the fix is to measure the band on both
  arms, not to assume it transfers.
* **Reflashing the same binary reproduces its number**, so an A-B-A repeat across
  two builds controls for nothing. Only a padding sweep separates code from
  placement.

If the 2 % is ever worth recovering: the clearest structural difference is that
each class's free list and count now sit after its own slot storage, so the
small and large metadata are ~56 KiB apart, where they used to be adjacent.
Hoisting the three free lists back into one contiguous metadata block while
keeping the dedup is a ~20-line change and the obvious first experiment on a
banked-SRAM part with DMA contention. Untested.

## 00000a. FIXED 2026-08-19: the device accepted a download and sourced nothing

Root cause: **the shared ring arena was first-come**. A connection whose peer
stops reading grows both its rings to their window, and once every block is
spoken for the NEXT connection to establish gets nothing at all. It is
accepted, it answers pings, and it can never queue a byte - because
`ArenaRing::free_space()` on a queue holding no block IS whatever the arena has
spare, and `reserve()` had already taken what it could and given up silently
with nothing (it was called once, at establishment, and nothing ever asked
again).

### What it looked like

Seen twice in ~30 download runs on 2026-08-18, and a third time in the 8 h soak
of 2026-08-19 (`build/soak/20260819_085200`, cycle 7, the only failed suite run
in 493). The device logs `TCP[8082] connected from ...`, answers ICMP for the
whole window, and sends **not one byte**: `tcp_segments_sent` frozen while
`frames_sent` ticks once a second (the ping replies alone). No FIN, no RST.

The soak run also shows the other half, which had been filed as a separate
oddity: `metrics unreadable after the cycle` two minutes earlier. Same cause -
the admin port is `PortClass::service`, so it reserves nothing at all, and a
full arena leaves it unable to buffer its own reply.

Nothing is exhausted in the counters that report exhaustion: `packet_pool_exhausted 0`,
`pool.small_peak 17/32`, `arena.peak 32/32` - which is not an error, and was
therefore never read as one.

### The reproduction

Deterministic, in three seconds, and the reason this stopped being an anecdote:

    ./scripts/net_scenarios.py 10.42.0.65 -t arena-starvation

Four connections to the echo port that write and never read. The echo service's
send ring fills first, its receive ring behind it, both out of the arena; a
download opened after that gets **0 bytes in 3 s** where a healthy one gets
~3900 KiB, and the admin port stops answering at the same moment. Everything
recovers when the four connections close, which is why every previous attempt
to reproduce it after the fact found a healthy device.

### The fix

Three parts, all in `kvasir_devices`:

* **A starvation floor** (`TcpSizing::arenaFloorBlocks`, `ArenaRing::StarvationFloor`).
  A queue that already holds storage may not take the arena's last `Floor`
  blocks; a queue holding NONE may always take one. `free_space()` applies the
  same rule, so the advertised receive window never promises room `grow()` would
  refuse. Zero keeps the old behaviour for any other configuration.
* **The reservation is retried** (`Tcp::restore_reservation`, called from the
  service pass). Both halves of the guarantee could be missed exactly once and
  never revisited: a connection that established while the reserving cap was
  full was given a reservation of zero, and one that established while the slab
  was empty was given a reservation it could not take.
* `ControlService` now closes its outbound connection when the peer sends a FIN
  instead of holding the slot for the rest of its twenty-second lifetime - see
  00000c.

**The floor is spent, not reserved.** A queue that takes its one block keeps
it, so `arenaFloorBlocks` is "two blocks per connection that must be able to
arrive while the arena is held, one for each ring". Four - one bulk connection
plus the admin port - is what this board ships, and it is a bound, not a
guarantee for any number of arrivals. Two was tried first: the download
recovered and the admin port still could not answer.

### What it costs

Nothing measurable. Same tree, same session, same board, 250 MHz, nocopy API,
`arenaFloorBlocks` the only variable - which is the only way this board can be
measured at all (see WORKFLOW "Throughput numbers move with binary layout"):

| build | upload (Mbit/s, 3 runs) | download | echo |
|---|---|---|---|
| floor 0 | 20.96 21.74 21.95 | 16.57 16.60 16.61 | 9.71 9.74 9.71 |
| floor 2 | 20.97 20.42 21.74 | 16.70 16.59 16.56 | 9.76 9.84 9.71 |
| floor 4 (shipped) | 21.39 20.57 20.95 | 16.55 16.44 16.66 | 9.79 9.74 9.73 |

A single stream cannot approach the floor: its rings cap at eight blocks of
thirty-two. (Against the PREVIOUS image the same numbers read upload 22.2-22.6
and download 15.9 - a layout shift, not this change: it is present in the floor
0 arm too.)

### What is not proven

That the reproduction is the same event as cycle 7 is inference, not
observation: nothing records arena occupancy at an instant, so the soak's own
logs cannot say which connections held the blocks at 08:07:12. What they do
show is the mechanism's whole signature - accepted, silent, `tcp_segments_sent`
frozen, the metrics port unreadable minutes earlier - and the reproduction
produces exactly that signature on demand, both halves of it, from a device
that is otherwise healthy. A counter for "an established connection holds no
arena block" would settle it outright; it needs a latch bit per connection to
avoid counting every poll pass, and has not been written.

### What is left

`scripts/source_stall_probe.py` is kept: it is the tool that puts a rate on the
stall, and it never reproduced it, which is now explained - it opens
connections one after another and never holds the arena. Worth re-running under
fault injection anyway.

## 00000b. 2026-08-18: two small defects found while verifying the above

* **`net.tcp_connections_accepted` reads 0** after a boot that accepted a dozen
  connections - the counter is never incremented on the passive-accept path.
  Same shape as the dead `tcp_resets_sent` found in the 2026-08-16 style review.
  **Closed 2026-11-04** (000017, the arena-starvation run): `Tcp.hpp` counts it where
  SYN-RECEIVED becomes ESTABLISHED (`tcpConnectionsAccepted`), pinned by
  `test_tcp_transfer` `testEveryStepOfAPassiveOpenIsCounted`; on the W5500 board it
  equalled `tcp_syns_received` over 25 runs of the scenarios suite (178 a run).
* **`scripts/net_dhcp_server.py` aborts the whole suite on a v6 precondition.**
  It returns 2 when the host interface has no `fe80::` address, before running
  its seven **v4** tests, which do not need IPv6 at all. A host with IPv6 off
  therefore cannot test the v4 DHCP server - which is exactly what the
  `LeasePool` rewrite touched most. It should skip the `v6-*` tests and report
  them as skipped, not refuse to run. **Fixed 2026-11-23**: the `v6-*` tests are
  left out and listed as `skip` in the summary; the v4 ones run (exit 3 only when
  nothing but v6 tests was selected).

## 00000c. FIXED 2026-08-19: the device as a CLIENT was barely tested, and held its slot

Every suite had the device ACCEPTING. The active open - our SYN, SynSent, the
sequence number for an outbound connection, and the teardown when the peer
rather than the application closes first - had exactly one test
(`active-connect`), which sent fifteen bytes over one connection and closed it.

Seven scenarios now cover it (`scripts/net_scenarios.py`), and writing them
found a defect on the second one:

* **`ControlService` never noticed the peer's FIN.** A peer that hangs up puts
  the connection in CLOSE_WAIT, which is neither `established()` nor `closed()`
  - and nothing looked at that state, so the connection sat there until the
  twenty-second `OutboundLifetime` expired. The device has ONE outbound slot,
  so for those twenty seconds every further `connect <port>` was silently
  ignored, which from the host looks exactly like a device that refuses to
  dial. Fixed by closing when the peer does, with an `up_` flag to tell
  CLOSE_WAIT from SYN_SENT - the two look identical through the handle.

The scenarios, and what each one is for:

| scenario | what it proves |
|---|---|
| `client-bulk` | the device's own connection carries real traffic, byte for byte, in both directions |
| `client-refused` | a RST to our SYN frees the slot; the next dial works |
| `client-peer-closes` | the FIN above - it fails on the old firmware and passes on the new |
| `client-abrupt-reset` | a RST mid-connection frees the slot |
| `client-repeat` | eight dials in a row; the single slot is the leak detector |
| `client-while-busy` | dialling out while the link is saturated |
| `arena-starvation` | 00000a's regression test |

One test-design note worth keeping: the invitation is a single UDP datagram, and
sending it once made these flaky for the least interesting possible reason - a
lost datagram reads exactly like a device refusing to dial. `await_device()`
re-invites until the listener accepts or its deadline passes; the control
service ignores the verb while it already has a connection, so repeating it is
free.

## 0000a. 2026-08-05: slook added - and it depends on UNPUSHED library commits

The device now speaks slook (see WORKFLOW section 5). It works on hardware in
both directions, but the build depends on changes that are **staged and not yet
pushed** in two other repositories. Anyone cloning this repo fresh gets a build
failure until they are.

**`~/repos/slook`** - needed by this firmware:

- `src/slook/kvasir_net.hpp` (new) - the adapter for the software TCP/IP stack,
  sibling to the existing `kvasir_w5500.hpp`.
- The aglio migration: `TypeDescriptor_slook_*.hpp` deleted (the new aglio
  reflects aggregates through glaze, so a hand-written descriptor is a second
  place for the field list to drift), `format_as(Protocol)` dropped (enchantum's
  formatter matches every enum, so a second one is ambiguous rather than
  additive), and `Packager::template pack/unpack` de-`template`d - clang rejects
  a `template` keyword with no argument list, gcc 16 still accepts it, which is
  why this only showed up on the firmware build.
- `Lookup::addService`/`findServices` now check `max_size()` before pushing and
  return false instead of overrunning. On `std::vector` this never trips; on the
  fixed-capacity containers an embedded target uses, it was an overrun.
- `localIpv4Addresses()` lifted out of `MultiInterfaceAsioServer` - every
  advertiser needs it, not just the server deciding what to bind.

**`~/repos/slook_test`** - the host counterpart, not needed to build the
firmware but needed to test it: Boost 1.91 dropped the `system` component
(header-only now) and CMake 4 removed `FindBoost`, so the old `find_package`
silently fell through to a FetchContent of Boost 1.81 that CMake 4 cannot
configure at all; `find_or_fetch_package` takes `VERSION` as a keyword now; and
`--advertise` was added so the device's CLIENT side is testable.

**`~/repos/aglio`** - a fix that is NOT in the v0.2.2 the SDK pins, and is not
needed by this firmware: `fmt/std.h`'s `formatter<std::byte, Char>` and
enchantum's `formatter<E> requires Enum<E>` both match `std::byte` and neither
is more specialized, so formatting any type containing a byte is a hard
"ambiguous template instantiation". aglio includes both headers itself, so this
hits every user that prints a byte - the host tool does, the firmware does not
(it logs through remote_fmt).

Also unresolved: `soak_runner.sh` does not cycle slook. Adding it would mean a
host-side advertiser running for the duration, which is more than a script
change - hence parked rather than done.

## 000. 2026-08-05: attack surface closed, and two more performance claims measured

### The three attack-surface fixes (all verified in the source first)

**TCP accepted broadcast and multicast segments.** The IP layer accepts
255.255.255.255, the directed subnet broadcast, 224.0.0.1, joined groups and
the v6 all-nodes group ON PURPOSE - ARP, DHCP, IGMP, mDNS and NDP need it - and
TCP never asked whether the destination was actually ours. So ONE broadcast SYN
made every device on the segment burn a connection slot and answer, and one
broadcast segment to a closed port made every device emit an RST at whatever
source address was in the header: an amplifier with no spoofing required, that
exhausts every pool on the subnet at once. RFC 1122 section 4.2.3.10. ICMP echo
had checked this all along (the smurf defence) - the primitive existed and TCP
did not use it. Now `HostContext::is_our_unicast()`, shared by both families,
checked at the top of `on_segment`. The TCP checksum drop is counted too; it
was silent, which is the shape of fault that makes a marginal PHY look like
"TCP just does not work".

**Forged ICMP could rewind the send window for ever.** The handler validated
the quoted ports and protocol but never the quoted SEQUENCE NUMBER (RFC 5927
section 7.2), and had no rate limit. The guard that looks like it stops
repetition does not: `candidate >= mss` compares against an MSS floored at
MinProbeMss (216), so a forged MTU giving candidate < 216 passes on EVERY
message while the MSS never changes - and `snd_nxt = snd_una` runs each time.
At 50 forged packets a second the window is rewound before it can be
acknowledged and the connection transfers zero bytes indefinitely while
reporting healthy. Now: 8 bytes of quoted TCP header required, the sequence
must lie in (snd_una, snd_nxt], the reaction only happens on a real MSS
REDUCTION, and the whole path is behind the reply budget. Both regressions are
in `test_tcp_transfer` - a forged sequence changes nothing, and a repeated
below-floor MTU does not rewind twice.

**TCP ephemeral ports were a linear counter** from a fixed 49152, never
reseeded - so after observing one outbound connection an attacker knew every
local port the device would ever use. That is the enabling half of the ICMP
attack above and of any blind injection: the ISN is properly keyed while the
port was not, putting the four-tuple entropy far below what the ISN design
assumes. Now derived from the ISN secret mixed with the clock, with a bounded
probe for a free port and a sequential fallback - the same construction
`EphemeralPort.hpp` has always used for UDP.

Bonus from the same pass: **ICMPv6 echo had no reply budget at all** while
deliberately answering MULTICAST echo (unlike v4, which refuses broadcast
echo). One forged packet to ff02::1 made every device on the link reply to a
spoofed victim, at line rate. `Ipv6Layer` now has the same `reply_budget` the
v4 layer has had.

### Performance: two claims measured, one small win, one clear loss

## 0000. 2026-08-05: the overlap prize, chased properly - and it is not there

The command-queue handover was built, debugged until it ran with ZERO stalls,
and measured. It does not pay. Against a same-session baseline of
**23.33 / 18.62 / 9.97 Mbit/s** (upload / download / echo):

    handover on TX and RX    17.97 / 17.96 / 8.52
    handover on TX only      22.73 / 17.84 / 9.70

Parity at best, so it is reverted. **The premise was wrong, and that is the
result worth keeping.** The bus really is idle ~217 us of every 527 us frame -
but that idle time is the CPU processing THE FRAME THE BUS JUST DELIVERED
(checksum, TCP, copy, application, staging), and the driver handles one frame
at a time because `rx_busy` gates the batch. That work cannot overlap with the
transfer it depends on. Handing the chain to the interrupt removes poll-loop
latency BETWEEN commands of a single chain - which the spin already removed -
and does nothing about the real serialisation. On RX it actively hurts: the
command after a payload read is the `Call_Self` that delivers the frame, and
the interrupt may not run protocol code, so yielding defers delivery by a whole
application pass.

### RX pipelining: also falsified, and this one explains the whole family

The obvious follow-up - read frame N+1 while the stack processes frame N - was
built in two forms. Both are slower, and the second one measured WHY.

Form one, start the next read before delivering, only overlapped ~1 us: the
single thing queued at that point is the 2-BYTE LENGTH PREFIX, because the
payload read cannot be issued until that length is known. Form two therefore
held each frame back a stage, delivering it from `rx_have_len` once the ~291 us
payload read of the NEXT frame was already on the wire. Measured properly -
fresh flash, one 6 s upload each, counters reset by the flash:

    baseline    23.37 Mbit/s   tcp_rx_window_closed  1
    pipelined   19.78 Mbit/s   tcp_rx_window_closed 20

**Twenty times the window closures.** The CPU time this was trying to hide -
delivering the frame - is EXACTLY what reopens the receive window. Deferring it
by one frame throttles the sender directly, and that costs more than the bus
idle time is worth.

So the premise behind this entire line of work is retired: **the receive path
is window-limited, not bus-limited.** The bus idle time on RX is not spare
capacity waiting to be filled; it is the device doing the one thing that keeps
the peer sending. TX pre-staging (task #52, +12 %) worked precisely because a
staged frame has no such feedback loop - nothing waits on it.

That is three scheduling changes measured on hardware (RX deadline, ISR command
handover, RX pipelining) and three falsified, each in the harmful direction.
The wired driver's remaining headroom is not in overlapping the bus with the
CPU. If throughput matters next, measure where the receive window actually
stalls - `tcp_rx_window_closed` against arena block size and the application's
drain rate - rather than trying to fill bus gaps.

### Four real bugs found while making it work, worth knowing regardless

1. **Ownership must be claimed BEFORE the transfer is armed.** Claiming after
   noticing a transfer is in flight leaves a window where the completion fires
   first, sees the flag clear and declines to continue, while the poll loop
   then sets it and returns - so nothing restarts the chain.
2. **A new flag must be cleared by the recovery path.** `isr_pump` surviving a
   reset turned any ONE stall into a permanent one: the poll loop returned at
   its own guard for ever, the watchdog fired **822 times in a row**, the queue
   sat at 4 entries and the main loop spun at 347732 loops/500 ms against a
   normal 2929. This is the single highest-value lesson here - it applies to
   every piece of state ever added to this driver.
3. **`DMA::onIsr` invoked the callable in place**, so a handler that re-arms
   its own channel overwrites the closure whose `operator()` is on the stack.
   Any future chaining needs `auto h = std::move(f); f.reset(); h();` first.
4. **The DMA completes when the last byte reaches the FIFO**, not when the
   shift register is empty. `transferInProgress()` folds in SSPSR::bsy and the
   poll loop got that for free; anything driven from the completion must wait
   for the shifter itself or it truncates the transfer.

And a method note: the wedge was only diagnosable after putting counters
(`pump/ent/ops/back/qsz/cb/head`) into the stall dump. Three rounds of
inference produced three wrong answers; the first instrumented run produced the
right one immediately.

## 000. 2026-08-05: attack surface, and the first pass at the overlap prize

**My first write-up of the overlap failure was wrong on a fact.** I wrote that overlapping "needs the completion interrupt
to drive the chain, not the poll loop to come back and look", implying that
infrastructure did not exist. It does: `DMA::onIsr` is enabled (`INTE0` written,
`Nvic::makeEnable` live) and the SPI completion callback ALREADY runs in
interrupt context. The SPI peripheral's own ISR is commented out, which is what
misled me; the DMA one is not.

So the second attempt was buildable: DMA completion continues the chain
(issuing only bus ops, never `Call_Self` protocol work), an atomic `isr_pump`
flag hands queue ownership between poll loop and interrupt so there are never
two consumers, and `DMA::onIsr` moves the callable out of its slot before
invoking it - needed because invoking in place means a handler that re-arms its
own channel overwrites the closure whose `operator()` is on the stack.

It still does not work: the device moved ZERO bytes. The DMA completes when the
last byte reaches the FIFO while the shift register is still draining, and the
poll loop never had to know because `transferInProgress()` folds in SSPSR::bsy.
Continuing from the interrupt therefore deasserts CS mid-byte and truncates the
transfer - receive overrun set, protocol desync, queue stalled with
`cip 0 bsy 0 ror 1`, main loop spinning at 349769 loops/500 ms against a normal
2929. A bounded SSP-drain wait inside the interrupt did NOT fix it, so at least
one more ordering assumption is wrong; CS handling across the Select/Deselect
pair is the next suspect. Reverted, hardware re-verified at 23.22/18.46/9.94.

**Worth doing, but with a logic analyser on CS/SCK rather than by inference,**
and soaked afterwards: the failure mode is a truncated transfer, which corrupts
silently before it wedges. The size of the prize justifies that effort - the bus
is idle for ~226 us of every 526 us frame, which is worth more than everything
else remaining combined.

**`processCommandQ` yielding through long DMAs ALONE: FALSIFIED, badly.** The idea -
return instead of spinning through the ~300 us payload transfer, so the
application overlaps it - was worth about 15-25 % on the audit's arithmetic.
Measured, one variable:

    upload    22.9 -> 16.5 Mbit/s
    download  17.7 -> 15.7
    echo      10.4 -> 8.0

The reasoning missed that a chain is driven by `Call_Self` continuations that
only advance when `processCommandQ` runs, and one frame is several commands.
Returning adds a full application pass (~157 us) of latency to EVERY chain
step, and the DMA completion is then noticed late rather than instantly.
Reacting late costs more than spinning wastes. Overlapping is still the right
idea, but it needs the completion interrupt to drive the chain, not the poll
loop to come back and look.

**The checksum: real but ~1.2 %, not the estimated 8 %.** Three echo runs each,
same session:

    word-at-a-time  9.93 / 9.93 / 9.93 Mbit/s
    byte-pair loop  9.87 / 9.82 / 9.81

The estimate assumed the byte-pair loop cost 4 cycles/byte. It evidently does
not - the compiler already handles `load_be16` well - so the headroom was never
there. Kept (correct, reproducible, free), but the checksum is not where the
remaining performance lives.

A trap worth keeping from the attempt: the FIRST version used `std::memcpy` for
the 32-bit loads and measured **25 % SLOWER** than the code it replaced,
because the compiler did not turn those into `LDR`. Reading through an aligned
`std::uint32_t const*` after a head loop is what makes it work.

**Verified after all of it:** 22/22 and 24/24 `--api both`, IPv6 9/9,
raw-packet 21/21, fault injection 7/7, all 11 host unit suites, 8 targets
clean.


## 00. FIXED 2026-08-04 (late): the TCP core defects

### Silent stream corruption in the out-of-order drain (VERIFIED, now fixed)

`drain_out_of_order` discarded `push_back()`'s return and advanced `rcv_nxt`
by what it had ASKED to store. On an arena-backed queue `free_space()` includes
blocks not yet acquired, so `push_back` can store less than it promised when
another connection wins the race for the last block. The result is bytes
acknowledged but never stored - a hole in the delivered stream that NEITHER
end can see, because the peer considers them delivered and never resends.

The in-order path was hardened against precisely this, and carries a comment
saying so; this path, 700 lines earlier, was missed. It now advances by the
stored count, counts `tcp_rx_short_accept`, and stops rather than spinning on
a full queue.

### Out-of-order eviction could leave a live slot holding nothing

The eviction path released the victim's packet BEFORE allocating the
replacement. When that allocation failed - and it can; the pool check above is
not a reservation - the slot kept its `owner`, `seq` and `len` with an EMPTY
packet. `drain_out_of_order` then did `nullptr + skip`, and
`collect_sack_blocks` reported the range as received, so we SACKed data we no
longer held and the sender never resent it. Allocation now happens first, so a
failure changes nothing. The eviction comparison was also fixed: it measured
the victim's distance in the WRONG connection's sequence space and used
`seq_gt` (a signed sequence-number test) on values that are already distances.

### FIN_WAIT_2 had no timer at all - a permanent slot leak

The state appears in no timer path. The RTO is stopped once everything is
acknowledged, `keepalive()` is gated on Established/CloseWait, and
`maybe_send_fin` returns immediately because the FIN is already sent. A peer
that ACKed our FIN and then vanished - a crash, a radio drop, exactly what the
keepalive path exists for - held its slot, its arena blocks and its
out-of-order blocks until reboot. Eight such peers disable TCP entirely.

Now bounded by `TcpFinWait2Ms` (60 s, Linux's tcp_fin_timeout), enforced in
`service()`, counted as `tcp_fin_wait2_timeouts`.

### TX and link chain watchdogs (the last flag-state hole in the driver)

`tx_busy` and `link_busy` had NO watchdog - only `rx_busy` did. If either is
left set, BOTH other watchdogs are inactive: the 5 ms soft recovery is gated on
`command_in_progress` and the 250 ms one on a non-empty queue. The device then
goes silent with `poll()` still running, `ready()` true and `healthy()` true.
Both now have a 250 ms progress deadline and a `chain_stalls` counter, which
`healthy()` consults.

### TRIED AND FALSIFIED: the RX deadline

An audit argued - persuasively, and with the file's own 40-line comment behind
it - that `rxServiceAt`/`RxServiceInterval` being declared-but-never-used was
the cause of the UDP-echo loss, since the arbitration is the plain priority
ladder that comment condemns. Implemented and measured, three runs each:

    udp-echo loss   21 %  ->  56 %
    TCP echo        10.4  ->  9.46 Mbit/s

WORSE, decisively. Forcing an RX turn every 600 us starves TX, and one TX frame
costs ~300 us, so the deadline takes roughly half the transmit budget. This is
the same inversion every turn-taking scheme in this driver has produced. The
ring genuinely does overflow under a flood - that part of the comment is true -
but servicing RX more often costs more than the overflow does. Reverted; the
constants are kept, unused, as the record of what the knob would be.

### A bug the unit tests caught in MY OWN fix

The PAWS fix originally clamped each TSval against the last one sent, as
belt-and-braces monotonicity. `test_tcp_options` failed immediately on two
checks. The clamp used `seq_lt` - a SIGNED 32-bit comparison - so against an
initial floor of zero, every timestamp with the high bit set (half of all
offsets) compared as "less than" and was clamped back to ZERO. Two connections
then emitted the same TSval, defeating the per-connection offset whose only
purpose is to stop one connection revealing another.

The clamp was also redundant: `Clock::now()` is monotonic and `offset` is
constant per connection, so `ms + offset` is monotonic BY CONSTRUCTION.
Reading the clock at composition was the entire fix. Removed. PAWS on the peer
still reads zero, so the real fix stands.

A second issue from the same change: `our_timestamp` mutated state, and
`collect_timestamp_rtt` called it merely to MEASURE - so an inbound ACK quietly
changed what the next segment would carry. Both are gone with the clamp.

**Verified after all of the above:** 22/22 and 24/24 `--api both`, IPv6 9/9,
raw-packet suite 21/21, fault injection 7/7, **all 11 host unit suites**, UBSan
on hardware zero reports, 8 targets clean. Note the sanitize build now reports
10/11 because the new loss ceiling correctly flags what the instrumented build
genuinely loses - use `--relaxed` there and read the UB report, not the Mbit/s.


## 0. 2026-08-04 (night): the test suite was measuring, not judging

A full-tree audit found **21 places where a test goes green on a broken
device**. The most important thing to understand about this is what it did and
did not invalidate:

**Still valid.** Every bug fixed in this project was found by instrumentation,
packet capture or code audit - not by a test turning green. Throughput figures
are real byte counts over real intervals. The robustness suite's post-abuse
`recovers()` echo check is a genuine assertion. UBSan on hardware genuinely ran
clean. The host-side unit tests have real assertions under ASan.

**Was hollow: the VERDICTS.** The suite was good at "bytes moved and the device
survived" and bad at "the data was correct and the quality was acceptable".
The worst offenders, all now fixed:

- `net_test.py` echo returned `sent == recvd` - a LENGTH comparison - while
  every caller printed "byte-exact". A device echoing zeros passed. It now
  compares a rolling SHA-256 of both directions and reports CORRUPTION
  explicitly when the lengths match but the contents do not.
- upload/download returned a hardcoded `True`, including on the "device
  stopped sourcing" path.
- Every UDP verdict was `pkts > 0`, with the loss it had just computed printed
  and discarded. 99.9 % loss passed. There are now per-mode throughput floors
  and loss ceilings (`MIN_MBIT` / `MAX_LOSS`), set well below measured values
  so variance cannot fail a healthy device.
- ICMP passed at up to 49 % packet loss; now 2 %.
- ARP read a cached neighbour entry, so a POWERED-OFF device passed. It now
  flushes the entry first and requires the triggering ping to succeed.
- **Skipped counted as passed** in 14 places (11 in `net_rawtest.py`, 3 in
  `net_scenarios.py`), including `isn-predictability` - where "could not
  capture enough ISNs" read as "the ISNs are safe". SKIP is now its own state,
  excluded from the tally, and makes the exit code non-zero so a soak or CI run
  cannot silently lose coverage.
- The suite left the device in whichever API mode it finished with, so later
  runs silently tested a different code path. It now snapshots and restores in
  a `finally`.
- `soak_runner.sh`: a device that died mid-soak produced no metrics snapshot,
  the diff came back empty, and an empty fault-counter set read as
  "unchanged" - a DEAD DEVICE reported clean counters for every remaining
  cycle. Both the snapshot failure and an empty diff are now failures, and
  `set -o pipefail` stops `tee` masking exit codes.

Also worth knowing: **the raw-packet suite was working all along.**
`net_rawtest.py --check` inspected the current process *before* its own
self-relaunch through the capability helper, so it always printed "raw sockets
NOT available" on a perfectly good setup. Fixed to check what the suite will
actually have. All 21 raw tests pass for real: forged RSTs, SYN floods, ARP
spoofing, overlapping fragments, ISN sampling.

## 0a. Fault injection: proving the recovery code recovers

The device is full of machinery that exists because a real failure happened
once, and that never runs in a normal test pass - a 5 ms SPI soft recovery, a
250 ms command-queue watchdog, a SEND_OK timeout, an RX batch stall detector, a
bad-length ring flush. That is the worst possible combination: the code most
likely to be wrong is the code least likely to be executed before it matters.

`Net/FaultInjection.hpp` + `scripts/net_faults.py` break the device on purpose
from the admin port, and assert BOTH halves of a recovery:

1. the device works afterwards (byte-verified echo round trip), and
2. **the specific recovery path RAN** - its counter moved.

Half two is the point. A fault that never reached the code under test leaves
the device healthy and would otherwise look like a pass.

    ./scripts/net_faults.py 192.168.1.237        # 7/7

Gated on `Traits::faultInjection` (ON for the wired board, OFF everywhere
else - the admin port is unauthenticated, so a device that can be asked to
wedge its own SPI bus must not be reachable by strangers). Counts are sized to
SPAN the bound under test: a one-shot fault the next poll simply retries never
reaches the timeout it is meant to trigger, so the 250 ms watchdog needs ~4000
poll passes of stalling, not one.

**What it found immediately:**
- The bad-length ring flush incremented NOTHING. `rx_forced_flushes` was only
  bumped on the stuck-full path, so a bus glitch that desynced the read pointer
  discarded the whole RX ring invisibly. Counter added; the test now passes
  because the counter exists.
- The `rx_drop` injector fired ZERO times where it was first placed, because
  `dispatch()` is only the fallback COPYING path - the pool-packet path calls
  `stack.on_frame` directly. Moved to where both converge. A live lesson in
  how easy it is to instrument a path the data does not take.
- Arming a TX-drop fault destroys its own confirmation (the admin reply is one
  of the dropped frames). Expected, not a defect - the counter check is the
  assertion that matters.

All seven recovery paths verified end to end: spi_wedge -> soft recovery,
send_ok_lost -> SEND_OK timeout, rx_corrupt_len -> ring flush, rx_stall -> RX
batch watchdog, cmd_q_stall -> 250 ms watchdog, tx_drop -> staging drop and
peer retransmission, rx_drop -> our own retransmission timers.


## 0b. FIXED 2026-08-04 (evening): findings from the full-tree audit

Three parallel audits swept the protocol stack, the radio driver, the chip
layer and the application. What they found, and what is now fixed:

### Two verified bugs, both with a live path to real damage

**Packet pool: a small-slot buffer overflow.** `Packet::tailroom()`,
`storage()` and `view()` all bounded against `PacketPool::SlotSize` - which is
the LARGE slot size whenever large slots exist. Most slots are small ones,
1024 bytes shorter with the shipped traits, so `tailroom()` on a small slot
promised room belonging to the NEXT slot. Live path: `Cyw43Ll::sendEthernet`
gates on `tailroom()` and then appends the bus alignment pad, writing straight
into another in-flight packet. Fixed with `PacketPool::capacity(slot)`; slot
class is a property of the slot index, so it is always knowable.
**`test/unit/test_packet_pool.cpp` is the regression test** - 22 assertions
under ASan, and reverting the fix fails five of them.

**DHCP client: the lease time was byteswapped twice, so the device NEVER
renewed.** `decode_option` already converts with `load_be32`; `Dhcp.hpp` then
swapped again, turning a 3600 s lease into ~269 million seconds and putting
`renew_at` about four years out. Verified on hardware after the fix: the log
now reads `lease 86400 s`, the router's real value. Fixed alongside it, all in
the same client: the transaction id was the raw CLOCK (an off-path attacker
who sees one DISCOVER can forge the OFFER that sets our gateway and DNS) and
now comes from `IsnGenerator::mix` like DNS and SNTP; retransmission had no
backoff and no cap (fixed 1 s for ever - RFC 2131 section 4.1 wants
randomized exponential, now 4->64 s with +-1 s jitter); renewal sent a
BROADCAST DISCOVER instead of the unicast REQUEST RFC 2131 section 4.4.5
requires, so the address could change on every renewal; there was no lease
expiry at all, so a client that never renewed kept using an address it no
longer held; and `lease = 0` from a server put `renew_at` at `now`, i.e. a
DISCOVER every tick.

### The chip tree contained both SPI bugs, again

`UART.hpp` was the pre-fix SPI with less: a non-atomic `busy` flag cleared
only by the DMA callback, `// TODO timeout`, no abort path, no `failed` state.
A lost completion latched `ongoing` for ever with NO escape - worse than the
SPI original, which at least cleared its flag when the next transfer started.
Now has `std::atomic` busy, `transferInProgress()`, `abortTransfer()`, and
`send_nocopy` aborts a live channel rather than re-arming it.

`ADCDmaBehavior::stop()` abandoned a live DMA channel - the exact bug that
took the SPI bus down - and now calls `Dma::abort` first. Its unbounded
`while(!ready)` polls (including two on the SHUTDOWN path, where a caller
cannot recover) are bounded, the FIFO drains are bounded, and a FIFO overrun
now resynchronises the round-robin channel mapping instead of silently
misattributing every later sample.

`I2C` gained `transferInProgress()` and `clearError()` (its `operationState()`
latches `failed`, the same conflation that deadlocked the W5500), and its
timeout now issues `softAbortRequest` - the only variant that actually sends a
STOP, per the datasheet - instead of leaving a slave holding the bus.
`DMA::abort` returns whether the channel actually drained.

### The radio driver now has the wired driver's treatment

It had **zero** health instrumentation - every `eth.health()` site in
`main.cpp` was inside `#ifndef USE_CYW43`, so the wifi build shipped blind -
and three permanent-wedge paths:

- **TX credit stall**: `sendEthernet` returning false is backpressure, and the
  old code retried "next poll" for ever. Credit is reopened by an INBOUND
  frame, so a firmware that asserts flow control and goes quiet killed
  transmit silently, permanently, with the link still reading "up". This is
  the SEND_OK bug in a different driver. Now bounded by `TxStallTimeout`
  (2 s of no progress with frames waiting) and counted.
- **RX wedge on an oversized frame**: the length was checked against the
  internal buffer, not against the pool packet actually being read into, and
  `readBytesInto` refuses BEFORE issuing the read - so the frame was never
  consumed from the F2 FIFO, the chip re-offered it for ever, and RX was dead
  until a power cycle. Anything unusable is now ABORTED out of the FIFO.
- **The all-ones bus sentinel**: `readReg` returns `~0` on transfer failure,
  and every bring-up gate is `value & SomeBit` - which all-ones satisfies. A
  bus that died after the test pattern walked the whole init reporting
  success. Now counted, with `readRegChecked()` for gates that must tell the
  difference.

Also: `restart()` had no cap, backoff or counter (a chip failing consistently
re-downloaded 230 KB of firmware every few seconds, for ever) and now backs
off 200 ms -> 10 s on CONSECUTIVE restarts; AP bring-up declared success after
a fixed 100 ms wait no matter what and now checks the `bss` result and reads it
back; `ksoSet` returned void while `ensureAwake` set `busUp = true` regardless,
so a chip that never woke was recorded as awake; a stale `pendRejoin` burned a
join attempt and six of those force a needless chip restart; and `poll()` could
block ~4.8 s in one call (`misc` issues eight ioctls at up to 600 ms each),
now bounded by `PollBudget`.

**16 health counters**, generated from one X-macro so the report, the diff and
the admin-port dump cannot fall behind the list: chip_restarts,
restart_backoffs, bus_failures, bus_timeouts, ioctl_failures, ioctl_timeouts,
tx_credit_stalls, tx_drops, rx_drops, rx_aborts, join_retries, join_failures,
link_losses, ap_start_failures, kso_failures, fw_download_retries. `healthy()`
reports MALFUNCTION only - restarts, AP failures, bus failures, KSO failures,
TX stalls - while retried joins and dropped frames are counted but are not
illness, the same split the wired driver uses.

**Verified after all of the above**: 22/22 and 24/24 `--api both`, IPv6 9/9,
UBSan on hardware 11/11 with zero reports, all 8 targets clean, DHCP lease
correct on the wire. The radio changes are compile-verified only - the board
has not been swapped yet.

## 0c. SHIPPED 2026-08-04 (afternoon): the chunk reserve and the TX pipeline

### The receive queue can no longer drop in-window data (was section 1)

`HybridRxQueue::try_push_packet` now keeps packets in at most `Chunks - 1`
slots - ONE SLOT IS RESERVED FOR THE COPY PATH. That reservation is what makes
the advertised window honourable: the window is denominated in bytes but a
kept packet costs a SLOT, so a peer answering an honestly-advertised 8 KB with
five full-size segments used to exhaust all four slots on the first four and
leave the fifth with nowhere to go - not even the copy fallback, which also
needs a slot to describe its bytes. With the reserve, overflow becomes a
Copied chunk every later segment MERGES into, bounded only by ring space,
which `free_space()` already accounts for. The failure mode is a copy, never
a drop - which is what the file's header always claimed and the code did not
deliver. `rxChunks` went 4 -> 5 so kept capacity stays at the old 4.

Measured: `tcp_rx_no_chunk` ~150-230 per 10 s echo run -> **0**; peer
`TcpRetransSegs` ~100-300 -> **0**; echo 6.9 -> 7.6 (before the TX pipeline
stacked on top). The residual race - `ring_.free_space()` shrinking between
advertise and arrival because OTHER connections took arena blocks - remains
and is counted by `tcp_rx_short_accept` if it ever matters.

### The W5500 TX path is now a two-deep pipeline (was TODO section 5's last idea)

The old flow lost ~121 us of bus-idle wire-wait per full frame (write, SEND,
poll Sn_IR until SEND_OK, only then write the next frame). The datasheet
allows better: SEND transmits only up to the Sn_TX_WR it was issued with, so
the NEXT frame's bytes are now written PAST that pointer while the current
SEND is on the wire, and only the two-register commit waits for SEND_OK.
Chains commit up to `TxBatchMaxSends = 4` SENDs then yield the bus; a chain
ends with its last SEND still in flight and the NEXT chain overlaps its first
write with it, so no wire wait is ever exposed under sustained traffic.

Details that matter:
- A frame's pool packet is released when its bytes are WRITTEN into the chip
  (the chip transmits from its own SRAM), not at SEND_OK.
- Every resync path (`SEND_OK` timeout, the 5 ms soft recovery, the chip
  reset) clears `send_inflight_`/`staged_len_` along with `tx_wr_valid`;
  written-but-unconfirmed frames are lost and TCP retransmits - the same
  contract the timeout path always had.
- The `tx done` log now measures SEND to OBSERVED SEND_OK: under load that is
  the next frame's write time, and after an idle gap it includes the gap. Do
  not compare it against pre-pipeline values.

Measured (same hour, three runs each): TCP download +11 % (13.3 -> 14.8),
UDP download +15-20 % (17.9-18.7 -> 20.1-22.3 at 0.0 % loss), TCP echo
+0.5 (7.6 -> 8.0), TCP upload +0.4. Suites 22/22 and 24/24 `--api both`,
UBSan on hardware zero reports and 11/11, all 8 targets clean.

### A measurement lesson that cost an hour

Mid-session, TCP upload read 16.3 against a morning baseline of 17.7-19.0 and
looked like a regression from these changes. A full bisect - pre-staging
neutralised, then the chunk reserve reverted, i.e. the EXACT morning-baseline
behaviour rebuilt - still read 16.2: **the floor itself had moved** (network/
PC environment drift), and neither change had cost anything. Baselines are
only valid within the same session window; re-measure the baseline BEFORE
declaring a regression against it.

## 0d. FIXED 2026-08-04: the TSval monotonicity bug (PAWS), and what it took down with it

**One bug explained the slow TCP echo, the mode-3 "upload collapse", the
historic echo bistability, AND an entire phantom loss channel.** Read this
before ever again believing this stack is "losing packets" - the wire was
never losing anything.

### The bug

`our_timestamp()` took the service pass's `now`. Data segments are composed in
`service_fast(now)` with the timestamp `poll()` captured on entry, while ACKs
composed inside the RX batch (`dispatch()` passes a fresh `Clock::now()`) get a
newer one. Under bidirectional load a data segment therefore followed an ACK
onto the wire carrying a TSval a few TICKS OLDER. The peer's TS.Recent had
already advanced, and PAWS (RFC 7323 section 5) discards such a segment
SILENTLY - no RST, no ICMP, no counter on any NIC. The device waited for an
ACK that could never come and retransmitted at the RTO floor, for ever.

Fixed in `Tcp.hpp`: `our_timestamp(c)` reads a fresh clock at composition and
clamps against `ts.last_sent` so the TSval on the wire is monotonic (which is
exactly what PAWS assumes; composition order equals wire order because the
staging ring is FIFO).

### How it was found, because the method is the lesson

Every device-side counter said "loss": 45 RTOs and ~110-260 fast retransmits
per ten-second echo run. Every path-side counter said "no loss": driver drops
zero, NIC errors zero, `TcpInCsumErrors` zero, DSACKs ~zero. A packet capture
(dumpcap needs no root here - the wireshark group grants it) settled it: the
device->PC stream had **zero gaps and zero reordering at the wire**, so every
single device retransmission was spurious, and `TcpExtPAWSEstab` on the PC read
**343 in one ten-second run**. The peer was throwing our perfectly good
segments away because their timestamps went backwards.

`nstat`'s PAWSEstab and a capture beat any amount of counter-staring. The
device's own metrics CANNOT see this failure: the frames leave correctly and
are dropped by the peer's TCP above its own capture point.

### What fixing it was worth, measured (all on the wired board)

    TCP echo        1.4-3.1 wildly variable  ->  6.8-7.1, +-1 % across runs
    device RTOs     ~45/run                  ->  0
    fast rtx        ~110-260/run             ->  0
    dup ACKs        ~500-900/run             ->  0
    peer OFO queue  ~400/run                 ->  0
    PAWSEstab       ~343/run                 ->  0
    sanitize build  9/11 (couldn't keep up)  ->  11/11

### ...and it unblocked SPI mode 3 (the parked 12 % TX gain)

The mode-3 "TCP upload collapse" (section 5's old mystery) was THIS bug: mode 3
services RX faster, which changes the interleaving of fresh-stamped ACKs and
stale-stamped data, making the fatal ordering frequent. Upload is one long
window-update conversation, so PAWS-dropped ACK/window segments stalled it.
With TSvals monotonic, mode 3 passes everything and is faster on every metric:

    TCP upload      15.3-15.9  ->  17.7-19.0 Mbit/s
    TCP download    11.5-12.2  ->  13.3-13.5
    UDP download    17.0-17.5  ->  17.9-18.7
    TCP echo        unchanged (~6.9)

Mode 3 is now the shipping configuration (`HWConfig.hpp`). Its one real cost is
below.

## 0e. FIXED 2026-08-04: the SPI command-queue stall, root-caused and defused

The stall-state instrumentation (added to the watchdog this session) caught it
at the moment of death: `ror 1, rxdma busy, left 1`. An SSP receive-FIFO
overrun DISCARDS a byte; the discarded byte generates no RX DREQ; the RX DMA
channel - armed for exactly `size` transfers - waits for a byte that no longer
exists, and the completion that would clear `command_in_progress` can never
fire. This is also why the completion callback's overrun check never counted
anything: a real overrun PREVENTS the completion it would have been detected
in. `spi_errors 0` next to `cmd_q_stalls N` was the tell.

Fix: a **5 ms soft recovery** in `poll()` (W5500_raw.hpp), first line before
the 250 ms watchdog. Abort the SPI transfer, drop the chain, resync - safe
because every chain restart point is idempotent (Sn_RX_RD uncommitted means
RX frames are simply re-read; `tx_wr_valid = false` re-seeds Sn_TX_WR from the
chip; the dropped TX frame is retransmitted by TCP). Costs microseconds; the
watchdog's full reset cost a 250 ms outage mid-run and regularly ruined
measurements (3 stalls in 6 echo runs before, each one a failed byte-exact).

Numbers: mode 0 wedges ~2 times per full test battery, mode 3 ~100 times
(back-to-back clocking makes overruns likelier - the RX DMA has ~2 us of FIFO
slack and something occasionally holds the bus longer). All recovered; the
250 ms watchdog has not fired since. Watch `drv.spi_errors` (now counts soft
recoveries). If mode 3's wedge rate ever matters, the open question is WHAT
holds the RP2350 bus off the SSP RX FIFO for >2 us - candidates: SWD/RTT
debugger port accesses, DMA arbitration - but at ~100 per battery costing
5 ms + one frame each, it is noise.

Also fixed on the way: `hw_reset_pulse()` did not clear `link_busy`, so a
reset issued mid-link-check would have frozen the service loop for ever.

## 0f. Smaller things shipped 2026-08-04

- **cwnd is granted in whole segments** (`send_data`): the byte-valued cwnd's
  last fraction could only ever buy a partial segment, which Nagle then held -
  `tcp_cwnd_limited +42873` vs `tcp_segments_sent +1173` in ten seconds.
  Rounding the remainder up to one MSS is what Linux's packet counting does
  implicitly. (Shipped together with the PAWS fix; the PAWS fix dominates the
  echo improvement, this one removes the quantisation stall.)
- New counter `tcp_snd_wnd_held` separates "peer's window truncated the
  segment" from cwnd limiting; `tcp_cwnd_limited` now counts only a genuinely
  cwnd-blocked send pass.
- `SPI::busDebug()` + a stall-state log line in the watchdog: one consistent
  snapshot (busy flag, SSP bsy/rne/ror, both DMA channels' busy+remaining) at
  the moment of death. This is what root-caused 0c; keep it.
- `Dma::remaining<Channel>()` accessor in the chip tree.
- `arenaBlockBytes` 512 -> 2048 (48 blocks, same 96 KiB): upload +2 %, echo
  +3 %, download unchanged, 22/22 + 24/24. Small but consistent; kept. The old
  "arena costs 6x" claim stays withdrawn - with the PAWS bug gone the arena
  was never the echo problem.

### Current state, measured (wired, mode 3, arena 2048)

    TCP upload      17.7-19.0 Mbit/s        UDP upload    20.0 at 0.0 % loss
    TCP download    13.3-13.5               UDP download  17.9-18.7 at 0.0 %
    TCP echo        6.8-7.1  (stable!)      UDP echo      8.2-9.6
    net_test  22/22 (--api both)     net_robustness 24/24 (--api both)
    all 8 targets clean, no warnings; UBSan on hardware: zero reports, 11/11
    device RTOs/fast-rtx/dup-acks during echo: zero

## 0g. FIXED earlier sessions - kept for the record

### The device-goes-dead bug: a latched SPI error and an abandoned DMA channel

Every historic "device stops answering, only power cycle helps" traces to two
Kvasir chip-driver bugs, both fixed: `operationState()` latched `failed` after
an RX overrun and the W5500 driver gated on `succeeded` (fixed with
`transferInProgress()` / `clearError()`); and `hw_reset_pulse()` abandoned a
live DMA channel (fixed with `Dma::abort<Channel>()` per the datasheet's
poll-until-zero, called FIRST in the reset).

### Also fixed earlier

- TCP receive-window update rule (RFC 1122 4.2.3.3): trigger on the INCREASE,
  `min(2*MSS, capacity/2)`; upload 9.5 -> 15.3.
- `HybridRxQueue::free_space()` returns 0 on chunk exhaustion - the advertised
  window must never promise what the queue cannot store.
- Dup-ACK detection: RFC 5681's fifth condition (window unchanged).
- Multi-context fragment reassembly (`FragmentReassembly.hpp`, 4 contexts).
- RTO floor 60 -> 200 ms; bounded init link-wait; link speed/duplex logged.
- Metrics: X-macro counters (`Counters.hpp`), gated by `Traits::metrics`,
  served on admin port 8083 (`scripts/net_metrics.py --diff`).
- Dual-API services (copy/nocopy) switchable at runtime, `--api both` suites.

## 1. Receive-side in-window drops - FIXED, see 0a (the chunk reserve)

## 2. Arena block size - DONE, see 0d

## 3. 250 MHz core clock - SHIPPED 2026-08-04 (wired validated; radio checklist below)

The clock is 250 MHz and EVERYTHING now adapts to `clockSpeedValue` at compile
time - changing it is genuinely a one-line edit in `HWConfigCommon.hpp`:

- **PLL**: constexpr-computed, integer-checked (`clock_config.hpp`).
- **Core voltage** (NEW - none existed): `vregInit()` raises POWMAN VREG to
  1.15 V for clocks above 150 MHz, before the PLL switch, with the 0x5AFE
  password the register silently requires. Above 266 MHz it refuses to
  compile until a voltage is validated.
- **Flash**: divider auto-adapts (83.3 MHz at 250); `rxdelay` now scales
  (3 above 80 MHz flash clock, 2 below - so 150 MHz behavior is untouched).
- **W5500 baud**: chosen, not hardcoded - smallest even divider under the
  42 MHz wiring-trust ceiling (`HWConfig.hpp`). 250 -> /6 = 41.67 MHz.
- **CYW43 PIO SPI**: the sampling-phase selection is re-expressed in
  NANOSECONDS (`Cyw43PioSpi.hpp`) - the old divisor-unit rule ("fast only at
  div 2") encoded the 17 ns chip round trip correctly ONLY at 150 MHz and
  silently picked the wrong phase at any other clock. Now the fast phase is
  chosen whenever a bit period covers 17 + 3 ns, the chip's 50 MHz gSPI max
  is asserted (it never was), and fractional divisors (jittered clock) are
  rejected. 250 -> div 3 = 41.67 MHz, fast phase, 24 ns period.
- **Pad drive**: exposed as `driveStrength`/`slewFast` in the SPI config
  (chip tree gained the override); wired stays at the validated 8 mA fast.
- Systick/chrono, uc_log timestamps: rescale by construction.

**Measured on the wired board (same-hour, three runs each), 150 -> 250:**

    TCP upload      16.3-16.6 -> 22.7 Mbit/s   (+37 %)
    TCP download    14.8      -> 18.2-18.3      (+23 %)
    TCP echo        7.9-8.1   -> 10.4 (+-0.01!) (+30 %)
    UDP download    20-22     -> 28.6 at 0.0 % loss
    UDP echo        ~10       -> 12.7
    22/22 + 24/24 --api both; sanitize on hardware 11/11, zero UB
    drv.spi_errors ~11 per full session (comparable to 150 MHz mode 3)
    idle loop rate 2300 -> 3189 per 500 ms; idle temp ~39 C

The CPU was a bigger bottleneck than believed - the bus went +11 % but TCP
went +23-37 %. A drive-strength A/B (8 vs 12 mA) was NOT run because the
error rate at 8 mA is already at the session noise floor; the knob exists
in `SpiW5500Config` if `spi_errors` ever climbs.

### Tried and closed: 200 MHz core / 50 MHz W5500 SPI (2026-08-04)

Two hard findings, so nobody re-runs this:

1. **This board's flash does not boot XIP at 100 MHz.** 200 MHz sys picked
   flash clkdiv 2 (100 MHz, rxdelay 3) and the core died before the first
   log line. `max_flash_freq` in `clock_config.hpp` is now 84 MHz - every
   validated point unchanged (150 -> 75, 250 -> 83.3), awkward clocks steered
   off the margin (200 -> 66.7). With that, 200 MHz boots fine.
2. **The W5500 read path does not carry 50 MHz on this wiring, at any drive
   strength.** VERSIONR read back 134 instead of 4 - the FIRST register
   read, before any traffic - identically at 8 mA and 12 mA pad drive. The
   PL022 samples MISO at the clock edge with no input-delay compensation,
   so at a 20 ns period the W5500's clock-to-output eats the whole budget.
   The chip's "80 MHz" is not reachable through this path; 41.67 is the
   ceiling and `EthSpiMaxTrusted = 42 MHz` documents it as MEASURED.

Since 200 MHz also means a slower core than 250 - and the CPU, not the bus,
is the dominant term - there is no configuration in which 200/50 wins even
if the wiring improved. Closed.

### Radio validation - DONE 2026-08-05 (Pico 2 W on hardware)

**41.67 MHz div 3 fast-phase works, first try, with nothing to tune.** The
fallbacks the old checklist listed were never needed: `WifiSpiMaxTrusted`
stayed at 42 MHz and `BackplaneReadPad` at 16. Bring-up is the strongest
evidence the bus is sound - a 224190-byte firmware download plus the CLM
blob transfer and an OTP MAC read all succeed before a single packet moves.
Station join, DHCPv4, SLAAC, DHCPv6 solicit and the runtime role switch all
work.

**AP mode is fully validated, with a real client associated (2026-08-05).**
`net_mode_cycle.py --cycles 2`: **30/30**. Every service checked on BOTH sides
of every transition - ping, TCP echo, TCP sink+source listeners, UDP echo, UDP
sink, admin port - across sta -> ap -> sta twice.

That the client really associated is confirmed from the device side, which the
host script cannot see:

    dhcpd: serving 192.168.42.100 +8 on 192.168.42.1
    dhcpd6: serving fd6b:7076:6e64:0:0:0:0:100 +8
    dhcpd: offer 192.168.42.100
    dhcpd: ack 192.168.42.100 for [116, 19, 234, 29, 98, 223]

`00:00:5e:00:53:02` is the host's PERMANENT wlan0 address (`ethtool -P`), so
the lease went to the real client. On the second cycle the host re-requested
and got a straight `ack` with no `offer`, which is the correct DHCP path for a
client that still holds a lease. So the DHCP server, ARP/ND on the AP side,
all TCP/UDP services over the AP path, and the over-the-air switch BACK to
station are now covered - not just the beacon.

Health after two full cycles, all explainable: `chip_restarts 4` (exactly one
per switch), `restart_backoffs 2`, `link_losses 2` (one per departure from
station), `join_retries 3` / `psk_timeouts 3` (the known first-join failure,
once per return to station - see below), `tx_drops 121` (frames offered while
the link was down mid-switch). **Worth watching: `ioctl_failures 2` and
`ioctl_timeouts 2`** appeared during the transitions. They cost nothing here -
30/30 - but they are new, and a role switch is exactly where a wedged ioctl
would do damage.

Testing this needs NetworkManager without an interactive polkit prompt, which
`scripts/enable_wifi_tests.sh` grants durably (run once with sudo; scoped to
`org.freedesktop.NetworkManager.*` for one user, far narrower than the
`empower` group). Then:

    nmcli con add type wifi ifname wlan0 con-name pico-ap ssid pico-chaos \
        wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$WIZNET_AP_PASSPHRASE" \
        connection.autoconnect no connection.autoconnect-priority -999 \
        ipv4.never-default yes ipv6.never-default yes

    ./scripts/net_mode_cycle.py --sta-ip <device-ip> --wifi-con pico-ap \
        --cycles 2 --lan-check 192.168.1.1

The `pico-ap` profile is left installed and is inert: `autoconnect no` means
it only ever activates when the suite asks, and `never-default` stops it
taking the default route, so the wired link stays primary.

`net_mode_cycle.py` is the right tool because it does not test the switch, it
tests what is RUNNING AFTER the switch in both roles - the bugs role-switching
produced were silent, with the device still pingable and TCP still fine while
UDP services were quietly dead. A beacon-only check cannot catch that class of
bug, which is why "the AP is broadcasting" was not accepted as AP mode
working.

Final state: **22/22** `net_test.py --api both`, **24/24** robustness
`--api both`, **9/9** IPv6, **13/13** unit suites, 8 targets clean, and
`wifi_sanitize` on hardware with **zero UB reports** (10/11 - udp-echo is the
documented sanitize-build casualty, it cannot keep up).

Throughput at 32 KiB windows: upload 16.9-17.2, download 17.4-22.6, echo
9.8-10.6, UDP download 31.1 at 0.0 % loss, UDP upload 20.0.

Three real defects came out of it, all fixed - see section 9.

### Known, benign: the first join always fails

2026-11-04: the symptom is now WLC_E_AUTH status 2 (timeout) ~3.2 s in on every
other boot, the chip completes the join itself right after it, and the driver
waits for that now (link ~5 s instead of ~9 s) - entry 000017 ("The first join,
measured again"). The text below is the history.

Every boot: associate, then `key exchange timed out (status 4 reason 15)`
about 5.4 s in, retry, and the second attempt associates. Costs ~6 s of boot
and nothing else; `drv.psk_timeouts` and `drv.join_retries` both read 1
afterwards and the link is stable.

Status 4 is "waiting for message 1 of the WPA 4-way handshake" - the AP
associates us and then does not start the handshake. This bench AP ("chaos")
advertises the same SSID on many BSSIDs across 2.4/5/6 GHz, so band steering
is the obvious suspect. It is an AP interaction, not a stack defect, and the
retry path handles it exactly as designed.

It used to be INVISIBLE, which was the actual problem: the only message was
`join failed (error 0, timeout true)`, and both halves misled - the wait had
not reached `JoinTimeout` (5.4 s of an 8 s budget), and "error 0" was just
this path deliberately not setting one. An unhandled event at least prints at
trace level; a handled one that silently abandoned the attempt printed
nothing. Now logged and counted.

## 4. UBSan - DONE, zero reports, and now 11/11 (see 0b)

## 5. W5500 TX protocol overhead - the record of what was tried

Kept so nothing is re-derived. At 37.5 MHz mode 3 the cost is now within a few
percent of the SPI+wire floor.

- **Skip the per-frame Sn_TX_FSR read**: kept (software `Sn_TX_WR`,
  `tx_wr_valid` escape hatch). No measurable speed change; one less
  transaction to corrupt.
- **INTn pin instead of polling Sn_IR**: tried fully, 550 vs 545 us - no
  difference, REVERTED. The wait ends when the wire finishes; watching a pin
  doesn't move that.
- **Mode 3**: SHIPPED 2026-08-04, see 0b. The old collapse was the PAWS bug.
- **Pre-stage the next frame during SEND**: SHIPPED 2026-08-04, see 0a. The
  TX protocol overhead list is now exhausted - what remains is the SPI clock
  itself (section 3).

## 6. TCP echo - FIXED, see 0b. Old analysis kept below for the record

The two receive-side bugs found earlier (window lie, dup-ACK fifth condition)
were real and their fixes stand - they took echo from 0.3-0.6 to 1.4-3.1. The
remaining gap to ~7 was the PAWS bug. The "untried idea" this section used to
end with (a window that reflects absorption while sending) is superseded by
section 1's honest-accounting direction.

## 7. Historical: unexplained echo numbers - NOW EXPLAINED

The 3.32-vs-0.46 bistability across identical builds was almost certainly the
PAWS bug: whether the fatal ACK/data interleaving occurs depends on service-
pass timing, which differs run to run with an identical binary. The window lie
(section 6) contributed the drops once the queue stopped draining. Both are
fixed; the bistability is gone (five consecutive runs within +-1 %).

## 8b. Watch items - DEEP-CHECKED 2026-08-04 (afternoon), all three resolved

**`spi_errors` (the µs bus holdoff): SWD/RTT REFUTED, TCP-echo-correlated.**
The A/B nobody had run: an identical battery with the uc_log RTT printer
attached (SWD polling the whole time) and detached gave 7 vs 8 wedges - the
debugger is innocent. Per-test-type correlation: TCP echo x3 = 10 wedges,
upload x3 = 1, download and udp-echo = 0. So the trigger is mode 3's gapless
clocking under TCP echo's chain-turnover pattern specifically. Anything
deeper needs a scope on the bus; at ~1 wedge/min of TCP echo, each costing a
<=5 ms soft recovery and one retransmitted frame, it stays a non-issue.

**`rsr_unstable`: benign by construction.** The sampler reads Sn_RX_RSR
until two consecutive reads agree (the register can tear); under
back-to-back reception the register legitimately moves between reads, so the
8-try bound occasionally trips and the accepted value is length-validated
downstream. Did not fire once during targeted UDP floods + an 8-way parallel
upload. Also fixed on the way: `healthy()` treated bounded recoveries
(spi_errors, rsr_unstable, stage_drops, send_timeouts) as ill health - it
now reports only real malfunction (resets/re-inits: forced_flushes,
socket_reopens, rx_stalls, link_timeouts, cmd_q_stalls).

**Shared-arena window race: did not manifest.** `tcp_rx_short_accept` stayed
zero through UDP floods and an 8-way parallel bulk upload - the strongest
stressor this LAN can produce. The counter remains the tripwire.

## 8c. UDP echo loss - ROOT-CAUSED 2026-08-04: not stage_drops, and largely physics

The old claim ("stage_drops backpressure") was stale and WRONG. Instrumented:
of 24 414 offered datagrams, `frames_received` only counted 18 758 - the
missing 23 % died in the **W5500 chip's 16 KB RX ring overflow**, before any
counter on the device (the documented invisible drop). Everything actually
received was echoed; stage_drops was ZERO.

The mechanism is the shared SPI bus: echoing X Mbit/s costs X in (reads) plus
X out (writes) on one ~35 Mbit/s effective bus, and the test offers ~19.
Excess inbound has nowhere to go but the chip ring, which overflows
invisibly. Improvement shipped: `RxBatchMaxFrames` 4 -> 8 (A/B'd against 4
and 12; 12 is past the knee) amortises the per-batch RSR/commit overhead -
udp-echo 18 700 -> 19 480 echoed (+4 %), TCP upload +0.7 Mbit/s, nothing
regressed. The remaining ~20 % loss at the offered rate is the bus ceiling,
not a defect: the correct metric is echoed THROUGHPUT (now ~15.2 Mbit/s
round trip), not loss %.

## 8d. Test-suite expansion 2026-08-04: IPv6, mDNS, PTP, soak

- **`scripts/net_ipv6.py`** (NEW): 9 tests over the link-local address -
  ping6 x2, TCP echo (byte-exact) / bulk / refused, UDP echo / refused /
  FRAGMENTED (1800 B, exercising v6 reassembly AND TX fragmentation), mDNS.
  **9/9 on first validated run.** The probing that built it found the stack
  fully dual-stack and two false alarms worth remembering: port 7 is not a
  service port (services: TCP 8080-8083, UDP 9000-9002), and Linux only
  delivers ICMPv6 port-unreachable on a CONNECTED UDP socket.
- **`scripts/mdns_query.py`**: now importable (`query()`), auto-appends
  `.local` - querying without it looks exactly like a dead responder and
  cost a debugging session.
- **PTP**: `ptp_master.py` verified against the device - it slaves, answers
  arrive, path delay ~280 us, offset stable at the crystal drift (~31 ppm).
- **`scripts/soak_runner.sh`** (NEW): cycles ALL suites (net_test +
  robustness `--api both`, net_ipv6, mdns, ptp, net_soak 2-min mixed load)
  against the device for a chosen duration, failing a cycle if any suite
  fails or any MALFUNCTION counter moves (fault counters, not the
  bounded-recovery ones, which it records as info). Reports to
  `build/soak_logs/<timestamp>/summary.txt`.

### First one-hour soak: PASSED (2026-08-04, build/soak_logs/20260804_142132)

14 cycles, 83 suite passes, **zero malfunction-counter movement in every
cycle** - not one stall, reset, reopen or flush across an hour of continuous
maximum abuse. One failure total: cycle 2's udp-echo read 19/20, a
test-strictness flake fixed mid-run (one retry per datagram; echo is
idempotent). Totals over the hour, all in the benign/bounded category:
`spi_errors +1655` (the mixed-load test is the heaviest wedge trigger yet,
~28/min - every one recovered in <=5 ms, the 250 ms watchdog never fired),
`stage_drops +33k` (flood backpressure), `rsr_unstable +4`,
`tcp_paws_dropped +84` (the robustness suite's deliberate replay/garbage
injections, correctly rejected). Temperature stable at 38.8 C throughout.

## 8. Traps this project keeps re-learning (keep, they generalise)

**An unbounded drain loop in the application is the same bug as an unbounded
wait in the driver.** Bound every loop; 8 buffers per pass keeps the window
open without owning the CPU.

**A watchdog must measure PROGRESS, not wall time.** The RX batch watchdog
fires only when nothing moves; the command-queue soft recovery times from the
last retired command.

**A driver's own counters cannot see every failure.** The PAWS bug produced
zero evidence on the device: the frames left correct and died inside the
peer's TCP. When device counters and path counters disagree, capture packets -
`dumpcap` works without root here (wireshark group), and `nstat`'s
TcpExtPAWSEstab / TCPOFOQueue / TCPDSACKOldSent tell you whose story is true.

**`pkill -f <pattern>` kills your own shell** if the command line carrying it
contains the pattern. Use `pkill -x` (mind the 15-char name limit) or narrower
patterns; this bit twice more this session.

## 9. What the radio found that the wire never could (2026-08-05)

Three defects, none of which the W5500 bench could ever have produced. Worth
reading as a set: each one was invisible because the wired link happens not to
have the property that exposes it.

### 9a. IPv6 fragments never reassembled - FIXED

`net_ipv6.py udp-frag` scored 0/5, and injected fragment pairs 0/10. The
fragments were arriving; `frames_received` counted them and
`fragments_dropped` counted exactly one per pair.

**Root cause: the fragments arrive in REVERSE order, and reassembly accepted
only in-order.** Device-side trace (temporary log in `Ipv6::reassemble`):

    v6frag: id 3735879680 off 1448 len 360  more 0 -> DROP    <- arrives first
    v6frag: id 3735879680 off 0    len 1448 more 1 -> held

Every pair, without exception. The old `FragmentReassembly.hpp` comment
defended in-order-only as "a considered trade... not worth paying for traffic
that is itself rare". On a wireless path it did not drop rare traffic, it
dropped ALL of it - and RFC 8200 s4.5 requires order-independent reassembly.

How it was pinned down, since "reordering" is easy to assert and hard to
prove:
- Spacing the same two fragments apart fixes it, monotonically: 0 us 0/10,
  200 us 1/10, 500 us 7/10, 1 ms 7/10, 50 ms 10/10. So it is a race, not loss.
- It is NOT size-driven: two EQUAL 904-byte fragments reverse just as
  reliably as 1448+360.
- It is NOT the driver batching: the reorder window is sub-millisecond, well
  inside the 2 ms `pump_rx` budget, yet 500 us already mostly fixes it. Frames
  in one batch are handled fine. The reordering is upstream of us (host
  transmit steering and the air).
- A 1514-byte frame echoes fine at any size, so it is not a frame-size limit.

**Fix:** an 8-byte-granule bitmap per context (40 bytes at a 2560-byte
buffer - not the per-context hole list the old comment feared). Fragments are
accepted in any order; completion is decided by CHECKING BITMAP COVERAGE, not
by a byte count an overlap could inflate. RFC 5722 overlap handling came with
it: an exact re-send of held granules is ignored as the retransmission it
usually is, a partial overlap discards the datagram.

Result on hardware: back-to-back pairs **10/10 reassembled, 0 dropped**;
`udp-frag` 5/5; IPv6 suite 9/9.

This is SHARED code - IPv4 uses it too - and the wired board could not be
re-validated in the same session (one J-Link, one board). That is why
`test/unit/test_fragment_reassembly.cpp` exists: 22 checks under ASan+UBSan
covering all six arrival orders of three fragments, duplicates, partial
overlap, bounds, granule alignment, disagreeing final fragments, fragments
past a known total, interleaved datagrams, and timeout reclaim.

### 9b. TCP windows were sized for the wire, not the radio - FIXED

A single TCP connection was pinned near 6 Mbit/s while UDP managed 30 on the
same radio in the same minute. Four parallel streams reached 14.8, which is
what identified it as per-connection rather than bus, CPU or radio.

**Root cause: 4 KiB windows against a ~20 ms loaded RTT.** A connection cannot
carry more than one window per round trip; the radio's RTT is an order of
magnitude worse than the wire's (~4 ms idle, ~20 ms under load - wifi
aggregation and power-save). The wired board never showed it because its RTT
is low enough that 4 KiB is not the binding constraint.

Measured, three runs each, one variable at a time:

                4 KiB      4 KiB      16 KiB     32 KiB    <- rx/tx window
                no arena   arena      arena      arena
      upload    2.45-2.81  2.54-2.91  14.9-15.6  16.6-18.0  Mbit/s
      download  6.28-6.37  4.65-5.11  16.8-17.4  22.8-23.1
      echo      4.53-4.57  3.22-3.42  9.68-9.95  10.9-11.0

Two things fall out of that table. The window was worth 3-6x. And **the arena
is NOT free on the radio** - at unchanged windows it cost 24 % of download and
27 % of echo, which refutes what `ApplicationConfig.hpp` used to claim ("the
radio shows no such penalty"). It is still the right trade, because it is what
makes 32 KiB windows affordable at all (reserving them outright would be
16 x 64 KiB = 1 MiB on a 520 KiB part), but it is a cost being paid, not a
free lunch. Running the arena switch as its own step is the only reason this
is known.

Stopped at 32 KiB deliberately: one stream now gets 23 Mbit/s against a
28 Mbit/s four-stream ceiling, so the rest is device-wide, and on a lossy
medium a bigger window buys bufferbloat rather than throughput. TCP footprint
is 128 KiB either way - the same as the 4 KiB contiguous rings it replaced.

### 9c. The test scripts assumed the wired board's identity - FIXED

`net_ipv6.py` and `mdns_query.py` defaulted to `de:ad:be:ef:00:01` and
`rp2350-wiznet`. Against the radio that produced **two false FAILs that look
exactly like a broken stack**: the suite derived an EUI-64 link-local from the
wrong MAC and probed a device that was not there (0/9, every test failing),
and the mDNS check queried a name no responder answers for. The radio's MAC
comes from the chip's OTP, so it is not even a constant the host could have
known.

`status` on the admin port now reports `mac` and `hostname`, and both scripts
read it, falling back to the old defaults with the origin printed:

    mac 88:a2:9e:d2:90:3d (device), hostname rp2350-cyw43 (device)

Same family as the 21 false PASSes fixed on 2026-08-04: a test that cannot
tell "device is broken" from "harness is pointed at the wrong thing" is not
reporting on the device.

### Also fixed while here

`devcycle.sh` computed its paths as if it lived in `build/` (it is at the repo
root), so it could not run at all - `REPO` resolved to `~/repos` and every
helper path missed. It now derives the repo from its own location and takes
the target as an argument (`./devcycle.sh release_log` for the wired board),
which removes the reason anyone had to keep a second edited copy - the copy is
how it drifted out of sync in the first place.

## 10. Follow-ups from the radio session (2026-08-05)

### 10a. The ioctl counters - the attribution was wrong, and the real bug found

**Correction first: these did NOT happen during the AP/STA switches.** I wrote
that they did; the log says otherwise. The two timeouts were at 02:39:34 and
03:48:36, during the throughput and robustness suites. The role switches were
at 04:53-04:54. Read the timestamps, not the order the counters were noticed in.

**"ioctl_failures 2, ioctl_timeouts 2" was TWO events, not four.** `doIoctl`
counted a dead ioctl once in `ioctlWait` (timeout) and again on return
(failure). Fixed - a timeout is now counted once.

**The real bug is the line immediately before each timeout:**

    cyw43: ioctl id mismatch 12316 != 12572     <- delta exactly 0x100
    cyw43: ioctl id mismatch 33008 != 33264     <- delta exactly 0x100

`sendIoctl` burns an id per ATTEMPT and `doIoctl` retries it while the chip
withholds bus credit, so one logical ioctl owns a run of ids. When the chip
then answered an EARLIER attempt, `parseSdpcm` rejected the reply as stale and
`ioctlWait` sat out its full 500 ms for an answer it had already been handed.
Fixed: the acceptance window now spans every id this ioctl used
(`ioctlIdFirst`..`reqIoctlId`, unsigned 16-bit distance so it survives the
counter wrapping). Genuinely stale replies are still rejected, and now counted
as `ioctl_id_stale` instead of vanishing into a debug log.

**`ioctl_failures` never counted what its name promised.** It was documented as
"calls that returned an error" but only ever incremented on timeout; a chip
that answered "no" incremented NOTHING. Now the error status is counted and the
failing call is named, which immediately explained the constant: every boot,
this firmware rejects exactly three iovars -

    cyw43: iovar "apsta" failed, status 0xfffffffb
    cyw43: iovar "ampdu_rx_factor" failed, status 0xfffffffb
    cyw43: iovar "mfp" failed, status 0xfffffffb

They are tuning/capability hints and the radio works without them, so they are
left in place - but they are now visible rather than being three silent
failures a real one could hide behind. `mfp` (802.11w management frame
protection) being rejected is a loose end worth remembering next to the
first-join key-exchange timeout, since both live in the same negotiation.

`healthy()` does not fold in `ioctl_failures`, so a normal boot reading 3 does
not change the health verdict.

### 10b. Stack high-water: measured, and the floor was four times too low

**Measured peak: 16824 B (`wifi_release_log`), 17224 B (`wifi_sanitize`).**
Both plateau during boot and never move again through 22/22 throughput, 24/24
robustness, 9/9 IPv6 and a full AP/STA cycle. `src/StackUsage.hpp` paints the
unused stack at the top of `main()` and scans for the deepest word that is no
longer the marker; `status` reports `stack_used`/`stack_capacity`, and the log
prints a line only when the high-water actually moves.

**The RAM accounting confusion, settled.** Both numbers were real and neither
was the one you want:

    arm-none-eabi-size   bss 489400  = .stack (252392) + .bss (237004)
    the linker report    ram 263 KB  = .data + .bss + .noInit, NO .stack

`size` hides the stack inside bss; the linker report omits it. Section sizes
are the honest view: ~510 KiB of 520 KiB committed.

**But the 246 KiB stack is NOT a reservation to reclaim.** The SDK links in two
stages: it measures the real sections, then hands the stack all remaining RAM.
The stack is the leftover, so growing `.bss` simply shrinks it. Which also
means an earlier statement in this project - that there was "no RAM headroom"
for bigger buffers - was wrong: the headroom was there, held by the stack.

**What was actually broken: `MIN_STACK_SIZE` defaulted to 4k against 17 KiB of
real usage.** That figure is the tripwire the link asserts on. At 4k, buffers
could have grown until the stack no longer fit, the link would still have
SUCCEEDED, and the failure would have arrived at runtime as corruption next to
`.bss`. Now set to 32k in `CMakeLists.txt` (~1.9x measured), and verified to
actually fire: setting it to 400k fails the link hard rather than silently
producing an image.

`kvasir_executable_variants` did not forward `MIN_STACK_SIZE` at all, so it
gained a passthrough (`Kvasir_SDK/cmake/util.cmake`), opt-in and defaulting to
the old behaviour.

**Not yet measured: the wired build.** The W5500 driver's call depth is its own
question, and 32k is a guess for it until the board is back.

### 10c. The three rejected iovars - all fixed, and what the fix disproved

`0xfffffffb` is not a generic error. It is **-5 = BCME_NOTDOWN**, "the device
is not down" - the firmware refusing a setting that may only be changed while
the interface is down. (`0xffffffe9`, seen elsewhere in the log, is -23
BCME_UNSUPPORTED, which is the genuinely-not-available answer.) Reading the
code as an error number rather than an opaque constant is the whole diagnosis.

**`apsta` and `ampdu_rx_factor`:** applied in `State::wifiCfg`, which already
runs BEFORE our `WLC_UP` - so the natural assumption is that the interface is
down. It is not: **the chip comes out of firmware start already up.** Sending
`WLC_DOWN` before the config block fixes both. `Wlc::down = 3` was not even in
the enum.

**`mfp`:** was set in `pmkDelay`, per join, with the interface definitely up -
so it could never have worked. Moved into the same down-phase block. 802.11w
management frame protection is now actually enabled for the first time; the
value is unconditional because MFP only has meaning inside an RSN handshake.

Result: `drv.ioctl_failures` 3 -> **0** on every boot.

**Your hypothesis that `mfp` and the first-join failure were the same
negotiation: falsified.** Five boots with `mfp=1` and five with `mfp=0`, same
firmware otherwise:

    mfp=1   fail fail OK fail OK     (3/5 first-join failures)
    mfp=0   fail fail OK fail OK     (3/5, identical status every time)

So MFP neither causes nor cures it, and enabling it is a safe change. It also
explains an apparent shift: earlier boots failed with the pskSup key-exchange
timeout and later ones with an auth timeout. That is the bench AP drifting over
a five-hour session, not anything this driver did.

### 10d. Two more silent-failure holes the above exposed

**`doIoctl` returned true whenever a reply ARRIVED**, error or not. So "the chip
said no" and "the chip said yes" were the same answer to every caller - which is
precisely why `applyIovars` could reject three iovars on every boot while its
own `UC_LOG_W("iovar rejected")` path never fired once. It now returns the
chip's verdict. Every existing failure path (the `setSsid` join trigger, the
iovar tables) becomes real for the first time.

**An auth TIMEOUT was being punished as a bad passphrase.** `Event::auth` with
any non-zero, non-6 status set `JoinError::badauth`, which serves the 10 s
`BadAuthBackoff`. But status 2 is TIMEOUT (and 5 is NO_ACK) - transient RF
conditions that say nothing about credentials, and they hit 3 boots in 5 on this
bench. Now retried on the ordinary 1 s backoff, with the status logged:

    before   join failed 3.90 s -> retry 13.90 s -> associated 16.77 s
    after    auth timeout 3.90 s -> retry  4.91 s -> associated  7.79 s

**~9 seconds off every affected boot.** A genuine refusal still takes the hard
backoff - a wrong passphrase does not improve by being retried quickly.

Verified after all of the above: 22/22 `--api both`, 24/24 robustness, 9/9
IPv6, 15/15 mode-cycle, 8 targets clean, no warnings.
