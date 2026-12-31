# Testing the network stack

Suites in increasing order of hostility. All of them run against a live device
on the network; none of them need the debugger.

| Suite | Needs privileges | Question it answers |
|---|---|---|
| `scripts/run_all.sh` | no | **Every suite below, in one command.** Start here. |
| `scripts/net_t1s.py` | no | On a 10BASE-T1S board: does the SPI bus to the MAC-PHY carry correct words, and does the segment agree with itself? See [T1S_LAB.md](T1S_LAB.md). |
| `scripts/soak.py` | no | Every suite below, **in a loop for hours** - with per-cycle statistics. |
| `scripts/net_services.py` | no | Do mDNS, DNS, SNTP, PTP, slook and the [diagnostics page](Diagnostics.md) actually WORK? |
| `scripts/net_test.py` | no | Does the happy path work, and how fast? |
| `scripts/net_scenarios.py` | no* | Does it behave in the situations a deployed device meets? |
| `scripts/net_robustness.py` | no | Does the stack survive abuse and keep serving? |
| `scripts/net_rawtest.py` | **yes** | Does it survive packets the kernel would never build, and the attacks in [Security](../../kvasir_devices/docs/Net/Security.md)? |
| `scripts/ap_cycle_test.sh` | no | Does the device rejoin every time the AP disappears? |
| `scripts/net_wrong_passphrase.py` | no (moves this host's WiFi) | After a wrong passphrase: does the board raise its access point, and come back without a reset when the right one is entered there? |
| `scripts/net_mode_cycle.py` | no | Does **every service** come back after the radio changes role? |
| third-party suites | **yes** | What do tools written by other people find? |

## Tools, so the same shell is not written twice

**Start here: `scripts/dev.sh`.** One entry point for everything you do at the
bench, with the host and target remembered in `build/.devrc`:

```sh
./scripts/dev.sh flash                  # build, flash, PROVE the running image, no suites
./scripts/dev.sh admin status           # any admin command
./scripts/dev.sh health                 # reboot / wedge / dead, as a verdict
./scripts/dev.sh suite t1s              # a suite, --iface worked out for you
./scripts/dev.sh measure -- <cmd>       # counters before/after whatever you ran
./scripts/dev.sh repeat 3 -- <cmd>      # N runs, median and spread
./scripts/dev.sh watch build/soak/x.log # the significant lines of a running run
```

Every one of those was typed by hand, repeatedly, on 2026-08-27, and three were
typed wrong at least once - the flash-and-check chain silently did nothing twice
because the shell had drifted into `build/`. `dev.sh` resolves paths from its
own location, so where you are standing does not matter.

`repeat` exists because three runs is this project's measurement rule, not a
preference, and it reports the SPREAD next to the median: a median with a 2x
spread is not a measurement, and it says so.

The pieces underneath, if you need them directly:

| | |
|---|---|
| `scripts/net_metrics.py <host> --save f.json` then `--diff f.json` | what moved across a test. **Use this** - four hand-rolled `curl \| join \| awk` versions of it were written before anyone noticed it existed. |
| `scripts/device_health.py [--boot] [--since 30m] [--watch]` | reboot / wedge / dead, as a verdict rather than a line count. Reads the device's own log; needs no network, which is the point when the device has stopped answering. |
| `scripts/testwatch.sh <log>` | the significant lines of a running suite, soak or battery. `--selftest` proves the patterns still match what these scripts print; `--run <log> -- <cmd>` starts something long and tells you how to follow it. |
| `scripts/device_log.py --mark` / `--report` | attach the device's own log to one test (this is what `run_all.sh` does). |
| `scripts/expect.sh check build/soak/<run>` (or `check <log> scripts/known/<board>.txt`) | only the DEVIATIONS from `scripts/known/<board>.txt` (a soak's board from its `config.json`) - NEW failures, entries that EXPIRED, expire TOO FAR ahead (more than 90 days after the check), name NOT A DATE (2026-13-45) or have NO EXPIRY / NO REASON (the `# TODO: why is this expected?` that `record` writes is none), and known ones that RUNS NOW. Exit status 1 for any of the first, 2 for nothing to read, no baseline, or a `--today` that is no day of the calendar. `self-test` checks the reading. |
| `scripts/devlib.py` | the admin port: `admin()` (None if silent), `admin_strict()` (raises), `parse()`. Import it; do not write another copy. |
| `scripts/checked_stream.py` | the byte stream the transfer tests send and check (`cut()`, `first_wrong()`), the same one `TcpSourceService` sends: a table of prime length, so that a lost, doubled or swapped block is seen. Run it for its self-test. A test that needs a payload whose order matters takes it from here, not `b"x" * n`. |

`expect.sh` exists because a soak had three standing failures per cycle and
tracking that number by hand is not a system: cycle 1 showed four and cycle 2
showed three, and the drop was read as "the extra one was transient" when in
fact a first-cycle-only suite had left the count and the extra failure was still
there. Fifteen cycles of that and a genuinely new failure is invisible. A known
failure belongs in `scripts/known/<board>.txt` **with its reason and an expiry**
(`fail <test>  expires=YYYY-MM-DD  # why`, the date at most 90 days ahead) - an
entry without them is a habit, not a decision, and excuses nothing; so does one
`record` wrote, until its placeholder is replaced by the reason - and the file is a
debt, not a pass.

`devlib` exists because `def admin(...)` had been written **eight times** here and
the copies had quietly become four different functions: one did a single
`recv(256)` and never looked for the `end` sentinel, two raised where five
returned `None`, and there were three different termination tests and three
timeouts. Those are the differences that make a suite hang, or truncate a reply,
on a device that is merely slow. Both error styles are kept because both have a
real caller - a suite whose job is to notice silence wants `None`, one that
treats silence as a harness bug wants the exception - and a suite with its own
timeout binds it with `functools.partial` rather than editing the shared
default. `net_scenarios` keeps a raw socket on purpose; the comment there says
why.

The first two exist because the same twenty minutes of ad-hoc `grep | awk` was
spent three times in one morning telling a reboot from a wedge, and the third
because a hand-written watch filter matched none of the formats in this
directory and reported a six-hour run with eleven device reboots in it as
silence. A filter nobody has tested against a real log is not a filter.

There are also host-side suites that need no device at all: deterministic unit
tests (`kvasir_devices/test/net/`, including one test per attack in
`test_net_security.cpp`) and the fuzzers (`kvasir_devices/test/net_fuzz/`).

```sh
just --justfile ../kvasir_devices/justfile net clang    # or gcc; ctest label net
```

| Unit suite | What it pins down |
|---|---|
| `test_tcp_recovery` | RTO, congestion control, fast retransmit, the persist timer |
| `test_tcp_transfer` | Bulk transfer, borrowing views, the hybrid receive queue |
| `test_net_security` | One test per attack in [Security](../../kvasir_devices/docs/Net/Security.md) |
| `test_arena` | The shared ring arena, and that TCP cannot tell which storage it has |
| `test_wscale` | Window scaling negotiation and arithmetic (RFC 7323 §2) |
| `test_tcp_options` | Timestamps, PAWS, SACK, malformed option areas, and the feature switches |
| `test_link_cycle` | The network going down and up: socket rebinding, slot reclamation, no leaks |
| `test_dns_sntp`, `test_ptp`, `test_mdns` | The utility protocols |

`test_tcp_options` is the one that *measures* rather than asserts: it runs the
same two-hole loss pattern through a SACK connection and a NewReno one and
prints how many holes each repaired from the same burst of duplicate ACKs.

## Happy path

```sh
./scripts/run_all.sh 10.42.0.65          # everything, in order
./scripts/net_test.py 192.168.1.186 -m all
./scripts/net_test.py 192.168.1.186,2001:db8:0:1:8aa2:9eff:fed2:903d -m all
```

Covers ping (including fragmentation), ARP/NDP, TCP echo/upload/download (and
four downloads at once), UDP echo/upload/download, multicast, and correct
refusal on closed ports, for IPv4 and IPv6.

The throughput streams set TCP_NODELAY and the host's quick-ACK (TCP_QUICKACK 1, set again after every read, so the
host ACKs at once and the run measures the device, not the host's delayed-ACK timer). `--no-quickack` turns the
quick-ACK off for a run: TCP_QUICKACK 0 on every stream, set again after every read - Linux's delayed-ACK
("pingpong") mode, an ACK for every second full-sized segment or on the delayed-ACK timer. Per socket, no root;
a route with `quickack 1` would override it. Off by default; it is for runs that ask whether the host's pure ACKs
change what the device does (the T1S echo/1 mode):

```sh
./scripts/net_test.py <t1s-board> -t -m echo -p 1 --seconds 10 --no-ping --no-quickack
```

A UDP echo is compared with the datagram that went out under its number (a cut of the checked stream that starts
elsewhere for every datagram, `checked_stream.cut`): an echo with two octets swapped is `DAMAGED` and fails the
case. A ping that goes unanswered is attributed: `scripts/echo_blame.py` reads the stack's echo counters
(`icmp_received`, `icmp_echo_replies`, `icmp_echo_replies_unsent` and the `icmpv6_` ones) around the run and the
case's line says whether the request never reached the stack, was left unanswered, or was answered and lost
behind the link.

## Scenarios

```sh
./scripts/net_scenarios.py 192.168.1.186
./scripts/net_scenarios.py 2001:db8:0:1:8aa2:9eff:fed2:903d      # same tests over IPv6
./scripts/net_scenarios.py 192.168.1.186 -t slow-reader -t mixed-load
./scripts/net_scenarios.py --list
```

The shapes of real traffic, rather than correctness of a single exchange:

| Scenario | What it is really testing |
|---|---|
| `active-connect` | the device opening a connection *to us* - a completely separate branch of the state machine that nothing else exercises |
| `client-bulk` | real traffic, both ways and byte-checked, on the connection the DEVICE opened |
| `client-refused` | it dials a port nobody serves: the RST must free its one outbound slot |
| `client-peer-closes` | the server hangs up first - CLOSE_WAIT, which the control service used to sit in for twenty seconds |
| `client-abrupt-reset` | the server resets it mid-connection |
| `client-repeat` | eight dials in a row; one outbound slot makes the Nth dial a leak detector |
| `client-while-busy` | dialling out while the link is saturated |
| `arena-starvation` | connections nobody reads must not leave the arena empty for everyone else (docs/TODO.md 00000a) |
| `talker-starvation` | a small talker that came first (20 octets every 50 ms) and then as many uploads as the receive ring has frames: no upload may stand still for more than 2 s |
| `idle-resume` | a connection idle past the keepalive time still works (MQTT, Modbus, any control channel) |
| `full-duplex` | send and receive at full rate at once, byte-checked |
| `pool-saturation` | every slot busy and carrying traffic, none starved |
| `slow-reader` | a peer that reads far slower than the device sends |
| `integrity` | 4 MB echoed, sha256 compared |
| `half-close` | we stop sending, the device must finish its reply |
| `tiny-writes` | hundreds of one-byte writes, in order |
| `abrupt-reset` | clients that die mid-transfer (RST, not FIN) |
| `mtu-boundaries` | payloads at MSS-1, MSS, MSS+1, 2·MSS… |
| `mixed-load` | every service at once |
| `lossy-link` | loss and reordering via `tc netem` (needs `sudo ./scripts/enable_netem_tests.sh` once) |

Every scenario is followed by an ordinary echo exchange, because surviving a
scenario and still working afterwards are different claims.

Every echo is a cut of the checked stream, the short ones too (`tiny-writes`,
`mtu-boundaries`, each payload from where the one before ended, and the rounds
of `client-bulk`): their old payloads, `i % 251`, `i % 253` and a pattern that
came round again after 256 rounds, read right with a block echoed from one
period too early. `net_scenarios.py --self-test` (in the host checks) runs each
against an echo on the loopback that does exactly that, and `mtu-boundaries`
against one that hands a connection the bytes the one before it sent; each
must fail and name the offset. `usb_tty_test.py`'s `sink` payloads are the
checked stream as well - the device answers an Adler-32, and the old 256-byte
patterns gave the same sum after four packets were lost and four others came
twice; its `--self-test` (in the host checks) checks that against a fake port.
The device's `blast` still sends `offset % 251`: a lost or doubled block shows
in the length and the `done` after it, an exchanged pair of 251-byte multiples
does not.

**`arena-starvation` reproduces, in three seconds, the failure that took an 8 h
soak to catch once**: four connections that write and never read used to leave
the shared ring arena empty, and the next connection to establish could not
queue a single byte - the device accepted a download and sourced nothing, and
the admin port stopped answering. It is the regression test for
`docs/TODO.md` 00000a, and it fails on any build without the arena floor.

**`talker-starvation` needs exactly as many uploads as the ring has frames**:
one fewer and nobody has to wait for a turn. It reads that number off the
window the first connection of an idle device is offered - the whole ring - so
it holds for any link without a table. Asked twice a second apart (three times
when the two differ, and the largest counts); if they differ, or the device
counted segments of somebody else meanwhile, or the client has no timestamps
(whole segments of 1460 octets can hide a frame), uploads that all moved prove
nothing and the case is a SKIP, not a PASS. The radio has no such ring but
shares its receive memory: there as many uploads come as it takes connections,
and it showed the same fault. Uploads that were accepted, sent two
segments and then waited until the talker's own offer was used up are what it
is for - at a window of 0, on a ring of two frames also with a segment offered,
so the window is told and not judged. `net_test`'s uploads all start together
and send alike.

**The client scenarios found the control service holding its outbound slot**
for the full twenty-second lifetime after the peer's FIN, so a second
`connect` in that window was silently ignored (docs/TODO.md 00000c).

**`slow-reader` found a real deadlock**, which is the reason the suite exists:
a peer reading slowly caused the device to stop sending permanently. Two bugs
behind it, both now covered by unit tests as well - see the persist-timer
invariant in [Tcp](../../kvasir_devices/docs/Net/Tcp.md#invariants--gotchas).

## Robustness (no root)

```sh
./scripts/net_robustness.py 192.168.1.186
```

Every test deliberately abuses the device and is then followed by a **recovery
check** — an ordinary echo round-trip. A test passes only if the abuse was
survived *and* normal service resumed. Covers RST storms, connection-pool
exhaustion by idle peers, data after half-close, zero-window stalls, random
binary payloads, malformed datagrams, fragmentation (in-budget, over-budget,
and interleaved senders), packet-pool draining, closed-port floods and rapid
reconnect churn.

## Raw packets (needs root)

```sh
sudo ./scripts/net_rawtest.py 192.168.1.186
./scripts/net_rawtest.py --check      # just report whether it can run
./scripts/net_rawtest.py --list       # test names
./scripts/net_rawtest.py 192.168.1.186 -t syn-flood-silent   # run one test
```

Injects packets the kernel will not build for you: corrupt IP and UDP
checksums, impossible header lengths, bogus version nibbles, lying UDP length
fields, overlapping and abandoned fragments, forged TCP segments with stray
flags, impossible TCP data offsets, and two kinds of half-open SYN flood. As
above, each is followed by a recovery check — the stack is allowed to ignore
anything malformed, but it must keep serving.

It also runs the attacks from
[Security](../../kvasir_devices/docs/Net/Security.md) against real hardware:

| Test | Attack |
|---|---|
| `blind-rst` | forged resets against a live connection (RFC 5961) |
| `isn-predict` | samples initial sequence numbers and looks for a stride |
| `smurf` | broadcast ping amplification |
| `arp-flood` | cache flooding, interleaved with replies spoofing the tester |
| `path-mtu` | forged "fragmentation needed" quoting a real segment from the device |
| `keepalive-reclaim` | peers that establish a session and then genuinely vanish |
| `tcp-reorder` | segments delivered 3-1-2 must be reassembled as 1-2-3 |
| `fast-retransmit` | three duplicate ACKs must beat the retransmission timeout |
| `initial-window` | the first burst must be bounded by cwnd, not by our window |

### Impersonating hosts that do not exist

The last four drive a whole TCP connection from raw sockets on behalf of an
address nobody owns, answering the device's ARP requests for it. That is the
only way to test some things at all:

- A real kernel socket **cannot vanish** - the kernel answers the device's
  keepalive probe with a RST, which is the one case keepalive is not for.
- A kernel socket **acknowledges what it receives**, so the acknowledgement
  pattern that triggers fast retransmit cannot be produced through it.
- The kernel **reorders nothing**, so out-of-order receive is never exercised.

Two details cost real time and are worth knowing. The ghosts use *our own*
hardware address: an invented MAC is more realistic, but the device's replies
would then be addressed to a MAC this NIC does not own and would be dropped
before the sniffer saw them. And a collector must **acknowledge as it goes** -
without that the device sends one segment and correctly waits, and the test
concludes data was lost when it was only being polite.

These give numbers rather than impressions: fast retransmit recovers in
**0.1-6 ms** against a 60 ms timeout floor, and the initial burst measures
**2144 B = 4 × MSS**, exactly `tcpInitialCwndSegments`.

`arp-flood`'s recovery check is the strongest assertion in the suite: if
either the flooding or the spoofing landed, the device can no longer reach the
machine running the test.

### Why there are two SYN floods

`syn-flood` forges source *ports* but keeps this host's source address, so the
local kernel receives the device's SYN-ACKs, finds no matching socket, and
RSTs them. Each RST tears its half-open connection down cleanly, so the test
proves much less than it appears to: the host is quietly rescuing the device.

`syn-flood-silent` sends from TEST-NET-2 addresses that are off-link and
unrouted, so nothing ever answers the SYN-ACKs. That is what a real half-open
looks like — a station that dropped off the air mid-handshake, or a SYN-ACK
lost on the radio. The device has to retransmit, give up, and reclaim the
connection slot entirely on its own, so the test waits out the retransmissions
before checking recovery.

The distinction was not academic. The device leaked one connection slot per
abandoned half-open and stopped answering SYNs for good after about twenty of
them, while `syn-flood` reported `[PASS]` throughout. See the `used` invariant
in [Tcp](../../kvasir_devices/docs/Net/Tcp.md#invariants--gotchas).

### Privileged setup: three one-time commands

Three suites need a capability the test process should not hold. All are handled
the same way — a small root-owned helper that holds the capability, is given no
pass-through of its arguments, and hands the unprivileged test only the result:

```sh
sudo ./scripts/enable_raw_tests.sh      # CAP_NET_RAW  -> net_rawtest.py, 21 tests
sudo ./scripts/enable_netem_tests.sh    # CAP_NET_ADMIN -> net_scenarios.py lossy-link
sudo ./scripts/enable_t1s_tests.sh      # CAP_NET_ADMIN -> PLCA, t1s_contention.py
```

After those, both suites run as your normal user with no password prompt, and
`./scripts/run_all.sh <ip>` is fully green. Until `enable_netem_tests.sh` has
been run, `scenarios` reports **FAIL** — deliberately, because `lossy-link`
SKIPs and this suite counts a skip as coverage lost rather than as a pass.

`tools/netem_helper.c` is shaped as a *lease* rather than an add/delete pair: it
installs the qdisc, prints `ready`, and removes it again when its stdin closes.
That is what stops a crashed or killed test run from leaving 20 ms of delay and
5 % loss on the test interface, where it would silently distort every
measurement afterwards and look exactly like a regression. It accepts only an
existing interface name, a loss percentage up to 20 (nobody cuts an address off
with it) and one host's IPv4 address; everything else is fixed inside the
helper, so no other `tc` operation can be expressed through it.

Only what the host sends **to that address** is impaired: a radio board hangs on
the port that carries the home network's traffic too. The root is a `prio` with
`fq` for everything and `netem` for what one filter picks (IPv4 to the board).
What the board sends was never impaired. An interface with a root qdisc that is
not the kernel's default is refused, and `lossy-link` SKIPs for a board given by
its IPv6 address. `scripts/netem_self_test.py` (in the host checks) proves it
with packets, in a network namespace of its own. A helper installed before that
takes no address: `lossy-link` SKIPs with it and says so, until
`enable_netem_tests.sh` has run again.

`tools/t1s_plca_helper.c` is the same lease, for the same reason: a PLCA
configuration left behind on a stick fails in the direction that looks like dead
hardware rather than like a stale setting — a node whose identifier is not below
the coordinator's node count is never granted a transmit opportunity
(DS60001734F 7.2), so it comes up, reports PLCA fine, and never speaks. It adds
one restriction the other two have no equivalent of: **it refuses any interface
that is not an EVB-LAN8670-USB** (USB `184f:0051`). The capability could
otherwise reach the wired test network, the radio, or the machine's own NIC, and
this way a bug in a caller cannot. `to-tmr` and the burst parameters are never
caller-supplied — they are read back and written through unchanged, because the
transmit-opportunity timer must be identical on every node on the segment.

To undo any: `sudo rm -f /usr/local/libexec/kvasir-rawsock /usr/local/libexec/kvasir-netem /usr/local/libexec/kvasir-t1s-plca`

#### The alternatives, and why the helper is preferred

Raw sockets need `CAP_NET_RAW`. Two other options exist, in order of preference.

**Option A — capability on the interpreter copy (no sudo at all).** Cleanest,
but grants raw-socket rights to that interpreter for every script it runs, so
use a dedicated copy rather than the system python:

```sh
sudo cp /usr/bin/python3 /usr/local/bin/python3-nettest
sudo setcap cap_net_raw,cap_net_admin+eip /usr/local/bin/python3-nettest
python3-nettest ./scripts/net_rawtest.py 192.168.1.186
```

**Option B — a narrow sudoers rule.** Allows exactly this one script, with no
password. Create the file with `visudo` so a syntax error cannot lock you out:

```sh
sudo visudo -f /etc/sudoers.d/nettest
```

Put this in it (adjust the user name if it is not `dominic`):

```
dominic ALL=(root) NOPASSWD: /home/dominic/repos/kvasir_work/wiznet_playground/scripts/net_rawtest.py
```

The path is absolute and must match this checkout exactly — a sudoers rule does
not follow the repository. The tree moved under `kvasir_work/` on 2026-09-08, so
an entry written before then names a path that no longer exists and the raw
tests will ask for a password instead of running.

Then:

```sh
sudo chmod 0440 /etc/sudoers.d/nettest
sudo ./scripts/net_rawtest.py 192.168.1.186
```

Two caveats worth understanding before you do this:

- The rule points at a path **you can write to**. Anyone able to edit that
  script gets root. That is acceptable on a personal development machine and
  not acceptable on a shared or production one. To close the hole, copy the
  script to a root-owned location and point the rule there instead:
  `sudo install -o root -g root -m 0755 scripts/net_rawtest.py /usr/local/sbin/net_rawtest.py`
  and grant `NOPASSWD: /usr/local/sbin/net_rawtest.py`.
- Because the script starts with a `#!` line, sudo executes the interpreter on
  your behalf; the rule still matches on the script path, which is what you
  want.

To check the rule took effect:

```sh
sudo -ln | grep net_rawtest
```

## mDNS

```sh
./scripts/mdns_query.py rp2350-cyw43.local 192.168.1.110
```

Queries the device by name both ways it can answer — with the unicast-response
bit set (reply comes back to an ephemeral port) and as an ordinary multicast
query (reply goes to the group). Needs no privileges: port 5353 is above 1024.

If `avahi-daemon` is running it owns port 5353, so stop it first or use the
unicast path only. With avahi running and `nss-mdns` configured,
`ping rp2350-cyw43.local` works directly.

## Third-party suites

Our own tests share our own blind spots. These are written by other people,
against other stacks, and they have earned their place: between them they
found four real issues that everything above had missed.

Enable them once (they need raw sockets; the script explains exactly what it
grants and what it deliberately does not):

```sh
sudo ./scripts/enable_external_suites.sh
```

### nmap OS detection

```sh
nmap --privileged -O -sS -p 8080,8081,8082,9 --osscan-guess 192.168.1.186
nmap --privileged -sT -p- 192.168.1.186          # 65536 handshakes, ~20 s
```

`--privileged` is needed because nmap checks for uid 0 rather than for the
capability the script grants.

OS detection is the useful part: the T1-T7 probes are deliberately malformed
or unusual TCP segments (NULL, FIN+URG+PSH, ACK to a closed port), and the
resulting fingerprint is a compact description of how the stack behaves at the
edges. Two things to read in it:

- `SEQ(SP=...%GCD=...)` — initial sequence number predictability. `GCD=1` with
  `SP` above roughly 0x100 is what a keyed ISN looks like. A small `SP` with a
  large `GCD` means the ISN is a counter or a clock multiple, which is a real
  vulnerability.
- `TI=`/`CI=`/`II=` — the IP Identification pattern. `Z` (zero) is what we
  want; `I` (incremental) means the device leaks a global packet counter and
  can be used as an idle-scan reflector.

A fingerprint matching no known OS is expected and fine.

### THC-IPv6

```sh
implementation6  <iface> 2001:db8:0:1:8aa2:9eff:fed2:903d
fragmentation6   <iface> 2001:db8:0:1:8aa2:9eff:fed2:903d
```

**Read `implementation6`'s output carefully: `PASSED` means "we got a reply",
not "the device behaved correctly".** For a malformed or illegal packet, no
reply *is* the correct behaviour, and the tool prints that as `FAILED`. The
cases worth checking are the ones where the device answered something it
should have dropped — that is how the NDP hop-limit and IPv6 multicast-source
gaps were found.

`fragmentation6` runs 33 fragmentation denial-of-service cases; the assertion
is that the device still answers a ping afterwards.

Deliberately not enabled: the THC flooding tools (`flood_router6`,
`flood_advertise6`, `dos-new-ip6`). They spray the whole link and would
disrupt every other machine on it, not just the device under test.

## PTP

```sh
./scripts/ptp_master.py enp0s31f6 --offset-ms 250 --seconds 60
```

A minimal PTP master to test the device's slave against. `--offset-ms` shifts
the master's clock by a known amount, so the slave's reported
`offsetFromMaster` can be *checked* rather than merely observed: step the
master by 250 ms and the reported offset must move by -250 ms (the sign is
inverted because a master that moves ahead makes us relatively slow).

It needs no sudo - PTP's ports are privileged to *bind*, not to send to, so it
sends with an ordinary socket and sniffs the device's Delay_Req with the
AF_PACKET socket from `enable_raw_tests.sh`.

It does have to join the multicast group, even though it never reads that
socket: without the membership, IGMP snooping never forwards the group to this
port and the device's Delay_Req is dropped by the switch before the sniffer
sees it. That one cost an hour.

## Reconnect stability

```sh
./scripts/ap_cycle_test.sh 12 pico-hotspot 10.42.0.180 wlan0
```

Brings a NetworkManager hotspot down and up repeatedly and waits for the
device to answer ICMP again. Set up the AP first:

```sh
nmcli device wifi hotspot ifname wlan0 con-name pico-hotspot \
      ssid picolab password picolab12345
```

and store it on the board (`./scripts/wifi_settings.py provision --wifi-credentials <a mode-600 file naming it>
<board>`; "WiFi credentials" below).

**The test flushes the host's neighbour cache before every probe, and that is
load-bearing.** Linux parks a neighbour that stopped answering in `FAILED` and
then refuses to ARP for it for up to a minute. Without the flush the run
measures the host's ARP timer and blames the device: the same firmware scored
7/8 with 90-second "failures" before the flush and 12/12 with an average of
13 s after it.

## A wrong passphrase, and the way back

```sh
./scripts/net_wrong_passphrase.py 192.0.2.40 --wifi-credentials ~/.config/kvasir/wiznet_wifi.conf
./scripts/net_wrong_passphrase.py 192.0.2.40 --wifi-credentials FILE --by portal --build-dir build --target wifi_sanitize
```

Gives the board a passphrase that does not fit its network, waits for the access point it raises
(services/ProvisionFallback.hpp), joins that with this host's WiFi and enters the right passphrase there: once over
the admin port, once over the web page, each about a minute. The board has to be back at its home address without a
reset; on a Pico 2 W the access point was up 32 s after the wrong passphrase and the board back 6 s after the right
one. `net_ap.py` is the neighbour of it: there the network does not exist, and a reboot brings the board back.

It needs a WiFi interface that is disconnected, NetworkManager, and the credentials file the board was provisioned
from. One temporary profile of its own is deleted again; the stored profiles, the default route and the interface are
compared before and after. It is in no other script's run, because it moves this host's WiFi; `--self-test` runs its
steps against a made-up board and host. With `--build-dir` and `--target` it proves the image first and prints the
board's own log lines. Names and passphrases are left out of everything it prints (`redact.py`). If a way fails, a
reset puts the board back on its stored network: nothing entered here is stored.

## Radio throughput on a link of its own

The home WLAN is shared, and a number measured there moves by 15 % between two runs of the same image (download 18.0
and 21.4 Mbit/s, 2026-11-05). For an A/B, the PC's `wlan0` gives the radio a link of its own, either way round:

```sh
# the PC is the access point, the board a station (2.4 GHz only: band bg)
nmcli con add type wifi ifname wlan0 con-name kvasir-bench autoconnect no ssid kvasir-bench \
      802-11-wireless.mode ap 802-11-wireless.band bg 802-11-wireless.channel 6 \
      ipv4.method shared ipv4.addresses 10.44.0.1/24 ipv6.method disabled \
      wifi-sec.key-mgmt wpa-psk wifi-sec.proto rsn wifi-sec.pairwise ccmp wifi-sec.group ccmp wifi-sec.psk <pass>
nmcli con up kvasir-bench
printf 'mode sta kvasir-bench <pass>\n' | nc -q1 <board on the home WLAN> 8083   # credentials as words, never built in
# the board answers mDNS as rp2350-cyw43 on 10.44.0.x (mdns_query.query(..., iface_ip='10.44.0.1'))

# the board is the access point (its stored one, `wifi ap`), the PC its client
printf 'mode ap\n' | nc -q1 <board> 8083
nmcli con down kvasir-bench; nmcli con up pico-ap   # the board at 192.168.42.1
```

A reboot puts the board back on its stored network, so the `mode` command follows every reboot (a flash too). On
2026-11-05 the station link gave 26-31 Mbit/s TCP, steady to 1 % between rounds. The board as access point gave 15-23 Mbit/s, with
the rounds 25 % apart: the board's own radio is the limit there (UDP download is pinned at 20.5). `nmcli con down
kvasir-bench` when done; the profile stays, with autoconnect off.

**A whole battery on the PC's AP** (2026-11-24) needs the board to come back to `kvasir-bench` after a reboot. The
`mode sta` above is lost on every reboot, and the suites reboot the board: services' mDNS conflict case, and switch,
ap and dhcp-client to restore it. So store it (the same image as always; "WiFi credentials" below), run, and store
the home network again:

```sh
# a mode-600 file naming kvasir-bench as the station network and the board's own access point; write the PSK into
# it inside the script that makes it (nmcli -s -g 802-11-wireless-security.psk con show kvasir-bench), never on a
# command line you print
./scripts/wifi_settings.py provision --wifi-credentials <that file> <board on the home WLAN>
nmcli con up kvasir-bench
DEVICE_IP=10.44.0.180 ./scripts/devcheck.sh wifi_sanitize --skip-host --wifi-credentials <that file>
./scripts/wifi_settings.py provision --wifi-credentials ~/.config/kvasir/wiznet_wifi.conf 10.44.0.180   # home again
```

- `DEVICE_IP`: not needed when this is the only radio board that answers: `find_board.py` listens on every network
  and takes the one whose `status` names a radio image. NetworkManager's lease for the board's MAC is stable.
- switch, ap and dhcp-client skip there, because `wlan0` is busy as the AP.
- ipv6 and slaac need IPv6 on `wlan0`: `nmcli con modify kvasir-bench ipv6.method link-local` for that run, then
  back to `disabled`.
- The station network is stored on the board until the last line: delete the file afterwards.

## WiFi credentials

The radio's two networks - the one it joins as a station, the one it serves as an access point - are no build
setting (CLAUDE.md: "Secrets never live in a config struct or a build flag"). They are stored on the board, in two
flash sectors of their own (flash 0x1FB000..0x1FCFFF, a Kvasir::Flash::CellStore; the cell and its place are
kvasir_devices' Cyw43StoredNetworks.hpp, which says why there), and given at run time. test_examples' radio examples
read the same cell: what is stored here is there after a flash of one of them, and the other way round.

- **On the admin port**, while the board is on a network (its station's, or its own access point's, 192.168.42.1):
  `wifi sta <ssid hex> [<passphrase hex>]`, `wifi ap <ssid hex> <passphrase hex>`, `wifi forget sta|ap`; `wifi`
  alone says what is stored, never what it is.
- **From a file**: `./scripts/wifi_settings.py provision --wifi-credentials FILE <board>` - what `devcheck.sh`,
  `run_all.sh` and `net_test.py` do with `--wifi-credentials FILE` (`just wifi` and `just suites-wifi` pass
  `~/.config/kvasir/wiznet_wifi.conf` when it is there).
- **Through the probe**, for a board with no network - none stored yet (the first image after the change that took
  them out of the build) or its settings sectors erased: `./scripts/wifi_settings.py hex --wifi-credentials FILE
  --out settings.hex`, then a flash of `settings.hex`.

- **The file**: mode 600 (the scripts refuse one group or others can read), `KEY=value` lines -
  `WIZNET_WIFI_SSID=...`, `WIZNET_WIFI_PASSPHRASE=...`, `WIZNET_AP_SSID=...`, `WIZNET_AP_PASSPHRASE=...`; the value is
  the rest of the line as it is (no quotes), `#` lines and blank lines are skipped, any other line is refused. A role without an SSID is left out. `./scripts/wifi_settings.py check --wifi-credentials FILE` says what is set.
  Nothing prints a value, its length or its hex; `wifi`'s replies and log lines say "stored", never what. A
  passphrase is never logged; an SSID is (the driver's `AP "..." up`, the portal's `joining "..."`: it is on the air
  anyway).
- **An access point without a passphrase is refused** - by `wifi ap`, by `mode ap <ssid>`, by the scripts, and in a
  stored cell (`refused_cells` in `wifi`): anybody in range would be on the network the admin port is on. A station
  may join an open network.
- **Without a station network** the radio does not join and says so once (`wifi: no station network stored`); after
  ProvisionFallback's grace (30 s) it raises the stored access point, whose admin port takes `wifi sta`. A `wifi sta`
  that reaches a station that has not joined is joined at once; one that reaches a joined station, or the access
  point, is kept for the next join (`mode sta`, a lost link, a reboot) - joining at once would drop the connection the
  reply is on. With neither network stored, only the hex flash reaches the board.
- **A store the flash refuses** (`store pending` in `wifi`) keeps the networks in use until a reset and is tried
  again by itself, 10 s after the failure, then after a pause that doubles up to 10 min, until it holds.
- **What the portal or `mode sta|ap <ssid> <passphrase>` joins is not stored**: a reboot brings the board back to the
  stored networks, which is how switch, ap and dhcp-client put it back.
- **The hex** writes both sectors (one cell, the rest erased, so no older cell is left) and is mode 600 with the
  values in the clear: delete it after the flash. A flash of an image leaves the sectors alone where the flasher
  erases only the sectors it writes (the probe's flash, checked on a board on 2026-12-22; J-Link and picotool not
  checked); a UF2 drop on an RP2350 A2 erases the last block of the flash (RP2350-E10), not these sectors.
  How to flash it: as kvasir_probe's install_ab.py composes its hex, a printer's `--hex_file` for one flash, or
  JLinkExe `loadfile`.
- The host checks: `hostcheck.sh` runs host/tests/wifi_settings_test.cpp (the store and `wifi` on a flash in RAM,
  and the cell `wifi_settings.py region` wrote from made-up networks), `run_host_checks.sh` the script's self-test.

## Roaming: the radio on a network of several access points

```sh
./scripts/roam_probe.py 192.168.1.240 --minutes 15 --reboot-every 75 --flood-every 25
./scripts/roam_probe.py --self-test
```

On a network of several access points (a mesh) the CYW43's firmware roams by itself. The driver follows it
(kvasir_devices `docs/Net/Cyw43.md`, "Roaming"): when a roam is complete the station announces itself - an ARP
announcement, a neighbour advertisement for every address, its multicast groups - renews its lease and asks the
routers, and announces once more two seconds later. Without that a station that roams while it has nothing to say
gets nothing until it happens to send a frame: the network forwards to the access point where it last heard it.

`roam_probe.py` measures exactly that. It pings the board once a second for as long as it is told, reads the
board's log of the same span, and prints for every roam the longest run of unanswered requests around it (15 s
before to 30 s after the board's `cyw43: roamed to ...` line). It asks the admin port for the two counters that
have to move together, `drv.roams` and `net.attachment_changes`, before every reboot and at the end (`drv.roams`
is a measurement and is not logged). Once a second on purpose: a board that is asked all the time has a reply on
its way when it roams, and that reply is the frame the network relearns it by.

| exit | verdict | |
|---|---|---|
| 0 | PASS | at least one roam, no counted outage around one longer than `--limit` (5 s), the link never lost, the counters equal |
| 1 | FAIL | one of those is not so; the reasons are printed |
| 2 | NO ROAM | the span had no roam: nothing was tested |
| 3 | VOID | a boot with `reset cause: runLow` in the span (the probe's library resets a board when one of its reads fails): the span says nothing |

**The probe's own doing is not the roam's.** `--flood-every` runs `net_test.py -m udp-echo`, and every flood
starves the echo requests for its 6 to 10 seconds, roam or not; `--reboot-every` asks the board to reboot, which
costs about five. Of an outage only the seconds outside a flood and outside a reboot (from the command to the
first answer after it) are counted.

**When the chip roams is its own decision, and the bench cannot make it** (2026-11-27). On the PC's own access
point there is one access point and no roam. On the house's network of five a roam was never seen from a station
that had been up for more than ten minutes (20 quiet minutes, and 15 with a flood every 45 s: none). It follows
a boot, 13 s to 9 min after the association, with load and without (test_examples `76_wifi_roam`, which sends
nothing, roamed after 18 s in two boots of two): 9 of 11 boots around noon, none of 8 in ten minutes of the
afternoon, 2 in the device check and 6 in the soak right after that. `--reboot-every` with `--flood-every` is the
lever there is; a span without a roam ends with exit status 2 and is run again.

**Why it followed a boot, and what that does to the lever** (2026-11-28). Those boots were resets of an
associated station that had not said it was leaving: the access point still held the association, left the
first authentication unanswered (`auth did not complete (status 2 ..)`), the chip joined what answered and moved
later. Since that day `reboot` leaves the network first (TODO.md 000021, item 16), and six such reboots of six
joined without the repeated authentication. Whether a roam still follows one is not shown; a reset the station
cannot announce is `kvasir_bench.py reset <build> <target>` through the printer - on the house's network that
day it cost the station its broadcast for a minute each time (the DHCP client's silence, the rejoin at 34 s).

**Beside a soak** the probe needs neither option - the suites reboot and flood: `roam_probe.py <ip> --minutes 26
--no-counters`, started when the soak starts. The suites' reboots it takes from the boot lines of the log; their
floods and the `faults` suite's injected drops it does not know, so every outage it reports near a roam has to be
laid beside `results.jsonl` (which suite ran then) and the board's `net: frames_sent` (a board that is flooding
sends thousands of frames in those seconds; a board cut off after a roam sends none). The soak of 2026-11-27
15:40: six roams, the outages near them 0 .. 7.2 s, each inside `faults` or a throughput case, none of the 10 to
24 s that followed four of twelve roams before the driver announced itself.

## Without a board: the application as a Linux process

`host/` builds `src/NetMain.hpp` - the Node, every service, the admin commands, with the W5500 board's traits
(`src/NetTraitsWired.hpp`, the struct itself) - on kvasir_devices' link over a file descriptor instead of a chip,
with ASan and UBSan. `scripts/hostcheck.sh` builds it (`build/host`, a CMake project of its own: no chip, no cross
compiler), gives it a private network namespace (kvasir_devices `test/net_live/net_ns.py`: a tap device, dnsmasq
for the lease and the router advertisements; no privilege, nothing on this machine changes) and runs
`run_all.sh` against its address:

```sh
./scripts/hostcheck.sh                        # every suite of its list
./scripts/hostcheck.sh --quick --only test,scenarios
```

What it is for: a change to a service, to the wiring in `NetMain.hpp` or to a suite script is tried in a minute
and without a probe; a suite can be mutation-tested (break the service, see the suite notice) without flashing;
and the sanitizers see the application at a few thousand times a board's frame rate. What it is not: a test of a
link driver, of timing on the board, of the RP2350 - `devcheck.sh` stays the judge of an image.

Its list of suites is explicit: `services`, `test`, `limits`, `robustness`, `ipv6`, `scenarios`, `faults`, `dhcp`,
`raw`, and `slaac` in a namespace of its own - ten suites, 17 minutes with `--quick`. A skip inside it is a
failure, but for the ones `ALLOWED_SKIPS` in the script names with their reason: the painted stack's high-water
mark (a process has none) and five kinds of the fault suite that are counters of the W5500 driver. What a suite
needs from the outside world the namespace is given: the name the application looks up at start is answered by
its dnsmasq (`net_ns.py --name`), `scripts/host_time_server.py` answers SNTP there, an avahi-daemon of the
namespace's own holds the names the querier is asked for (`scripts/ns_avahi.sh`: no privilege - `/etc/passwd`
bind-mounted so that avahi's user is the namespace's root), and `slaac` runs on a link nobody else advertises on
(`net_ns.py --no-router`). Not in the list: the suites of the other boards. On a machine without avahi
(`ns_avahi.sh can` names what is missing) the services suite's `mdns-lookup` alone is left out, with a note and
its `[SKIP]` line allowed, and every other case and suite runs. Left to itself the suite would try
`avahi-publish` there, which reaches the machine's system bus rather than the namespace's; `net_services.py
--own-responder` (the script's own responder, `avahi-publish` never started) would be safe but leaves `avahi-host`
unchecked, so the case is left out instead. `hostcheck.sh --self-test` (in `run_host_checks.sh`) tries both
readings under made-up PATHs.

Run it alone. With a clang-tidy run of eight jobs beside it `udp-download` showed a loss of 5.4 % and the run
was red; alone the same case shows 0.2 - 0.4 % (the program sends at 3.5 Gbit/s into the script's socket).

The numbers it prints are a PC's (echo above 1 Gbit/s) and say nothing about a board. CI builds the program and
asks it how it is called; the suites need a namespace and the real clock and stay a bench check.

**Across a bad wire.** `./scripts/hostcheck.sh --wire loss=1% --bridge <kvasir_devices build>/net_live/net_bridge
[--wire-seed N]` runs the same list with kvasir_devices' `net_bridge` between the namespace and the program: every
frame both ways through the simulation's wire with that SPEC (`loss=`, `dup=`, `reorder=...,hold=`, `rate=...,queue=`,
`corrupt=`; `net_bridge --help`). The program is the same; what the suites see of it is not. A suite with a fixed
timeout may fail on a lossy wire for that alone - read which case failed and why before calling it the stack's.

**The bridge cells.** `scripts/bridge_cell.py` runs workloads that found what a wire showed - an echo, an upload into
the sink, a slow download into a 4 KiB receive buffer - inside `net_ns.py --bridge`, one cell a seed, against a node
program or, with `--device macvtap:NAME`, a board on a cable; a workload that moves nothing for `--stall` seconds
has hung and fails its cell. `--cell 'lost-updates:--a-to-b loss=100% --a-to-b-only window-update'` loses every
window update the PC sends and nothing else (`net_bridge`'s frame-kind selector), so the device's probe of the
PC's window is what reopens it, on every seed. `--node-arg` passes options to the node (`host_node --sink-pace 64`:
its sink takes 64 octets a millisecond, a slow application whose window the PC has to probe).

## Soak: the same suites, for hours

```sh
./scripts/soak.py 10.42.0.65 --hours 8            # overnight
./scripts/soak.py 10.42.0.65 --cycles 3 --quick   # a shakedown before the long one
./scripts/soak.py --report build/soak/<stamp>     # the statistics, at any time
```

The closing soak of all images is `scripts/soak_all.py` (below).

`scripts/soak.py` runs every suite above in a loop until its deadline and then
answers a question none of them can on their own: *is the device the same
device at hour eight as it was at minute one?*

The single-run suites judge; this one also **measures and keeps**. A cycle that
passes at 22.7 Mbit/s upload and one that passes at 12.1 both print `[pass]`,
and the difference between them is the entire point of a soak - so every
number a suite prints (throughput, loss, latency percentiles) is recorded per
cycle, and the report compares the second half of the run against the first.
Absolute numbers on this board drift between sessions; a drift *within* one
run, against one firmware image on one link, does not have that excuse.

Three other things it does that a plain loop does not:

- **Failures are attributed to a test, not a suite.** "`raw` failed twice in
  thirty cycles" is nearly useless; "`raw/isn-predict` failed in cycles 3 and
  7 and nothing else ever failed" is a lead.
- **A skip is coverage lost.** Same rule the suites themselves follow. It also
  prints every suite it is *not* running and why, because a soak silently
  running eight of twelve suites reports the same green as one running twelve.
- **Silence is not health.** Unreadable metrics after a cycle is a failure of
  that cycle - and a table that ends early is unreadable, not a short one: a
  counter that is missing would read as zero. Each suite carries the device's
  own log for its own window, so a stall shows up as the interval the device
  spent saying nothing.
- **Counters are attributed to a suite, not to a cycle.** The driver's
  malfunction counters (`cmd_q_stalls`, `rx_stalls`, `socket_reopens`,
  `forced_flushes`, `link_timeouts`) must not move - except inside `faults`,
  which passes precisely *by* moving them. `soak_runner.sh` checked them
  across the whole cycle, which was right only because it never ran the fault
  suite; adding it there would have painted every cycle red. So each suite
  gets its own counter window, and `faults` one for each case
  (`net_faults.py --deltas`): what the injected fault explains is excused
  (`fault_excuses.py`: its own counter as often as it was armed, TCP's repair
  of the frames it cost, the restart's dropped staging ring), anything beyond
  it fails the run as it would anywhere else - and what moves in the five
  seconds behind a case (`behind <case>`) nothing excuses: a recovery that
  goes on is one that did not end.
- **A bus error is never weather.** `board.dma_bus_errors` and `board.adc_bus_errors`
  (`src/services/BoardHealth.hpp`: a DMA channel met a bus error and halted, which nothing else says) stay as they are
  on a healthy board: any increase fails the run, in every suite, in `faults` and between two suites, whatever
  `known/weather.txt` says, and the line has the old and the new value.
- **A suite that reboots the board is counted twice**, until the reboot and
  since: `services` writes the board's table before it (`--counters`), the
  only trace of what its checks moved.
- **Stack headroom, three times a cycle.** `limits` after `test` (stack, pool
  and arena), `stack-load` before `faults` reboots the board and `stack-end`
  after `raw` (the stack alone: the suites between use the pool and the arena
  up on purpose). At least 25 % of the stack stays unused. What `faults` itself
  used is lost with its reboot.

Everything lands in `build/soak/<timestamp>/`: `summary.txt` (regenerated
after every cycle - this is the one to `tail -f`), `stats.json`, the raw
`results.jsonl`, and the full output of every suite run under `cycleNNN/`.
Interrupting it once finishes the running suite and writes the report; twice
kills it.

`t1s` runs on the T1S image and `portal` on the radio's; `run_all.sh`'s `switch`,
`ap` and `dhcp-client` are in no soak: they move this PC's WiFi. A radio image needs
`--wifi-credentials FILE`: the names and passphrases in it, and the names of the
networks the portal suite hears, are left out of everything a soak writes.

Two more suites are treated specially. `faults` runs only if fault injection is
compiled into the image (the wired traits enable it, the radio's do not), and
`slaac` runs only in the first cycle: its DAD probe can be observed once per
boot, so from cycle two it would report a skip that is not a defect.

It supersedes `scripts/soak_runner.sh`, which cycles a subset and reports
pass/fail only.

**`scripts/soak_all.py` is the closing soak**: 25 cycles of `ch390_sanitize`, `t1s_sanitize`, `wifi_sanitize`,
`sanitize` and `dual_sanitize` (or the targets it is given), one after the other - about 33 hours. For each it flashes
and proves the image, soaks, judges, reads the sanitizer's report counter and prints what `known/weather.txt` lacks.
`--dry-run` prints every step, the time each target takes (from the tree's own soaks) and what is in the way; it does
not start while a build, a battery, another log printer, a bench link or a weather entry that expires on the way is.
Which probe a board is on is what the tree says (`just set-probe`), `--probe BOARD=NAME` names another J-Link, and
`--parallel` soaks all boards at once - about 13 hours then, the two images of the W5500 board being the longest lane.
One interrupt (or closing its terminal, unless it runs under `nohup`) ends it behind the running suite and prints what
is left. `--help` has the rest.

It notes what the Kvasir probes on the network say of their debug wire (`http://<probe>/`: `swd.parity_errors`,
`swd.sample_*`) at the start, every hour, before an image goes over the W5500 board's probe firmware and at the end, a
line each in `<stamp>_all.txt`: no parity error and a sample margin of `ok` are expected, anything else is a `LOOK:`
there (a margin that stays, once) and counted in the summary. That and a page that does not answer (the W5500 board has none while its own image runs)
stop nothing and change no verdict.

Nothing a soak starts looks for a probe by asking the network, because every board that hears the question counts it in
`net.udp_dropped_no_socket`: the self-test looks for it. So a tree names a Kvasir probe by its serial number
(`just set-probe usb:<serial>`) or its address (`host:<address>`); by its name (`net:<name>`) it is refused. While a
soak runs do the same by hand: no `kvasir_bench.py status` with a target, no `uc_log_probe_tool list`, no
`probe_update`, no printer started on a probe's name.

**`scripts/soak_judge.py <soak directory>` gives the verdict** (`--self-test` runs in the host checks). It reads
`results.jsonl`, the device log and the printer's status log of the soak's own span - by the time of each line,
never by the time of a file - and says: how many cycles and runs, each failed run with what happened inside it,
every boot by its reset cause (planned by a suite, the firmware's own, or from outside through the reset line),
the reports in the device log. Exit 0 PASS, 1 FAIL (a failed run with nothing from outside inside it, a boot of
the firmware's own, a report, a malfunction counter that moved and that nothing explains, a cycle the board did not
answer in, a throughput that fell over the soak), 2 INCONCLUSIVE (more cycles void by a hole in the device log than
allowed, below, a fault run without its cases' counters, a suite whose counters went unread in more than one of ten
runs, or the printer lost the image: the target was rebuilt under the soak). A failed run with a reset from outside inside it is void: not a failure,
but a suite with nothing but such runs leaves the soak INCONCLUSIVE. `soak.py`, which knows no reset, fails for such a
run; `soak_all.py` follows the judge when that is all `soak.py` has. A soak in which a suite of the image never ran is
INCONCLUSIVE.

`build/soak/<stamp>_all.txt` has a line for each finished cycle - clean, or what failed and which counter moved - and
in the summary the resets from outside, also of a soak that passes.

A hole in the device log is ten seconds without a line (the board writes two a second), or a line the printer or the
device says is lost. A fault or a boot in there is one nobody saw, so the cycle it falls into is **void**: the verdict's
line counts it, `judge.txt` names it, and it proves nothing. Two of twenty-five may be void (none in fewer than thirteen),
never two in a row, and every suite needs a run in another cycle; else the soak is INCONCLUSIVE. What fails in a void
cycle still fails the soak - a board that hangs makes a hole too - and a restart whose boot line is missing (the
counters or the board's own clock show it) leaves the whole soak INCONCLUSIVE. Lines that a Kvasir probe kept while its
printer was away and handed out later do not close a hole: they carry the time they came at, minutes behind what they
report.

A **reset from outside** (`runLow`, the RUN pin: a cable, a probe, a hand) voids its cycle in the same way, whether a
suite ran at that moment or not, and holes and resets count together against the limit. The verdict's line gives their
number and the time of each (UTC), in every verdict. A reset for any other cause, a debugger's (`coreReset`) among them,
fails the soak.

**A board beside it.** In a parallel soak one disturbance hits several boards, and not each of them resets: the T1S
chip lost its SPI frame in the second the W5500 board was reset, and its log alone reads like a fault of the
firmware. So the judge also reads the logs of the soaks that ran at the same time (the directories next to this one)
for their resets from outside; the verdict's line names each with its board and time. A run that failed or moved a
counter within five seconds of one is void, listed with the disturbance, and voids its cycle under the same limit;
the same in a run that nothing disturbed fails the soak. A run that passed all the same is no weaker evidence: it is
listed and counts. Its own boots, reports and panics fail the soak as ever. A reset by that board's own printer,
through its reset line, is no disturbance, nor is a flash. Five seconds because the times are those at which the PC
**received** the line: up to 4.2 s behind the event in the recorded cases, and one chip was hit again 4.5 s behind
it. They count from the run's begin and end: `results.jsonl` does not say when within a run a case failed.

`soak_all.py` saves what the PC's kernel said during the soak (`kernel.log`; by hand `journalctl -k -o
short-iso-precise > FILE` and `--kernel-log FILE`), and the judge prints the USB disconnects and links down, of
every port of the PC, beside the runs that failed or were disturbed. What hangs on one port of the PC and goes
within a second is one event (`PC port 1-5: 5 at once`): the hub in front of chains 2 and 4, the J-Link `receiver`
and both T1S sticks has no supply of its own, so what happens to one of them can be the doing of any other. It never
changes the verdict: a link goes down at each flash and reset of ours. Where the kernel log cannot be read,
`<stamp>_all.txt` says so and the soak is judged without.

**The mixed load** (`net_soak.py`, suite `mixed`: two uploads, UDP at 2 Mbit/s, a latency probe) judges each stream,
not only the sum: an upload that stood for more than 1 s (2 s from the start on: a lost SYN), any connection that
broke, and UDP datagrams lost over a bound per link (0.1 % on the W5500 and CH390, 0.3 % on the T1S, 0.5 % on the
radio) fail it, each with its number. Where the bounds come from is said beside them in the script. Until 2026-12-23
it said PASS for all three; by what was recorded, 444 of 517 old PASS would have failed. Nearly all are from before
the stack shared the chip's receive ring (`tcp.linkRxBytes`, 2026-12-15), when TCP overran it on every wired link:
the soaks of that time are no reference for this suite.

Three things a soak does not hold against the firmware, each learnt from a soak that was red for it:

- **A suite that cannot run whole on the image** (exit status 3, `run_all.sh`'s "skip": the radio's build has no
  DHCP server to switch, its driver no staging ring) is counted in the `skip` column and listed - coverage lost,
  not a failed run. Only when every run of that suite says so: a suite or a case that is skipped in some runs
  and not in others changed while the soak ran, and that fails it ("skipped in some runs and not in others").
- **A throughput trend needs six samples** (`DRIFT_MIN_SAMPLES`): "the second half against the first" of a
  two-cycle soak is one number against another.
- **A malfunction counter that went down** was set back by a reboot inside the run (`services` reboots the
  device); only one that went up counts.
- **The weather.** Some drop and repair counters move on a clean run of a healthy board - the CH390's receive
  overflows under a download, the radio's resends, the T1S segment's collisions. `scripts/known/weather.txt`
  names them per board and suite with a bound per run, the date it was measured, an expiry at most 90 days later
  and a reason; `scripts/weather.py` judges a run against it. Every `net.`/`drv.` counter whose name says drop,
  timeout, stall, reset, overflow, retransmit or repair is watched (`weather.WATCHED`), and those of the drivers that
  name a malfunction in other words (a lost link, a footer's parity, a frame too long): one that moved and that no
  entry covers, or that moved past its bound, fails the run - in a soak (the board from the image's build line in
  `config.json`), and in `devcheck.sh`, which gives `run_all.sh --weather <board>` and so judges each suite of the
  battery the same way. An entry whose date is not a day, has no reason, expired or reaches more than 90 days
  ahead fails too. `weather.py record --backend ch390 build/soak/<a> build/soak/<b>` proposes entries from clean
  soaks (the most a run moved, x1.5); a person reads and dates them. `limits`, `stack-load` and `stack-end` only read
  the board's status: the frames other hosts send meanwhile (`weather.OTHER_HOSTS`) are held to the `mixed` entries,
  and so are they, alone of that load's counters, in a fault case.

`python3 scripts/soak.py --self-test` checks these rules against made-up runs (in the host checks).

## The throughput matrix: an A/B of two images

```sh
./scripts/thr.py 10.42.0.65 --arm A --link wired                     # three rounds, every cell
./scripts/thr.py 10.45.0.20 --arm B --link ch390 --cells mixed-up1,upload/4 --rounds 5
./scripts/thr.py <t1s-board> --arm A --link t1s --cells echo/1 --no-quickack   # the host's ACKs delayed
```

`scripts/thr.py` runs every transfer mode at 1, 2, 4 and 8 streams, the three mixed cells and the UDP modes against
one board, each round from a reboot (the `raw` suite leaves a path MTU of 576 behind for ten minutes), and writes
one JSON line a cell into `build/thr/thr_<arm>_<link>.jsonl`: the Mbit/s of each part, its exit status, the
host's quick-ACK (`"quickack"`), the device's counters that moved and this host's retransmissions and timeouts.
Two images are compared by the median of a cell over the rounds of each, never by one run.

A mixed cell `mixed-upN` is `net_test.py -m upload -p N` while a `-m download-4` runs: four device->PC streams that
take most of the link. The upload part gets `--beside download-4`, which holds it to the floors measured under that
load (`net_test.py` `SHARED_MIN_MBIT`, per link) - without it the W5500 board's upload with one stream (6.6 .. 7.9
Mbit/s beside download-4) fails the 8.0 floor of a link to itself in every run. `--self-test` checks the cells and
the commands (in the host checks).

`--no-quickack` is `net_test.py --no-quickack` (above) for every TCP part of every cell, both parts of a mixed one;
the UDP cells run as ever. The rows of such a run carry `"quickack": false`: compare a cell only with rows of the same
setting.

## What "passing" does and does not prove

These suites exercise the device from the network. They do not cover:

- **Days.** `scripts/soak.py --hours 8` covers a night, and that is the
  longest anything here has run. A leak slow enough to need a week to show is
  still untested; `syn-flood-silent` covers the one leak that is known to have
  existed, but only that one.
- **Multicast reliability.** The multicast test retries, and it has to: 802.11
  does not acknowledge multicast frames at the link layer, so they have no
  retransmission and are lost far more often than unicast. A single-probe
  multicast test fails now and then on a perfectly healthy device - that is a
  property of WiFi, not of the stack.
- **On-path attackers.** Everything in the security tests assumes an attacker
  who cannot read our traffic. Someone who can wins, and nothing here would
  notice.
- **Adversarial timing.** No delayed ACKs, reordered segments, or deliberately
  slow readers beyond the zero-window test.
- **Off-link traffic.** Everything is single-subnet; routed and relayed cases
  (DHCP relay, off-link NDP) are untested.
- **The AP-mode IPv6 gap.** Pings to the access point's own *global* address
  get no reply while link-local works; see [Cyw43](../../kvasir_devices/docs/Net/Cyw43.md).

## The link going down and up

The newest test vector, and the one that caught the most. A radio that changes
role (or an access point that reboots, or a device carried out of range) takes
the network down and brings it back, and on the way back the application has to
rebuild every socket it had bound. Everything that goes wrong there is
**silent**: the device stays pingable, TCP keeps working, and only some services
stop answering - which from the outside is indistinguishable from a firewall.

```sh
./scripts/net_mode_cycle.py --sta-ip 192.168.1.186 --cycles 2 --wifi-con pico-ap
```

Switches the device station -> AP -> station over the admin port (TCP 8083),
joining the device's own network in between, and re-checks ping, TCP echo, the
TCP listeners, UDP echo, the UDP sink and the admin port **in both roles, every
cycle**. Needs a NetworkManager profile that joins the device AP; no root.

Four real bugs came out of it, all now regression-tested in
`kvasir_devices/test/net/test_link_cycle.cpp`:

- `open_udp()` on a still-bound port returns an **empty handle**, and assigning
  that over the live handle closes the socket that was working. Always
  `port = {}; port = open_udp(n);`.
- Two independent teardown triggers ran the service rebuild twice, which is what
  made the above fire.
- A TCP handle held until `closed()` sits through the whole of TIME-WAIT, so an
  accept/reply/close service answers one client per MSL.
- `dhcpClient.enabled = true` is **not enough** after moving to a different
  network: the client still believes it is bound to the old lease and will not
  ask again until it expires. Both DHCP clients now have `restart()`.

Two numbers the unit suite pins down, both worth knowing when sizing
`tcpConnections`: a peer that **vanishes** holds its connection slot for the
full retransmission budget (102.7 s at a short round trip, 120 s by the user timeout
when the RTO is higher), so the pool is exhausted after exactly
`tcpConnections` short-lived clients; a peer that **closes properly** holds it
for one MSL (~10 s).


---

## Fault injection: what is armed, and what used to only look armed

`fault <kind>` on the admin port arms one of ten kinds. Three of them -
`pool_exhaust`, `stage_overflow` and `dhcp_expire` - were **inert until
2026-08-20**: declared in `FaultKind`, listed in `fault_names()`, accepted by the
admin port, reported as `armed` with a remaining count, and consumed by no code
anywhere. `fault dhcp_expire 1` answered "fault armed" and then sat at `fired 0`
for ever.

The cause was structural rather than an oversight in any one place. The injector
was a **driver member**, and none of those three lives in a driver: the packet
pool, the transmit staging ring and the DHCP client are all in the stack, and had
no way to reach it. `FaultInjectorT::instance()` now provides the single shared
instance the header's own comment had always described.

All ten are now armed by `net_faults.py`, each judged on a counter that must move:

| kind | where it fires | counter |
|---|---|---|
| `pool_exhaust` | `PacketPool::allocate` returns empty | `net.packet_pool_exhausted` |
| `stage_overflow` | `TxStagingRing::push` reports full | `drv.stage_drops` |
| `dhcp_expire` | the client's lease deadline is brought forward to now | `net.dhcp_leases_acquired` |

Moving is not enough. `scripts/fault_judge.py` holds a table per link driver (W5500 and its dual-core image, T1S,
CH390, radio, the Linux process): by exactly how much each fault moves its counters and which others its recovery may
move; on all but the radio any other `drv.` counter that moves fails the case. The device's own `fired` has to be the count that was armed. A
count that stands there as `NOT_RECORDED` makes its case a skip, "not recorded yet", with the line to paste; `--deltas
FILE` prints that line for every case. Across each fault runs a connection with the checked stream
(`scripts/checked_stream.py`): a byte lost, changed or doubled fails the case, and so does a connection that ends though
the device kept its address. The radio has one case more, `broadcast_restart`: the chip restarted, then the time until a
broadcast datagram reaches the station again and how many of the next ten do.

`dhcp_expire` is the one worth having most. The lease-expiry path is the one the
client got wrong twice — it kept the address, kept answering ARP for it and kept
sourcing from it after the lease was gone — and reaching it honestly means waiting
out a real lease, which is hours. Nothing here waits hours, so before this it ran
on hardware only by accident.

Two things learned placing them, both now in the comments beside the code.
`stage_overflow` belongs in `push()`, not in `front()`: refusing to *drain* just
stalls the link, the peer stops acknowledging, TCP's window closes and the data
waits in the connection's send queue instead — the ring never fills. Measured, the
fault fired twenty thousand times and neither counter moved. And a fault's count
must SPAN the bound under test; at ~6000 poll passes per second, 200 passes is
33 ms and nothing notices.

## Resource ceilings

`net_limits.py` asserts the high-water marks nothing used to judge: stack usage
against a ceiling (the radio's own, one for the wired boards) and a headroom fraction, the pool and arena peaks where the class
is big enough for headroom to be a meaningful question, and — the real one — that
no allocation was ever refused. It runs **after** the load suites, because a peak
measured on an idle device measures nothing, and **before** `faults`, because fault
injection drives `packet_pool_exhausted` deliberately.

Stack usage reaches the admin port via `status` (`stack_used`, `stack_capacity`).
It had always been in the boot log, which means a J-Link to read it — the exact
problem the admin port exists to solve. It went from 16,824 to 27,232 bytes in one
afternoon when the portal's buffers landed on the stack, and nothing noticed.

## DHCP: both directions, and which suite covers which

The stack is a DHCP **server** and a DHCP **client**, and they fail differently. Four suites
between them, and it is worth knowing which one would catch what:

| | Device is the server | Host is the server |
|---|---|---|
| **Wired** | `net_dhcp_server.py` — 12 tests, v4 and v6, started over the `dhcpd` admin command | `net_dhcp_client.py <ip> --wired-port <port>` — takes the CH390's or the T1S segment's port over for ten minutes, answers DHCP itself, gives the port back (`net_dhcp_client_wired.py`) |
| **Radio** | `net_ap.py` — the host joins the device's access point and is addressed by it | `net_dhcp_client.py` — the host raises an AP with **no** dnsmasq and answers DHCP itself |

`net_dhcp_client.py` exists because nothing tested the client at all, and the client has its own
bug history — the renewal was sent **broadcast** while the comment beside it said unicast, and
lease expiry became unreachable once renewal had begun. Both were found by reading the code.
Neither is visible from "the board has an address": a client that renews by broadcast works
perfectly on a quiet link, and a lease that never expires looks exactly like one that keeps
being renewed.

On a cable (`--wired-port`, only by that option: no run of `run_all.sh` takes a port from its network) the checks are the
same 33 in number, and the first dozen the same code. Where the radio joins its network again - after 30 s of silence, or
with a lease in hand - a wired client has nothing to join; there the cable's own behaviour is checked: the spacing of the
unanswered DISCOVERs, the one REQUEST for the old address after the link dropped, no frame from an address nobody
acknowledged, and, with a server that is gone until the lease is over, renewal by unicast, rebinding by broadcast and an
address given up on time. The port's NetworkManager profile comes back on every way out; after a `kill -9` the next run or
`net_dhcp_client_wired.py --restore` does it.

Since 2026-11-28 it also has the server that says nothing (`silent-server-*`): the suite's server
stops answering and the lease is taken away (`fault dhcp_expire 1`). A station that is associated
and gets no DHCP reply for 30 s joins its network again and asks on the new association at once -
the firmware's answer to an association that brings a station its own frames and no broadcast
(TODO.md 000021, item 16). The case judges it by when the DISCOVERs arrive: the client's own
schedule is 0, 4, 12, 28 and 60 s, so two or more between 29 and 44 s after the first were sent
because the station joined again; and by `drv.dhcp_silence_rejoins`, which has to move by one.

And the station that keeps its lease (`held-lease-*`, the same day): the fault `send_ok_lost`
stalls the transmit path once, the driver restarts the chip and joins again, addresses kept. A
station like that has no exchange under way, so it asks for its lease - the REQUEST of
INIT-REBOOT, whose acknowledgement comes by broadcast - and the case looks for exactly that
message (option 50, no server named, `ciaddr` zero, to everyone from 0.0.0.0). With the suite's
server answering: one question, no join. With it silent: the question at 0, 4, 12 and 28 s, the
address in use 15 s in, a join after 30 s (two or more questions between 29 and 44 s,
`drv.dhcp_silence_rejoins` +1), and no second join once the server answers. The suite's lease is
a minute and its T1 would end the question, so these cases run on an hour's lease taken at the
renewal before them (TODO.md 000021, item 17).

Catching either needs a server that decides *when* to answer, *what* to answer, and when to
refuse — so the host becomes that server over the raw helper rather than borrowing the link's.
It also cannot run on the device's normal network: two DHCP servers on one link is legal and the
client takes whichever answers first, so the result would be a race. The suite raises its own
access point with `ipv4.method manual` (which starts no dnsmasq), tells the device to join it
through the portal, and is then the only server on the link.

What it asserts: acquisition installs the address *we* chose; the T1 renewal arrives **unicast
to us**; an ACKed renewal leaves the address unchanged; and a NAKed renewal sends the client
back to DISCOVER rather than leaving it wedged.

Two traps, both paid for once:

- **Broadcast the OFFER.** A client in SELECTING has no address, so unicasting the offer to the
  address being offered means the device's IP layer drops it before DHCP sees it. The symptom is
  not an error — it is eight DISCOVERs and no REQUEST, identical to the server being absent.
- **Restore with `reboot`, not `mode sta`.** Once the device has joined the test AP those are its
  "last credentials", so asking it to go back after the AP is gone sends it looking for a network
  that no longer exists. A reboot restores what is stored on the board (`wifi sta`). If it has already
  fallen back to serving its own access point, that is a recovery rather than a failure — join it
  and reboot through it, which is what the suite's teardown does.

## Services: proving they work, not that they report

`scripts/net_services.py` is the suite for everything that is not TCP or UDP
throughput, and it exists because those services fail **silently**. slook once
stopped starting on the wired board - its UDP socket budget was one short of
what the firmware binds - and every other suite passed: TCP, UDP, ICMP and ARP
kept working perfectly while name resolution, time and discovery were simply
absent.

The rule the suite follows: a device's own report is evidence, never proof.
Every service is checked against something on the host that we control.

| Service | The proof |
|---|---|
| mDNS | the host queries `<hostname>.local` on the device's link and compares the address |
| mDNS querier | the host holds names (avahi, else its own responder); the device looks them up (`services mdns`) |
| DNS | the host **is** the resolver (`services dns <ip> <port>`) and answers with a made-up address; the device must report exactly that |
| SNTP | the host **is** the time server, serving a time ~400 days out; the device must report that time, which its own clock cannot fake |
| PTP | the host **is** the master (`ptp_master.py`), shifted by a known amount; the device must measure that shift, and the master must have answered its Delay_Reqs |
| slook | the host asks the group and must get the device's two services; then the host advertises one and the device must find it |

The device side of that is the `services` admin command, which reports each
service's state, plus `services resolve <name>`, `services mdns <name>.local [6]`,
`services dns <ip> [port]` and `services sntp [<ip> [port]]`, which make the
device do the thing NOW so the host can watch it happen. A resolver named with
`services dns <ip>` is the one asked from then on; `services dns auto` hands the
choice back to the network. `resolve` asks the unicast resolver and `mdns` the
mDNS querier (two lookups at once, `services.mdnsQueries = 2` in every board's
traits, each reported as `mdns_query<slot>_*`): the caller picks, nothing routes
a `.local` name by itself.

### The isolated test network

Run this with the board on a dedicated interface. On a shared LAN the host
cannot see device-to-router traffic at all (a switch does not forward it), so
capture-based checks are blind and the host cannot be the device's resolver.

```sh
./scripts/wired_lab.sh             # both wired lab ports, idempotent; `status` only shows them
```

which is, for the W5500 board's port,

```sh
nmcli con add type ethernet ifname enp6s0f1 con-name wiznet-lab \
      ipv4.method shared ipv4.addresses 10.42.0.1/24 ipv6.method link-local
nmcli con up wiznet-lab            # host becomes 10.42.0.1: DHCP, DNS and NAT
```

The device then leases from this host (10.42.0.x), resolves through it, and
every packet it sends is visible to `dumpcap` - which needs no root here.
`run_all.sh` finds the interface from the route to the device, so nothing else
has to be told about it.

**Two wired boards, two ports, two networks** (`scripts/wired_lab.sh`, whose
header has the reasons):

| board | connection | host | the board |
|---|---|---|---|
| W5500 | `wiznet-lab` | 10.42.0.1/24 | the lease its MAC gets, 10.42.0.65 - what `devcheck.sh` and the justfile expect |
| CH390 on the Pico 2 W (`ch390_` targets) | `ch390-lab` | 10.45.0.1/24 | found by the image it runs: `find_board.py` asks everybody who answers mDNS or has its MAC (`de:ad:be:ef:00:04`) for `status` |

Not one bridged segment: both boards run the same suites, and a suite owns
its link - it starts the device's DHCP servers, sends router advertisements,
becomes the PTP master and captures everything. On one segment each board
would answer the other's tests. The addresses are written into the
connections because a `shared` connection left to itself takes 10.42.0.1 when
it comes up first and 10.42.1.1 when it comes up second: which board had
which subnet would depend on the order of the cables. 10.43.0.0/24 is the T1S
segment, 10.44.0.0/24 the radio's access point.

**Moving the board between networks needs the link to drop.** The DHCP client
re-requests on link-up (W5500Raw::on_link_lost); before that fix it kept the
old network's address for the whole lease - a day - and was silently
unreachable.
