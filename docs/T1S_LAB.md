# The 10BASE-T1S bench

How this host becomes a node on a 10BASE-T1S segment, what is verified, and
what is still procedure. Companion to [TESTING.md](TESTING.md) (the suite
catalogue) and to [Tc6.md](../../kvasir_devices/docs/Net/Tc6.md) (the driver).

> **2026-08-26: the device half of this bench runs.** A LAN8651 on a Pico 2 W
> brings up on the first try once wired correctly — `tc6: ready (revision 2,
> 61 configuration transactions)`, IPv6 link-local formed, DAD probe on the
> wire, forty seconds with no warning or error. That is the driver, the OTP
> trim sequence and the chunk path against real silicon, and it retires the
> "never run on hardware" caveat that this file and three others carried.
>
> **2026-08-27/28: the segment runs too.** The board is on the pair with both
> sticks, DHCP from the host, the whole suite battery green - and the segment
> has run PLCA end to end (sticks via `plca-hold 3`, device via the runtime
> `link plca` admin command), which is where the TCP numbers above come from.

## What the link actually does (measured 2026-08-26/27, re-measured 2026-08-28)

The device is a Pico 2 W with a LAN8651 on GPIO2-7, SPI at 15.625 MHz.

With the whole segment under PLCA (sticks 0 and 1, device 2, count 3) and the
2026-08-28 tuning (16 KiB TCP tx window + 6 ms chunk budget - the grid that
found them is in `src/ApplicationConfig.hpp` at `T1sDriverTraits`):

| | device -> host | host -> device |
|---|---|---|
| TCP | 7.72 / 7.74 / 7.74, **zero retransmits** | 5.31 / 5.48 / 6.12 |
| TCP echo | 4.46 round-trip | |
| ping | 1.13 ms | |

The same build under CSMA/CD: download 5.6-6.3, upload 5.3-5.7, echo 1.71 -
all of it noisy, all of it collision loss (the host retransmits ~400 segments
per 10 s run; under PLCA it retransmits none). **TCP is where PLCA pays**: the
0.6 % single-talker cost buys back the ~2 % frame loss that TCP amplifies into
a 20-60 % throughput loss through cwnd collapse - and it takes the echo round
trip from 1.3 to 4.5 Mbit/s, because a lossless RTT never waits out a
retransmit timer.

The 2026-08-26 numbers, CSMA, before the window/budget tuning, for the record:

| | device -> host | host -> device |
|---|---|---|
| UDP | 7.53 Mbit/s, 0 % loss | 7.44 Mbit/s, 26.6 % loss at 20 Mbit/s offered |
| TCP | 6.47 / 6.72 / 6.72 | 5.92 / 6.02 / 6.11 |
| TCP echo | 1.04 - 2.58 round-trip (varies by 2x, normal on a shared half-duplex medium) | |
| ping | 0.89 ms | |

TCP was **0.63 up / 2.67 down** until the window sizing was fixed; see
`T1sNetTraits` in `src/ApplicationConfig.hpp` for the measured table and the
argument that got it wrong. In the battery, after the other suites and with
mDNS/PTP/slook on the same segment, the same build measures upload 3.44 and
echo 1.23 - the floors in `net_test.py` are set for that context, not for the
isolated one.

**The device's receive ceiling was ~7.95 Mbit/s** with one chunk per SPI
exchange, and `STATUS0 0x08` (RXBOE) is how exceeding it is reported rather than
a fault: at 4 and 6 Mbit/s offered it never fires, at 12 and 20 it fires 1385
times in eight seconds while the delivered rate stays flat. See the table in
[Tc6.md](../../kvasir_devices/docs/Net/Tc6.md). **Since 2026-11-04 the driver batches up to 16
chunks per exchange** (`chunksPerExchange`, measured table at `DefaultTraits` in
net's Tc6Raw.hpp): `t1s_release` UDP receive 5.63 -> 9.39 Mbit/s, TCP upload
~4.0 -> 8.6-8.9, download 6.1 -> 8.3, the RXBOE-type `drv.data_path` count of a
throughput set 6077 -> 263.

**The SPI bus tops out at 15.625 MHz on bench leads.** 25 MHz - the part's own
maximum, and exactly reachable at a 250 MHz core - corrupts every reply, with
each set bit acquiring the bit below it: a receive-path setup/hold violation,
not noise. Nothing between the two is representable by the PL022. Details in
`HW::SpiLan8650Config`.

## What is on the bench

| | |
|---|---|
| Host stick | **EVB-LAN8670-USB Rev. D0**, USB `184f:0051`, serial `0000962`, MAC `9c:95:6e:b5:2d:70` |
| More sticks | further EVB-LAN8670-USB boards, one plugged in at a time so far |
| Device | a **Pico 2 W** with a **LAN8651** TC6 MAC-PHY on SPI0 (GPIO2-7) — on the segment as `rp2350-t1s`, MAC `de:ad:be:ef:00:03` |
| Host kernel | 7.1.8-zen1-3-zen, in-tree `microchip_t1s` PHY driver + `smsc95xx` |
| ethtool | 7.1 (PLCA needs ≥ 6.7) |

### The driver question is already answered

AN5992 spends four chapters on getting a LAN867x driver onto the host: kernel
rebuilds, the out-of-tree `EVB-LAN8670-USB_Linux_Driver_4v2.zip`, an init
script to reload it at boot. **None of that is needed here.** This kernel binds
the Rev. D0 part with its own driver and exposes the OPEN Alliance PLCA
interface, which is everything the segment needs:

```
$ ethtool enp0s20f0u6u1u2
    Supported link modes:   10baseT1S_P2MP/Half
    Supports auto-negotiation: No          # there is no autoneg on this medium
    PLCA support: OPEN Alliance v1.2
    Link detected: yes
    SQI: 30/31                             # signal quality, 31 is best
PLCA status: down
$ ethtool --get-plca-cfg enp0s20f0u6u1u2
    Enabled: No
    local node ID: 255 (unconfigured)
    Node count: 8 (ignored)
    TO timer: 32 BT   Burst count: 0 (disabled)   Burst timer: 128 BT
```

Reach for Microchip's package only for what the in-tree driver does not carry:
cable fault diagnostics (`ethtool --cable-test`, AN5992 §12.1) and remote wake
(§12.2). Both are diagnostics for the physical layer, not for our stack, so
they are worth having the day a cable is suspected and not before.

Two things in that output matter more than they look:

* **`Link detected: yes` with nothing else on the wire.** With PLCA disabled,
  10BASE-T1S has no link state at all — a shared bus has no far end to detect.
  The firmware says the same thing from the other side: `link_up()` is a
  constant unless PLCA is enabled (Tc6.md, *`ready()` is not `link_up()`*). So
  "the link is up" is never evidence that a peer exists; only PLCA status is.
* **PLCA is off, node ID unconfigured, and Linux forgets both on replug**
  (AN5992 §9). The device's PLCA role *starts* compile-time (`NetCfg::tc6Link`)
  and is runtime-replaceable since 2026-08-28: `link plca on <id> <count>` /
  `link plca off` over the admin port stores the options and re-runs bring-up
  (`Tc6Raw::configure_link`). Nothing on this bench negotiates: every node's
  PLCA configuration is asserted by hand and can silently disagree - but the
  device now *reports* the beacon (`link_up` under PLCA), so a follower with
  no coordinator is visible instead of just dead.

### The two ends are different chips on the same medium

The board will carry a **LAN8650**, which "combines a Media Access Controller
(MAC) and an Ethernet PHY to enable low-cost microcontrollers, including those
without an onboard MAC, to access 10BASE-T1S networks" (DS60001734F §2.1).
That is exactly what `Devices/Tc6` is written for: TC6 over SPI, six wires, no
MII anywhere.

The USB sticks are a different arrangement of the same medium — a LAN867**0**,
which is a PHY *only*, behind an SMSC95xx MAC on the EVB. That difference does
not reach the segment: both ends put IEEE 802.3 Clause 147 frames on the same
pair. It matters only when reading a data sheet, because above the wire the two
parts share almost nothing.

### What the data sheet settles, and what it does not

Read against DS60001734F while preparing this bench. Everything below was
previously "derived from the data sheet" in a comment somewhere; now it has a
table number — and three of them are wiring decisions that are much cheaper to
get right before the board is built than after.

| | |
|---|---|
| **I/O is 3.3 V** | VDDP 3.135–3.465 V (table 9-2) — the RP2350's own I/O voltage, so **no level shifting**. Digital pins are *not* 5 V tolerant. |
| **CS_N has an internal 55 kΩ pull-up** | (§3.3) so it stays deasserted while the RP2350 boots with its GPIOs still inputs. |
| **IRQ_N is high-Z in reset** | Push-pull output otherwise, and §3.3 notes some hosts need a 10 kΩ pull-up to VDDP. This driver polls and never reads the pin — but the high-impedance window is exactly the time this firmware spends holding RESET_N low, so `HW::PinConfig` now configures GPIO21 as a **pulled-up** input in the `USE_LAN8650` builds. The MCU's own pull-up is free; an external 10 kΩ is still the belt-and-braces answer. |
| **RESET_N must be driven, or tied to VDDP** | Minimum assertion 5 µs (table 9-8). The driver holds it 1 ms — three orders of margin. |
| **SCLK ≤ 25 MHz**, high and low ≥ 16 ns each | (table 9-9) The build picks 20.83 MHz at a 250 MHz core, inside both. |
| **CS_N high time ≥ 40 ns** (`tcht`) | The driver waits 50 ns after every deselect. That was an unexplained constant until now; it is the one SPI timing a back-to-back chunk pump can actually violate, and `Tc6Raw.hpp` now cites the table. |
| **Mode 0 is right** | "On the rising edge of SCLK the data is captured, while on the falling edge of SCLK the data will change" (§5.1) — the wording `HW::SpiLan8650Config` already quotes. Mode 3 samples on the same edge; still worth the A/B, still not endorsed by the data sheet. |
| **Several chunks may share one CS_N** | "Multiple Ethernet data frames may be transmitted under a single CS_N assertion, but CS_N must be toggled and re-asserted again for every Control transaction" (§5.1). So the batching question in Tc6.md is *permitted*; whether it pays is still arithmetic. |
| **64-byte chunk payload is the default** | 32 is possible but also needs `QTXCFG`/`QRXCFG` BUFSZ changed, before SYNC (§5.2). The driver uses 64, which is what `net_t1s.py`'s chunk-edge test is built around. |
| **The startup handshake is what the driver does** | Reset ⇒ IRQ_N asserted, `RESETC` set, `SYNC` cleared; the host reads STATUS0, writes 1 to clear RESETC, configures, sets SYNC (§4.1.2). Already implemented, write-1-to-clear included. |
| **Disabling collision detection under PLCA is the vendor's own advice** | §7.2: "as collisions should not occur on a properly configured PLCA mixing segment, disabling collision detection is recommended". That is the `CollisionDetectForPlca` write the driver inherited from `oa-tc6-lib`. |

Two PLCA rules from §7.2 the bench now enforces, because both produce a node
that looks *dead* rather than misconfigured:

* **A Local ID must be strictly below the node count.** Transmit opportunities
  are counted from the beacon, so an identifier at or past the end of the bus
  cycle never comes round: the node reports PLCA up and never speaks.
  `t1s_lab.sh plca` refuses such a configuration, and `net_t1s.py` asserts it
  for every node it can see.
* **The transmit opportunity timer must be identical on every node.** The
  default is 32 bit times — 3.2 µs at 10 Mbit/s — and the data sheet says to
  leave it there unless the delays of every PHY on the segment have been
  characterised. The firmware and `t1s_lab.sh` both use exactly that.

Two device-side diagnostics are worth having *after* first bring-up, not
before: the LAN8650 computes its own **SQI** (§7.5, eight levels, a polled
SQICTL/SQISTS0 sequence) and supports **cable fault diagnostics** (§7.6). SQI
from the board's end would say whether the physical layer is good from where it
actually sits, rather than from the host stick's end. Both mean new control
transactions in the driver, and day one should run the least unproven code it
can — so they belong in Tier 2, once bring-up is known to work.

Still unsettled by any document, and only silicon will say: the constants in
`Tc6::Timing`, whether mode 3 is faster, what the vendor bring-up sequence does
on a real part, and PLCA in any form.

## The segment

```
      10.43.0.0/24, one shared pair, 10 Mbit/s half duplex

   host ── EVB-LAN8670-USB  ──┐
   (node 0, 10.43.0.1,        │
    dnsmasq: DHCP+DNS+NAT)    │
                              ├──── the twisted pair ────
   host ── EVB-LAN8670-USB  ──┤     (terminated at BOTH physical ends)
   (node 1, in a netns,       │
    10.43.0.11)               │
                              │
   RP2350 + LAN8650 ──────────┘
   (node 2, DHCP, hostname rp2350-t1s)
```

`10.43.0.0/24` deliberately, not `10.42.0.0/24`: that is what NetworkManager's
shared mode picks by default and what the wired bench (`wiznet-lab`; the
CH390 board's `ch390-lab` is 10.45.0.0/24 - `scripts/wired_lab.sh`, and the
isolated-network notes in [TESTING.md](TESTING.md)) already uses. The benches
are normally plugged in at once.

Everything the host end needs is one script:

```sh
./scripts/t1s_lab.sh nodes      # which sticks are plugged in, and their PLCA state
./scripts/t1s_lab.sh up         # host becomes node 0 and serves DHCP/DNS/NAT
./scripts/t1s_lab.sh status     # sticks, addresses, leases, neighbours
./scripts/t1s_lab.sh plca on 0 8    # this stick becomes the PLCA coordinator
./scripts/t1s_lab.sh plca off       # CSMA/CD (PLCA nodes 0..1 of 3 is the bench default since 2026-08-29; `plca-ensure` restores it)
./scripts/t1s_lab.sh capture seg.pcap 30
./scripts/t1s_lab.sh down
```

Sticks are found by **USB vendor:product and keyed by serial**, never by
interface name: the name (`enp0s20f0u6u1u2`) encodes the USB port path, so the
same stick in another socket is a different interface. The NetworkManager
profile it creates is bound to the MAC for the same reason.

**Keep the second stick out of the host's own network** (2026-11-04). If
NetworkManager's auto profile ("Wired connection N") takes it, it gets a lease
from the host's own dnsmasq (10.43.0.148 here) and even a default route via
10.43.0.1: two interfaces on one subnet with `arp_ignore=0`, so both sticks
answer ARP for the host's addresses and the device sends to whichever MAC it
learned. Everything still passes except what counts frames on ONE interface -
`net_rawtest.py port-unreachable-flood` saw 0-8 Port Unreachables where the
device sent ~20, and failed twice in four suite runs. Node 1 belongs in a
netns (10.43.0.11), or with IPv4 off on its NM profile - done 2026-11-04 (dominic's
choice): "Wired connection 4" has `ipv4.method disabled`, `ipv6.method link-local`
(with IPv6 on auto, NM sat in "getting IP configuration" waiting for an RA).

### One property worth exploiting: there is no switch

A multidrop segment carries every frame past every node. A stick in
promiscuous mode therefore captures the **whole segment**, including traffic
between two other nodes, with no tap and no mirror port — something the wired
bench cannot do at all. That makes a third stick a full segment analyser, and
it is how the device's own frames get verified rather than inferred
(`./scripts/t1s_lab.sh capture`, then `kvasir_devices/tools/net_capture_to_frames.py`
to fold anything interesting into the frame corpus).

### Physical checklist — the part no script can do

* **Termination at both physical ends of the bus, and nowhere else.** A
  mid-bus node must not terminate. Check each EVB's jumper against its own
  documentation; a segment with the wrong number of terminations works badly
  rather than not at all, which is the worst failure mode to debug from the
  software side.
* **Stub length.** Drops off the trunk stay short — this is a bus, not a star.
* **Which pair.** A single twisted pair, consistent A/B between boards.
* **Six wires, all 3.3 V, no level shifting.** SPI0 as
  `HW::SpiLan8650Config` has it: SDO/CS_N/SCLK/SDI/RESET_N/IRQ_N on
  GPIO16–21. RESET_N is driven by GPIO20 — if a board ever leaves it unused it
  must be tied to VDDP, never floating. IRQ_N is unused by this driver and is
  pulled up on the MCU side; an external 10 kΩ is the data sheet's own
  suggestion.
* **SQI is the instrument, but only after traffic.** `ethtool <dev>` reports
  `SQI: n/31`, and a healthy short bench link reads at the top — both sticks on
  the current two-node segment read **31/31**. They read **0/31** before any
  frame had crossed the pair. SQI is a live assessment of a received signal, so
  a cold read makes a perfect wire look dead; `net_t1s.py` generates traffic
  first and reads it afterwards for exactly this reason. Record it before and
  after any cabling change — it is the only cheap number that says the physical
  layer got worse.

## Day one, when the board arrives

The order matters: each step's failure has a different cause, and running them
out of order produces symptoms that point at the wrong layer.

1. **Wire it, terminate it, and leave PLCA off everywhere.** CSMA/CD is the
   firmware's compiled default and the sticks' power-on state, so the first
   contact happens in the mode that needs no agreement.
2. `./scripts/devcheck.sh t1s_release` — build, flash, and prove the running
   image is the one just linked. Nothing below means anything otherwise.
3. `printf 'link\n' | nc <device> 8083`. `revision` non-zero is the first real
   evidence that the SPI bus works **in both directions**: it was read out of
   DEVID during bring-up. Revision 0 or no answer at all is a bus problem, and
   the suspects in order are SPI mode (mode 0 is a data-sheet guess), clock,
   CS/RESET wiring, and drive strength — all flagged in `HW::SpiLan8650Config`
   as never measured.
4. `./scripts/t1s_lab.sh status` — the device should appear as a DHCP lease
   named `rp2350-t1s`.
5. `./scripts/net_t1s.py <device>` — the link's own suite. Run it **before**
   anything that measures throughput: it is the only suite that can tell a
   miswired bus from a slow one.
6. `./scripts/run_all.sh <device>` — everything else, unchanged. The stack
   above the driver is the same code the wired board has been running for
   weeks; if a suite fails here and passes there, the difference is the link.
7. Only then, performance: see [what to measure first](#what-to-measure-first).

## The test plan

Four tiers by what hardware each needs. **Tier 0 and Tier 1 need no RP2350 at
all**, and Tier 1 is the one that pays for itself twice: a two-stick segment
measured before the board arrives turns "the board is slow" into a comparison
against a known-good pair on the same cable.

### Tier 0 — one stick, no device (runs today)

| Test | What it proves | Where |
|---|---|---|
| segment inventory | every stick is found by serial, and `--get-plca-cfg` answers | `net_t1s.py` — **written**, passing |
| identifiers distinct | no two of our own sticks claim the same PLCA node ID | `net_t1s.py` — **written** |
| node count agrees | every PLCA-enabled node on the bench shares one node count | `net_t1s.py` — **written** |
| PLCA set/get round trip | the host can actually change PLCA, and it survives to the next read | `t1s_lab.sh plca` — **written**, needs `sudo` once |
| capture path | `dumpcap` captures on a T1S stick as a normal user | `t1s_lab.sh capture` — **written** |

### Tier 1 — two or three sticks, still no device (partly running)

The point of this tier is a **reference measurement**: what this cable, in this
mode, between two healthy Linux nodes, actually carries. AN5992 §10 reports
9.43 Mbit/s UDP between two nodes; anything much below that on our bench is the
cable or the termination, and finding that out now is far cheaper than finding
it out while blaming a new driver.

| Test | What it proves | Needs |
|---|---|---|
| two-node reachability | the pair, the termination and the addressing all work with no firmware in the picture | 2 sticks — `t1s_two_node.sh`, **written** |
| reference throughput | iperf3 UDP and TCP, CSMA/CD — the number every later firmware result is a fraction of | 2 sticks — `t1s_two_node.sh`, **written** |
| PLCA vs CSMA/CD A/B | what PLCA is worth on THIS segment, measured, before deciding whether the firmware should default to it | 2 sticks — `t1s_two_node.sh --plca`, **written** |
| contention | two talkers at once: how the medium degrades, and what "loss" means at 10 Mbit/s half duplex | 2 sticks |
| segment capture from a third node | a node that is neither sender nor receiver sees the whole exchange — the analyser this bench gets for free | 3 sticks |
| corpus harvest | real 10BASE-T1S frames folded into the existing frame corpus and fuzz seeds | 2 sticks |

**The trap this tier has to dodge:** two sticks in one host talk to each other
through the kernel, not through the cable. A datagram addressed to a local
address is delivered locally whatever interface it was aimed at, and the
resulting throughput describes `memcpy`. So the second stick goes in its own
**network namespace**, which forces the frames onto the wire. That needs
`CAP_NET_ADMIN` (and `CAP_SYS_ADMIN` to enter the namespace), so an unattended
suite needs the same treatment `net_rawtest.py` and the lossy-link scenario
already get: a small root-owned helper that holds the capability, moves one
validated stick into a namespace, drops every capability and execs the test as
the calling user — `tools/raw_socket_helper.c` is the pattern, and
`scripts/enable_t1s_tests.sh` is where the installer belongs. **That helper is
not written.** Until it is, `scripts/t1s_two_node.sh` does the namespace work
under an interactive `sudo`, which is fine for a bench measurement and not
fine for an unattended suite — so the two-node tests are not in `run_all.sh`.

`net_t1s.py` already asserts the ceiling (`below-line-rate`) so a run that
short-circuits through the kernel fails instead of looking excellent.

**PLCA no longer needs sudo.** `sudo ./scripts/enable_t1s_tests.sh`, once,
installs `tools/t1s_plca_helper.c` holding `CAP_NET_ADMIN`. After that:

```sh
./scripts/t1s_lab.sh with-plca ./scripts/t1s_two_node.sh   # lease for one command
./scripts/t1s_lab.sh plca-hold                             # lease across shells
./scripts/t1s_lab.sh plca-hold 3      # same, but a THREE-node cycle: the
                                      # device is node 2 (see below)
./scripts/t1s_lab.sh plca-release
```

Both forms number **every** stick on the bench at once — identifiers 0..n-1 in
serial order, coordinator first — which is the only way that is ever correct,
since PLCA is a property of the segment and not of a node. The node count
defaults to the stick total and is overridable (`plca-hold 3`) for the segment
this bench actually holds: sticks plus the RP2350, whose role is set at
runtime over the admin port and whose identifier continues the numbering —

```sh
printf 'link plca on 2 3\n' | nc rp2350-t1s 8083   # device becomes node 2 of 3
printf 'link plca off\n'    | nc rp2350-t1s 8083   # back to CSMA/CD
```

The helper refuses any interface that is not an EVB-LAN8670-USB, refuses an
identifier that is not below the node count (as does the device's command),
and restores the previous configuration when its stdin closes. The device does
NOT restore on its own — its runtime options last until the next reset, which
is what makes the next trap possible.

**The reflash trap this created, and its mirror image.** Until 2026-08-29 the
device booted CSMA/CD, so a board reflashed while the sticks held PLCA came
back as a CSMA/CD node on a PLCA segment - no lease, and `devcheck.sh`
reporting "never reported a build identity" against a healthy flash. Since
2026-08-29 the device boots PLCA node 2 of 3 (`NetCfg::tc6Link`, for the
erratum-s4 reason in `docs/GCC_BUILD.md` §13), and the trap is the other way
round: a board flashed while the sticks are on CSMA/CD sees no beacon and
never transmits. `t1s_lab.sh plca-ensure` (idempotent; `up` and `devcheck.sh`
call it) keeps the sticks on 0 and 1 of 3. Order still matters when switching
by hand: to CSMA/CD, device first (`link plca off`) then `plca-release`; back
to PLCA, device first (`link plca on 2 3`) then `plca-ensure` - a CSMA/CD node
cannot be reached across a PLCA segment. `net_t1s.py` does exactly this dance
to test both access methods and restores PLCA in a `finally`.

### PLCA vs CSMA/CD, measured — 2026-08-25

`./scripts/t1s_contention.py` against `./scripts/t1s_lab.sh with-plca
./scripts/t1s_contention.py`, two sticks, 1400-byte frames, three runs each:

| | one talker | two talkers | loss, two talkers |
|---|---|---|---|
| CSMA/CD | 9.86 Mbit/s (98.6 %) | 9.56 – 9.66 Mbit/s | **2.06 – 2.83 %** |
| PLCA, 2-node cycle | 9.80 Mbit/s (98.0 %) | 9.21 – 9.83 Mbit/s | **0.00 %, 3 of 3** |

**PLCA costs about 0.6 % of a single talker's throughput and removes contention
loss entirely.** That is the whole trade, and it is the expected one: the beacon
and the wait for a transmit opportunity are pure overhead when nobody is
competing, and collisions are pure loss when somebody is. No interface error
counter moved in any run, in either mode — the 2 % under CSMA/CD is collision
loss, which the MAC does not count as an error anywhere.

Read the loss column, not the rate column. Both modes saturate the medium; what
differs is whether a second talker costs frames. On a bus that is meant to carry
more than two nodes, that difference only grows.

**This settles the shipped-default question in PLCA's favour** for any segment
expected to hold more than one talker — but note the measurement is between two
Linux nodes with equal TO timers. It says what the medium does, not what the
firmware's TC6 pump does with it, so it is a bound to compare against and not a
result about the LAN8650.

**A second way round the trap, which needs no privileges at all.** The
short-circuit happens at the *routing* layer, to datagrams addressed to a local
address. Link-local multicast is not routed: a datagram sent to `ff02::1`
scoped to one stick leaves that stick's PHY, and the only path to the other
stick is the cable. Every interface has a link-local address as soon as it is
up, so this needs no DHCP, no bench addressing and no `sudo`. That is what
`segment-carries-traffic` in `net_t1s.py` does, counting arrivals in the other
interface's `rx_packets`; it is a floor rather than an equality because
background chatter lands in the same counter. It cannot replace the namespace
work for a *throughput* number under TCP, but it does prove the pair — which
was the part previously blocked on a helper that is still not written.

**Reference measurement, 2026-08-25, two sticks, CSMA/CD (PLCA off):**
one talker, 1400-byte UDP, counted at both PHYs —

| | |
|---|---|
| offered | 4952 datagrams |
| B transmitted | 4300 pkts / 6 252 200 B — 9.87 Mbit/s |
| A received | 4300 pkts / 6 140 400 B — 9.70 Mbit/s |
| including preamble/FCS/IFG | **9.86 Mbit/s of 10.00 — 98.6 % of line rate** |
| frame loss | 0.00 % |
| SQI after the run | 31/31 both ends |
| rx/tx errors, drops, CRC, collisions | 0 everywhere |

Comfortably above AN5992 §10's 9.43 Mbit/s, so the cable and termination are
not the limit. One methodological note, because it cost a wrong answer first
time round: `send()` returning is not the frame leaving. Timing the window from
the sender's last `send()` reported **10.44 Mbit/s on a 10 Mbit/s wire** — the
USB bulk queues and the PHY were still draining. The measurement has to run
until the receiver's counters go quiet.

### Tier 2 — device plus one stick

| Test | What it proves | Where |
|---|---|---|
| identity | DEVID read back over SPI: the bus carries correct words both ways | `net_t1s.py` — **written** |
| bring-up clean | the ~60-transaction vendor sequence completed, and is not silently retrying | `net_t1s.py` — **written** |
| bus integrity under load | no footer-parity, control-echo, header or malformed-chunk errors while traffic runs — **this is the SPI configuration's exam** | `net_t1s.py` — **written** |
| bus stable | SYNC losses, transaction stalls and data-path errors do not move under load | `net_t1s.py` — **written** |
| chunk edges | frames one byte under, exactly on, and one byte over every 64-byte chunk boundary survive reassembly | `net_t1s.py` — **written** |
| below line rate | the measured rate is under what the medium can carry | `net_t1s.py` — **written** |
| the whole existing suite | the stack above the link is unchanged by the link | `run_all.sh` — **works as is** |
| throughput floors | the `t1s` link class judges the board against 10 Mbit/s half duplex, not against the W5500 | `net_test.py` — **written, values DERIVED not measured** |
| timing sweep | **DONE 2026-08-28.** `backpressurePoll` 50→10 us: ~1 % everywhere, stays default. `chunkBudget` 2→6 ms: +11 % download, but ONLY together with the 16 KiB tx window — the full grid and the two-constraints lesson are at `T1sDriverTraits` in `src/ApplicationConfig.hpp` **Again 2026-12-26** with the driver's batches: 2 ms is 2 % faster in eight downloads, equal for uploads alone, and 20 to 35 % slower for an upload beside small senders, so 6 stands; `commandBudget` 1→0.5 ms: +2.6 % in eight downloads, not taken: shorter than one exchange of 16 chunks (0.56 ms) | measured |
| SPI mode 0 vs 3 | mode 3 recovers the PL022's back-to-back clocking, worth ~12 % on the W5500 — but this bus already carries 2x the medium, so it can only help via per-chunk overhead | to write, one-line change plus an A/B |
| device-side SQI | the board's own view of the physical layer, eight levels, polled (DS §7.5) — the host stick only ever reports the quality *at the host* | driver work + a `link` field |
| cable fault diagnostics | open, short and distance-to-fault from the device end (DS §7.6) | driver work; the host stick can do the same with `ethtool --cable-test` once Microchip's out-of-tree driver is installed |
| chunk batching | several chunks under one CS_N is explicitly allowed (DS §5.1). The old arithmetic ("cannot matter") ignored the per-EXCHANGE software cost, which `drv.chunks` measured at ~70 us against the wire's ~52 — at line rate the exchange, not the bus clock, was the RX ceiling | **DONE 2026-11-04**: up to 16 chunks per exchange, batch 1/2/4/8/16/31 measured (net Tc6Raw.hpp `DefaultTraits`); `drv.exchanges` beside `drv.chunks` shows the batch traffic fills |

### Tier 3 — device plus two or more sticks (multidrop, the real thing)

| Test | What it proves | Needs |
|---|---|---|
| two clients at once | the device serves two peers across a shared medium; staging ring and pool under contention | 2 sticks |
| fairness | neither client is starved while the other bulk-transfers | 2 sticks |
| PLCA coordinator loss | the follower survives its coordinator disappearing and recovers **without a chip reset** — link down must not read as SYNC loss | 2 sticks, device built as a follower |
| duplicate node ID | a second node claiming the device's identifier degrades the segment in the way PLCA says it should, and the device says so | 2 sticks |
| node-count mismatch | a node configured for the wrong count is a *detectable* misconfiguration, not mystery loss | 2 sticks |
| device frames on the wire | what the device transmits, captured from a node that is not talking to it | 3 sticks |

Most of Tier 3 can be driven **entirely from the host side**, because the
sticks' PLCA configuration is changeable at runtime while the device's is not.
A device flashed once as follower id 1 is enough to test coordinator loss,
duplicate identifiers and count mismatches — the host end is what moves.

### Tier 4 — integration

* `net_t1s.py` runs first in `run_all.sh` (**done**), so a bus problem is
  reported as a bus problem rather than as twelve failing suites.
* Floors in `net_test.py` replaced with measurements from the first good run.
* A soak on the segment (`soak_runner.sh`), watching the TC6 health counters
  the same way the W5500 soak watches its own.

## What to measure first

Read the kvasir-net skill's `measuring.md` before believing any A/B on this board:
run-to-run variance here is large enough to invent effects that are not there,
and layout alone has moved throughput 12 % (see the padding-sweep note in
`docs/TODO.md`). On this link specifically:

1. **The two-stick reference first.** Without it, every firmware number is
   unanchored.
2. `idlePoll` (200 µs) — sets idle latency and idle bus load. Derived, never
   measured.
3. `backpressurePoll` (50 µs) — sets upload throughput under credit pressure.
4. SPI mode 3 versus mode 0.
5. ~~Chunk batching under one CS~~ — DONE 2026-11-04, and it mattered: the
   arithmetic ("one chunk is 26 µs at 20.83 MHz against a medium that needs
   51 µs") left out the per-exchange software cost; 16 chunks per exchange took
   UDP receive from 5.6 to 9.4 Mbit/s.

Do **not** start with the SPI clock. At 20.83 MHz the bus already offers twice
what the medium can drain; it is arithmetically incapable of being the
bottleneck.

## Open decisions

* **Runtime PLCA control — DECIDED and DONE (2026-08-28).** `link plca on
  <id> <count>` / `link plca off` on the admin port; `Tc6Raw::configure_link`
  stores the options and re-runs bring-up; `LinkCommand` defers the apply
  until the reply is out (the RebootCommand pattern - the change tears down
  the connection carrying the reply). Host-verified end to end: the whole
  PLCA measurement above ran without a reflash. The command refuses id >=
  count and count < 2, the two silently-mute misconfigurations.
* **What the shipped default should be.** CSMA/CD still, but the ground has
  shifted. TCP measurement is now in: under CSMA the host retransmits ~400
  segments per 10 s bulk run (collision loss amplified by cwnd collapse);
  under PLCA, zero, and the echo round trip is 3.5x. The old objection - a
  node wrong about the node count is silently mute, and a compiled-in
  constant cannot detect disagreement - is half-answered: the role is
  runtime-settable now, and `link_up` reports the beacon, so the mute state
  is at least visible. What keeps CSMA/CD as the compiled default is
  first-contact: it is the only mode that needs no agreement, and a fresh
  flash must be reachable to be told anything. Bring the segment up CSMA,
  then switch it to PLCA at runtime - which is now one command per end.
* **`T1sNetTraits` sizing.** The windows are now measured (16 KiB / 16 KiB -
  the table at `T1sNetTraits` has the grid, including why tx 8 KiB capped a
  LOSSLESS segment at 6.99 Mbit/s). Still derived, never measured: the
  12-frame staging ring and the 32-slot pool.

## What already changed for this

| | |
|---|---|
| `scripts/t1s_lab.sh` | the bench: enumerate sticks, host onto the segment, PLCA, capture |
| `scripts/t1s_two_node.sh` | the reference measurement between two sticks, in namespaces so it is really on the wire |
| `scripts/net_t1s.py` | the link's own suite; runs the host half today, skips cleanly on non-T1S builds |
| `scripts/t1s_contention.py` | one talker vs two, in whichever mode is set — the PLCA A/B |
| `tools/t1s_plca_helper.c` | CAP_NET_ADMIN for PLCA, restricted to T1S sticks, held as a lease |
| `scripts/enable_t1s_tests.sh` | installs that helper, once, so PLCA needs no sudo |
| `scripts/run_all.sh` | `t1s` runs first |
| `scripts/net_test.py` | `t1s` link class with 10 Mbit/s half-duplex floors |
| `src/services/LinkCommand.hpp` | `link` over the admin port: PLCA role, beacon state, chip revision — and since 2026-08-28 runtime PLCA control (`link plca ...`) |
| `kvasir_devices/.../Tc6Raw.hpp` | `configure_link()`/`link_options()` (runtime link options, host-tested + mutation-verified) and the `drv.chunks*` pump-accounting counters |
| `scripts/t1s_lab.sh` | `plca-hold [total-nodes]`: the stick numbering can leave room for the device in the cycle |
| `src/HWConfig.hpp` | IRQ_N pulled up on the T1S builds (it is high-Z while the part is in reset) |
| `kvasir_devices/.../Tc6Raw.hpp` | the 50 ns post-deselect delay now cites `tcht`, the 40 ns CS_N high time |
