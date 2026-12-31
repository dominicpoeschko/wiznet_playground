# Working on this project

Everything needed to build, flash, log, and test the device, plus the traps that
cost real time to find. Written so someone (or some agent) starting cold can be
productive without rediscovering any of it.

Read `docs/TODO.md` next: it holds the open problems and, just as importantly,
the hypotheses that have already been tested and eliminated.

---

## 1. Layout

The project spans several sibling repositories under `~/repos`. Editing the
"library" ones is normal and expected - most of this project's work happens
there, not in the application.

| Path | What lives there |
|---|---|
| `~/repos/kvasir_work/wiznet_playground` | The application: `src/main.cpp` (wiring only), `src/services/` (the components), configs, test scripts, docs. Build directory is `build/`. |
| `~/repos/kvasir_work/kvasir_devices/src/kvasir/Net/drivers/` | Drivers: `W5500_raw.hpp`, `Cyw43/`, `Tc6/` (with the stack in `~/repos/kvasir_work/kvasir_devices/src/kvasir/Net/`). |
| `~/repos/kvasir_work/kvasir_devices/src/kvasir/Net/` | The TCP/IP stack: `Tcp.hpp`, `Ipv4.hpp`, `Ipv6.hpp`, `HybridRxQueue.hpp`, `NetTraits.hpp`, ... |
| `~/repos/kvasir_work/chip_rp2350/src/chip/rp_common/` | RP2350 peripheral drivers: `SPI.hpp`, `DMA.hpp`, `clock_config.hpp`. **This is the tree the build uses.** It used to be a separate `~/repos/chip`, with `chip_rp2350` an uncompiled copy; the tree moved on 2026-09-08 and the two are now one. Check `compile_commands.json` if in doubt. |

Key application files:

- `src/HWConfig.hpp` - pins, SPI mode, per-board wiring; SPI baud rates are
  CHOSEN from `clockSpeedValue` at compile time, not hardcoded.
- `src/HWConfigCommon.hpp` - `clockSpeedValue` (250 MHz; clk_sys == clk_peri, and
  every consumer adapts - see the comment there).
- `src/ApplicationConfig.hpp` - `WiredNetTraits` / `WifiNetTraits` (all stack sizing), and the `Eth` type alias that picks the driver.
- `src/main.cpp` - the wiring diagram: which services run, on which ports, in
  what order they are pumped. Nothing else. Every service is a component that
  owns its own sockets and its own state.
- `src/services/` - those components, one concern per header:
  `TcpEchoService`, `TcpSinkService` (and the `sink` digest command),
  `TcpSourceService`, the three `Udp*Service`s, `ControlService` (the 9003
  port and the device-initiated connection), `SlookService`, `AddressWatch`,
  `ApServices` (the AP's DHCP servers), `WifiPortal` / `CaptiveDns` /
  `ProvisionFallback` (the WiFi provisioning portal - radio builds only, see
  [WifiPortal.md](WifiPortal.md)), `NetMetrics` (every counter reader),
  `RebootCommand` (restart from the network - `reboot` on 8083, compiled out
  unless `Traits::faultInjection`, and the reason `net_switch.py` needs no
  credentials; a station leaves its network 150 ms before the reset - an access
  point that was not told gave the returning station no broadcast for a minute,
  TODO.md 000021 item 16),
  `AdminCommands` / `RoleCommand` (the admin verbs that belong to the device
  rather than to one service). The admin port itself - `LineCommandServer`,
  `TextWriter`, `LineReader` - moved into the stack on 2026-08-22 (see
  `kvasir_devices/docs/Net/LineCommandServer.md`): every application wants one.
- `src/StatusLed.hpp`, `src/Telemetry.hpp`, `src/Entropy.hpp` - the board-side
  components: the network-status LED, the half-second report, and the ring
  oscillator the stack's secrets are keyed from.

  Two conventions hold across all of them. A service that answers a question
  from the admin port implements `bool command(CommandLine const&, Writer&)`
  and is passed to `admin.service(...)` - there is no central switch. A service
  that holds a socket implements `reset()`, and the "link went away" path in
  `main` is a list of those calls.

---

## 2. Three boards, one source tree

`USE_CYW43`, `USE_LAN8650` and `USE_CH390` select which driver is compiled in.
It is a build-target choice, not a runtime one:

- **wired**: Pico + W5500 over SPI0. Targets without a prefix.
- **radio**: Pico 2 W + CYW43439 over PIO SPI. Targets with the `wifi_` prefix.
- **T1S**: Pico + LAN8650 10BASE-T1S MAC-PHY over SPI0, same six wires as the
  W5500. Targets with the `t1s_` prefix.
- **CH390**: a WCH CH390 10/100 Ethernet controller (an Olimex UEXT-CH390
  module) on SPI0, GPIO16-19, of the Pico 2 W that also carries the LAN8651.
  Targets with the `ch390_` prefix. A second *wired* link, on a host port and
  a network of its own (`ch390-lab`, 10.45.0.0/24; the W5500 board keeps
  `wiznet-lab`, 10.42.0.0/24 - `./scripts/wired_lab.sh` sets both up, and
  `docs/TESTING.md`, "The isolated test network", says why they are two).
  Found by mDNS (`rp2350-ch390`), not at an address. No reset and no interrupt
  wire - `kvasir_devices/docs/Net/Ch390Raw.md`.

Only one board is physically connected at a time (there is one J-Link). Almost
all of the recent work is on the wired board.

- **dual**: the wired board again, with the network on core 1. Targets with the
  `dual_` prefix, `USE_DUAL_CORE`. Same `main.cpp`: its network body is
  `netMain()`, which the single-core builds call from `main()` and this one from
  `core1Main()`. What runs where, and why the split is at the peripheral and not
  inside the stack, is in `src/ApplicationConfig.hpp` next to the two Startup
  lists. The things that differ from the wired build: TIMER0 is the clock
  (SysTick is per core), the SPI's two DMA channels sit on `DMA_IRQ_1` in core
  1's NVIC and the ADC's on `DMA_IRQ_0` in core 0's, and the RTT log has four
  up buffers - the printer's channel column reads 2 and 3 for core 1. Flash it
  with `./devcycle.sh dual_release_log`. Core 0 logs `core1 alive` every 10 s
  with both stacks' high-water marks and `core1 stalled` when the service loop
  stops turning; it does not relaunch core 1 (the network body's `Node` is a
  function-local static that a re-entered `core1Main` would meet half-dead):
  core 1's health check starves after two seconds and the watchdog resets the
  chip ten seconds later (`src/NetHealthChecks.hpp`). The wiring between the
  cores (`src/main.cpp`, `src/DualCore.hpp`) runs on two threads of a PC, under
  ThreadSanitizer and under ASan/UBSan, in `host/tests/dual_core_test.cpp`
  (`build/host/dual_core_test_tsan`), and the device suites against it with
  `./scripts/hostcheck.sh --dual`. The DMA split is checked at compile time: `Spi`
  claims `Dma1`'s channels and `Adc` claims `Dma0`'s, and `Startup` refuses a
  driver whose `DmaBase` is in the other core's list, in no list, or shares a
  channel or interrupt line with another instance. The same check covers a
  chip-wide interrupt in both vector tables, two peripherals on one GPIO, the
  controller's CS/RST pins (`Eth` is in the Startup list for that claim), a
  second driver on SPI0, and every config `clockSpeed` against what
  `HW::ClockSettings` provides. The SDK side of all this is
  `Kvasir_SDK/doc/multicore.md`.

**The T1S board is an RP2350 + LAN8651** (the MAC-PHY on SPI0; a board of its own
since 2026-12-22, before that a Pico 2 W shared with the radio), on a Kvasir debug
probe: `./scripts/devcheck.sh t1s_release_log` - see `kvasir_devices/docs/Net/Tc6.md`
and section 5.

The other half of that gap is now closed: an **EVB-LAN8670-USB** stick makes
this host an ordinary node on a 10BASE-T1S segment, so every suite in section 6
reaches a T1S device unchanged once one exists. [T1S_LAB.md](T1S_LAB.md) is the
bench — the address plan, the PLCA rules, the day-one bring-up order and the
test tiers, including the ones that need no RP2350 at all.

---

## 3. The one command

```bash
./scripts/devcheck.sh                  # release_log: host checks, build, flash, verify, test
./scripts/devcheck.sh wifi_release_log
./scripts/devcheck.sh release_log --skip-host --only services
```

Without a board, the host half stands alone and is what CI runs:

```bash
./scripts/run_host_checks.sh                  # docs, counters, unit tests, fuzz replay, coverage floor
./scripts/run_host_checks.sh --skip coverage  # the pre-push check
```

It runs kvasir_devices' `just net clang` (ctest label `net`) and `just net-coverage`, where the stack and its
tests live — see [kvasir_devices/docs/Net/Testing.md](../../kvasir_devices/docs/Net/Testing.md)
for what each check does and does not prove.

One check runs with every build instead: after the link of each shipped image (release, release_log; clang),
`scripts/check_hot_loop.py` reads its symbols and fails the build if a pass of the network loop - the Node's poll,
the service group's, the host services' - is a function of its own in flash rather than inside `netMain` in RAM
(CMakeLists.txt). The services pass once ran from flash in every release_log image, 9 KiB of the loop, and only a
section diff showed it.

**Use this rather than running the steps by hand.** It stops the log printer and
waits for the probe to actually be free, builds, flashes, and then makes the
device PROVE it is running the image that was just built - by comparing the
`build` field of `status` on the admin port against the identity string read
out of the freshly linked `.elf`. Only then does it run the suites. Every step
checks its exit code and a failure stops the run.

After the suites it reads **what the device itself reported** - its whole log
since the flash, for a UBSan report, an assertion of the C++ library's
hardening, and a boot report naming a panic or fault - and fails on any of
them, whatever the suites said. A board that stops in the middle of a suite is
back two seconds later and the suite's own "recovered" check passes: on
2026-11-15 a battery was ALL GREEN with a library assertion and a reboot inside
it, because this step then looked for `UB:` lines only, and only in the log
windows of suites that had failed or gone silent.

That last part is why it exists. A failed flash leaves the previous image
running, `run_all.sh` then tests THAT, and five green suites certify a binary
that was never programmed. The trap is documented in section 7 and it still
caught someone out on 2026-08-06, which is when this script was written. The
steps below are what it does; run them by hand only when you want one of them
in isolation.

**Without a board:** `./scripts/hostcheck.sh` runs ten of the device suites against the application built as
a Linux process (`host/`, the W5500 board's traits) in a private network namespace - 17 minutes for all of them
with `--quick`, a minute for one (`--only`), no probe, ASan and UBSan. It tries a service, the wiring or a suite
script; it does not judge an image. docs/TESTING.md, "Without a board".

## 4. Building

```bash
cd ~/repos/wiznet_playground/build
cmake --build . --target release_log
```

Twenty-four targets (`just build-all` builds them; the `usb_tty_` four are not
in the lists below), and **all of them must build before anything is called
done**:

```
release  release_log  debug  sanitize
wifi_release  wifi_release_log  wifi_debug  wifi_sanitize
t1s_release  t1s_release_log  t1s_debug  t1s_sanitize
ch390_release  ch390_release_log  ch390_debug  ch390_sanitize
dual_release  dual_release_log  dual_debug  dual_sanitize
```

```bash
cd ~/repos/wiznet_playground/build
for t in release release_log debug sanitize \
         wifi_release wifi_release_log wifi_debug wifi_sanitize \
         t1s_release t1s_release_log t1s_debug t1s_sanitize \
         ch390_release ch390_release_log ch390_debug ch390_sanitize \
         dual_release dual_release_log dual_debug dual_sanitize; do
    if cmake --build . --target $t > /tmp/b_$t.log 2>&1; then echo "$t OK"; else echo "$t FAIL"; fi
done
grep -ic warning /tmp/b_*.log | grep -v ":0"   # silence = no warnings
```

A full twenty-four-target build takes several minutes; a single target after a header
edit takes well under one.

The same source also builds in every other toolchain/library combination,
each in its own tree, as second readers rather than shipping toolchains:

| variant | compiler | C++ library | libc | runtime | tree |
|---|---|---|---|---|---|
| (default) | clang | libc++ (vendored) | llvm-libc (vendored) | compiler-rt | `build/` |
| `gcc` | arm-gcc | libstdc++ | newlib | libgcc | `build_gcc/` |
| `clang-gnu` | clang | libstdc++ | newlib | libgcc | `build_clang_gnu/` |
| `gcc-llvm` | arm-gcc | libc++ | llvm-libc | libgcc | `build_gcc_llvm/` |
| `clang-libcxx-llvm-libgcc` | clang | libc++ | llvm-libc | libgcc | `build_clang-libcxx-llvm-libgcc/` |
| `clang-libcxx-newlib-rt` | clang | libc++ | newlib | compiler-rt | … |
| `clang-libcxx-newlib-libgcc` | clang | libc++ | newlib | libgcc | … |
| `clang-libstdcxx-newlib-rt` | clang | libstdc++ | newlib | compiler-rt | … |
| `gcc-libcxx-newlib` | arm-gcc | libc++ | newlib | libgcc | … |

`libstdc++ + llvm-libc` is the one pair that is refused (both compilers, by
`util.cmake`, with the reason). Each of the others has caught something the
rest cannot see (`docs/GCC_BUILD.md`): a wire format whose size depended on
the compiler, a section attribute dropped under LTO, a hosted-vs-freestanding
assumption, clang-only syntax in the vendored libraries, a `long long` limit
gcc never defines for C++. One command per tree, silence or fail:

```bash
./scripts/build_variant.sh list                      # every variant
./scripts/build_variant.sh gcc-llvm                  # every target of that tree
BUILD_DIR=build_gcc_llvm ./scripts/devcheck.sh t1s_release_log --skip-host   # the same proof cycle on its image
```

`devcheck.sh`, `devcycle.sh` and `device_log.py` all take `BUILD_DIR` for this.

**Do not count `.elf` files to decide whether a build succeeded.** Stale
artefacts from previous builds are present and that check has produced a false
"all targets build" claim before. Check exit codes.

### Which target for what

| Target | Use |
|---|---|
| `release_log` | **The default working target.** Optimised, with RTT logging. Everything below assumes it. |
| `release` | No logging. Only for measuring the cost of logging. |
| `debug` | `-O0`. Far too slow to keep up with the network; do not draw throughput conclusions from it. |
| `sanitize` | UBSan. Also too slow for throughput (expect ~9/11 and lots of `stage drops`) - it is for finding undefined behaviour, not for benchmarking. |

---

## 5. Flashing and logs

Flashing and log capture are one operation: `uc_log_printer` holds the probe - a
J-Link allows exactly one connection at a time - and flashes the image itself.

`devcycle.sh` does the whole cycle and takes the target as an argument:

```bash
./devcycle.sh wifi_release_log                                 # on the probe the tree names for the board
./devcycle.sh release_log --jlink <nickname or serial>         # on this J-Link, for this call
```

It is `kvasir_bench.py cycle` (`kvasir-probe.sh`), on a J-Link as on a Kvasir debug
probe: build, flash **through the target's printer**, verified, and the printer
stays. No JLinkExe, no terms-of-use dialog, nothing killed. With no printer for the
target one is started (headless) after the headless printers of other targets on that
same probe are ended. Refused with exit 4, and nothing done: a `just log` window of
another target on the probe, and a printer or a claim of another session (its owner
is named; `--take-over` when the board is yours by agreement).

**A J-Link is named, there is no default** (2026-12-23). The name comes from
`--jlink`, or the tree's `JLINK_PROBE` / `JLINK_IP` cache entry; without one
`devcycle.sh` and `devcheck.sh` refuse before anything is flashed. The J-Links of the
bench move between boards - today three of the four hold a debug probe's own board,
which a flash by mistake would overwrite. Which J-Link and which probe has which
board: the table in `kvasir_work/CLAUDE.md`, "Boards and probes". JLinkExe by hand
takes `-USB <name>`; without a name it takes the only one there is.

**A board on a Kvasir debug probe** (2026-12-06, one setting per link since
2026-12-22). The probe is named **per board**, because this one tree holds the
images of four:

```bash
just set-probe usb:0BADF00D wifi   # wifi_          (WIZNET_WIFI_DEBUG_PROBE)
just set-probe usb:0BADF00E t1s    # t1s_           (WIZNET_T1S_DEBUG_PROBE)
just set-probe usb:0BADF00F ch390  # ch390_         (WIZNET_CH390_DEBUG_PROBE)
just set-probe jlink w5500         # wired, dual_   (WIZNET_W5500_DEBUG_PROBE): back on its J-Link
```

Forms: `usb` (the only probe on USB), `usb:<serial>`, `net`,
`net:<name or serial>`, `host:<address>[:<port>]`. The tree's cache is the record
(`just reconfigure` keeps it); `usb_tty_` stays on the tree's J-Link. The SDK's
tree-wide `KVASIR_DEBUG_PROBE` is **refused** at configure: it put all twenty-four
targets on one probe, and a `just wired` meant for the EDU then wrote the wired image
through it onto another board. So is one probe for two boards.

`devcheck.sh` stops no printer either, kills none between two flash attempts, and
reads **"what the device reported" from the printer's history behind the flash**
(`kvasir_bench.py log --since-mark`): the printer's `.rttlog` is not restarted by a
flash, so "the files touched since" hold the runs before it too and a `UB:` line of
an earlier run failed every clean run after it. Only when no printer serves the target
any more (or its history dropped lines) the files are read - whole, and said: that can
fail a clean run, never pass a bad one. Its checks: `./scripts/devcheck.sh self-test`
(in `run_host_checks.sh`).

**Verify the flash properly.** `JLinkExe` prints `Script processing completed.`
even when it never reached the target, so for a flash by hand that string alone
proves nothing. The printer reads the image back, and `devcycle.sh`'s exit code says
what came of it.

### Reading logs

```bash
cd ~/repos/wiznet_playground/build/rtt_log/release_log
f=$(ls -t | head -1)          # newest capture
tail -40 "$f"
grep ",crit," "$f" | tail     # errors only
```

Log lines are CSV: timestamp, core, file, line, function, level, uptime, message.

A target keeps ONE printer across flashes, so its newest file
holds several runs; the run since the last flash is
`python3 ../Kvasir_SDK/tools/kvasir_bench.py log build wifi_release_log --since-mark`
(`--grep`, `--level warn`; from the running printer, nothing is flushed or stopped).

Lines worth knowing:

```
w5500 raw: link up, 100 Mbit full duplex (PHYCFGR 0xbf)
net buffers: 181 KiB total (tcp 96 KiB, pool 56 KiB, ooo 0 KiB)
driver health: spi_wedges = 3        (one line per counter that MOVED, both boards)
net: tcp_retransmit_timeouts = 4     (likewise: one line per counter that MOVED)
vbus: ... loops/500ms: 4900
```

Both counter lines print **only when a value changes**, so silence means
healthy. `loops/500ms` is the main-loop rate: ~4900 idle (wired `release_log`,
2026-11-04; ~2300 before TODO 000015/000016), a few hundred under load. Pinned near 499 with no traffic means one millisecond is being burnt per
iteration - historically the signature of a wedged SPI command queue.

`stage drops` climbing during a UDP flood is expected: the test offers 20 Mbit/s
of echo and the device cannot transmit that fast.

### Restarting the device

There is no reset button in this flow. Re-flashing resets it, and that is the
normal way. Otherwise power-cycle the USB.

---

## 6. Testing

The device gets its address by DHCP - **check the log for the current one**,
do not assume. It has been `192.168.1.237`.

```bash
cd ~/repos/wiznet_playground
grep "DHCP lease" build/rtt_log/release_log/"$(ls -t build/rtt_log/release_log | head -1)"
```

### Content verification: what each direction can actually prove

Echo checks itself - the bytes come back, and the suite compares a rolling
SHA-256 of both directions. The one-way paths cannot do that, so each gets the
check it can support:

- **download** - the device sources a DETERMINISTIC stream
  (`services/TcpSourceService.hpp`; the host's side is
  `scripts/checked_stream.py`): one table of 2039 bytes, over and over, from
  each connection's first byte. The host knows the generator, so it verifies
  every received byte with no device cooperation and no cost on either side.
  The length is a prime on purpose. The stream this replaced repeated every
  256 bytes, and a stream that repeats every N reads the same after N * k
  bytes went missing, came twice or changed places - so a whole queue block
  of 1024 or 2048 bytes could do that unseen. The device also started its
  table again at every refill of the send queue, which agreed with the host
  only while refills were multiples of 256: any other queue layout was
  reported as a corruption that was none. `python3 scripts/checked_stream.py`
  is the check's own test (part of `run_host_checks.sh`): a run of every
  block and segment size missing, doubled and swapped must be found where it
  happens. `download-4` in the suite runs four at once - the only way to
  tell a position per connection from one for all.
- **upload** - only the DEVICE sees what arrived, so it keeps an FNV-1a digest
  of the sink stream, readable over the admin port (`sink`, `sink reset`,
  `sink on`, `sink off`). The host digests what it sent and compares.

The sink digest is **off by default**, and that matters: hashing every received
byte costs about 10 % of upload throughput (20.3 vs 22.9 Mbit/s measured), which
would silently distort the number the throughput test exists to report. The
verification runs as its own short, fully-drained 512 KiB burst - enabled,
measured, disabled - so speed and correctness are each measured without the
other in the way.

Two traps worth knowing, both hit while building this: `writer.drain()` returns
at the socket's high-water mark rather than on delivery, so a "sent" count
includes bytes still in the host's buffer; and the sink must be allowed to go
QUIET before its digest is reset, or data still in flight from the previous run
lands afterwards and the device appears to have received more than was sent.

### Throughput and correctness

```bash
python3 scripts/net_test.py 192.168.1.237 -t -m all        # the 11-test suite
python3 scripts/net_test.py 192.168.1.237 -t -m echo --seconds 10
```

`-t` selects throughput mode. **Without `-t` the same `-m echo` runs a
128-client concurrency test instead**, which the device (20 connections) cannot
satisfy and which looks like a hang. Almost always you want `-t`.

`-m` does not accumulate: passing it several times keeps only the last.

Modes: `echo upload download download-4 udp-echo udp-upload udp-download ping
arp refused udp-refused mcast all`. Useful flags: `--seconds`, `--chunk`,
`--no-ping`, `-p/--parallel`.

### Robustness

```bash
python3 scripts/net_robustness.py 192.168.1.237      # 12 tests
```

RST storms, half-open connections, data-after-FIN, zero-window stalls, garbage
injection, fragment reassembly (including interleaved senders), pool drain,
refused floods, rapid reconnect.

### Testing BOTH application APIs

The stack offers two ways for an application to move bytes, and they are
genuinely different code paths - not a style choice:

- **copy**: `conn.receive(buf)` / `conn.send(span)`, `port.service<N>(handler)` /
  `udp.send_to(ep, span)`. Bytes go through a buffer of the caller's.
- **nocopy**: `conn.receive_view()` / `conn.send_view()` with their own commit
  bookkeeping, and for UDP `port.service(handler)` hands the handler the pool
  packet the frame arrived in (`d.pkt`), which goes straight back out.

The demo services implement both, and the device picks at runtime, so one
firmware image covers both:

```bash
nc 192.168.1.237 8083 <<< "api"          # report
nc 192.168.1.237 8083 <<< "api copy"
nc 192.168.1.237 8083 <<< "api nocopy"
```

Both suites take `--api {copy,nocopy,both,asis}` and set it themselves:

```bash
python3 scripts/net_test.py 192.168.1.237 -t -m all --api both     # 22 tests
python3 scripts/net_robustness.py 192.168.1.237 --api both         # 24 tests
```

`both` runs the whole suite once per API and tags each result (`echo/nocopy`,
`echo/copy`). `asis` is the default and leaves the device alone.

**Run `--api both` before calling anything done.** The robustness suite is where
a lifetime or commit bug in the borrowing views would surface - RST storms,
half-closes, garbage, pool drains - and testing one API tests half of what
ships. Measured difference, for reference: nocopy wins on the transmit-heavy
paths (download 12.06 vs 10.99 Mbit/s, UDP download 17.07 vs 16.22, UDP upload
0.0 % vs 1.0 % loss).

### Metrics, straight off the network

The device serves its counters on the **admin port, TCP 8083**, in both builds.
This is usually the fastest way to find out what the stack actually did, and it
needs no J-Link and no log:

```bash
python3 scripts/net_metrics.py 192.168.1.237                    # everything
python3 scripts/net_metrics.py 192.168.1.237 --nonzero          # only what moved
python3 scripts/net_metrics.py 192.168.1.237 --json             # machine readable

# what a single test run changed - the most useful form by far
python3 scripts/net_metrics.py 192.168.1.237 --save /tmp/before.json
python3 scripts/net_test.py 192.168.1.237 -t -m echo --seconds 10
python3 scripts/net_metrics.py 192.168.1.237 --diff /tmp/before.json
```

The wire format is deliberately dull - `<name> <value>` per line, ending with a
line reading `end` - so `nc 192.168.1.237 8083 <<< metrics` works just as well.
`net.` is the protocol stack (`Counters.hpp`), `drv.` the link driver's health
block, `board.` the DMA's bus errors (`services/BoardHealth.hpp`).

Other admin commands: `status` (address, role, API mode), `api [copy|nocopy]`
(see above) and `slook [find <pattern>|stop]` (service discovery - see below).
On the radio build, `mode <sta|ap> [ssid] [passphrase]` switches roles at
runtime (not stored: a reboot goes back to the stored networks), and `wifi`
stores the networks themselves in the board's flash: `wifi sta <ssid hex>
[<passphrase hex>]`, `wifi ap <ssid hex> <passphrase hex>` (an open access
point is refused), `wifi forget sta|ap`; `wifi` alone says what is stored, never
what it is. scripts/wifi_settings.py sends them from a credentials file
(docs/TESTING.md "WiFi credentials").

**Note `nc` needs to hold the connection open** - the device streams the table
across several service passes, so `nc -q1` can cut it off. `net_metrics.py`
reads to EOF and does the right thing.

The counters also appear in the log, but only the ones that CHANGED, once a
second. That is the right view while watching a device; the admin port is the
right view when you arrive at one.

### Compiling metrics out

`Traits::metrics = false` in the traits struct replaces every counter with a
shared no-op sink: the increments scattered through the stack generate no code,
the counter block costs one byte instead of ~180, and a metrics dump reports
nothing rather than failing to compile. **Measured: 6724 bytes of flash**
(61392 -> 54668 text, ~11 %).

Leave it on unless the image is genuinely tight. Adding a counter is one line in
the `KVASIR_NET_COUNTERS` list in `Counters.hpp` - both the enabled and disabled
types, the dump and the diff are all generated from it, so nothing can fall out
of sync.

### IPv6

The stack is dual-stack throughout and `scripts/net_ipv6.py` proves it: ping6,
byte-exact TCP echo, TCP bulk, refused ports, UDP echo, FRAGMENTED UDP (both
reassembly and TX fragmentation), ICMPv6 port-unreachable and mDNS - 9 tests
against the device's link-local address (derived EUI-64 from the MAC; there
is no RA/DHCPv6 server on the bench LAN, so no global address).

```bash
python3 scripts/net_ipv6.py 192.168.1.237          # 9 tests
```

The radio suites `portal`, `switch`, `ap` (see [WifiPortal.md](WifiPortal.md)) and `dhcp-client`
(see [TESTING.md](TESTING.md)) all run on a normal pass. `switch` and `ap` each take the board off this network and put it back; both skip
themselves, loudly, on a wired build or a host with no free WiFi interface.

Service ports (both families): TCP 8080 echo / 8081 sink / 8082 source /
8083 admin; UDP 9000 echo / 9001 sink / 9002 source / 9003 control, plus
7331 for slook discovery (multicast 239.255.13.37). **Radio builds only:**
TCP 80 is the WiFi provisioning portal, and UDP 53 is its captive-portal DNS
responder, which is bound only while the board is an access point. Both are
`#ifdef USE_CYW43`, which is why `tcp.listeners` is 5 in `WifiNetTraits` and 4
in the other two. Port 7 is NOT a
service - probing it and reading the RST as a family bug cost real time.
Second trap of the same shape: Linux delivers ICMPv6 port-unreachable only
on a CONNECTED UDP socket; an unconnected probe times out and looks like a
missing stack feature.

### mDNS and PTP

```bash
python3 scripts/mdns_query.py rp2350-wiznet        # A record, QU and QM paths
python3 scripts/ptp_master.py enp0s31f6 --seconds 20
```

`mdns_query.py` auto-appends `.local` (a query without it looks exactly like
a dead responder) and is importable (`mdns_query.query(name)`). The PTP
master prints each answered Delay_Req; the device's own log line shows path
delay (~280 us on this LAN) and a stable offset.

### slook - service discovery, in both directions

slook is a small multicast discovery protocol (UDP 7331 on 239.255.13.37,
aglio-serialised) that several other projects on this bench already speak. The
device runs it on the software stack via `slook/kvasir_net.hpp`, so it is
identical on the wired and radio builds.

Unlike mDNS - which only ever responds - the device is **both halves**: it
announces the services it runs, and it can ask for services other hosts run.
That asking direction is not exercised by anything else in this firmware.

It advertises two services, sharing a prefix so slook's `name#` prefix match
has something to match:

```
<hostname>.echo    -> TCP 8080
<hostname>.admin   -> TCP 8083
```

Announcements carry every address the stack holds - IPv4, the IPv6 link-local
and the SLAAC global.

The host counterpart is `~/repos/slook_test`:

```bash
cd ~/repos/slook_test/build && cmake .. && ninja
./slook_test --pattern '#'                    # find everything on the LAN
./slook_test --pattern 'rp2350#'              # just the boards
./slook_test --pattern '#' --advertise bench-host.ntp --advertise-port 123
```

`--advertise` is what makes the DEVICE'S client side testable: it publishes a
service (with this host's real interface addresses) for the device to find.

From the admin port:

```bash
nc <ip> 8083 <<< "slook"                  # state, counters, advertised, found
nc <ip> 8083 <<< "slook find bench#"      # start asking; '#' alone finds all
nc <ip> 8083 <<< "slook stop"
```

Two things worth knowing when reading `slook`:

- **`slook_sent` staying flat is correct, not broken.** The announce runs every
  5 s but slook only puts a Response on the wire when the service actually
  differs from what it last published. A DHCP renewal that changes the address
  becomes a fresh announcement; one that does not is silent.
- **`slook_received` climbs with nothing of ours running.** There is another
  slook speaker on this LAN (192.168.1.2 as of 2026-08-05) multicasting
  queries. The device is right to ignore them - they do not match its names.
  Confirm with `dumpcap -i enp0s31f6 -f "udp port 7331" -a duration:20 -w /tmp/c.pcapng`
  before suspecting the device.

Measured on the radio board, 2026-08-05: both directions work, `slook find
bench#` resolved `bench-host.ntp 192.168.1.110 123`, zero send failures, and
the full suites were unaffected (24/24 robustness, 9/9 IPv6, 21/22 throughput
with the one FAIL - udp-upload loss - reproducing clean three times in a row).

### The soak runner

```bash
./scripts/soak_runner.sh 192.168.1.237 3600        # one hour
```

Cycles ALL of the above (both `--api both` suites, net_ipv6, mdns, ptp, plus
`net_soak.py`'s 2-minute mixed-load/latency-percentile test) until the
deadline. A cycle fails if any suite fails or any MALFUNCTION counter moved
(`cmd_q_stalls`, `rx_stalls`, `socket_reopens`, `forced_flushes`,
`link_timeouts`); bounded-recovery counters (`spi_overruns`/`spi_wedges`, `stage_drops`,
`rsr_unstable`) are recorded as info. Per-cycle logs and `summary.txt` land
in `build/soak_logs/<timestamp>/`. Exit 0 iff every cycle was clean.

### Others

`net_soak.py` (standalone mixed-load), `net_scenarios.py`, `net_rawtest.py`,
`net_mode_cycle.py` (radio AP/station switching).

### What "good" looks like right now (wired, 250 MHz core, 62.5 MHz PIO SPI mode 3; 2026-11-05)

`release`, 2 x 10 s each (`net_test.py -t -m <mode> --seconds 10 --no-ping`), the W5500 on the PIO master
(HWConfig.hpp `EthPioSpiConfig`; the PL022 at 41.67 MHz gave 22.7 / 19.6 / 10.4 / 26.9 the same morning):

```
TCP upload      26.8 Mbit/s             UDP download  39.4 at 0.0 % loss
TCP download    24.6
TCP echo        13.5
devcheck release_log + sanitize: ALL GREEN, zero UB reports (t1s, dhcp-client, slaac skip as always)
drv.spi_overruns / spi_wedges 0 outside the fault suite
```

The core clock is 250 MHz and everything derives from `clockSpeedValue`
(HWConfigCommon.hpp) at compile time - PLL, core voltage, flash timing, both
SPI rates, the radio's sampling phase. Changing the clock is one line; see
docs/TODO.md section 3 for what adapts and the radio validation checklist.

Absolute numbers drift with the environment by 1-2 Mbit/s between sessions
(measured: an identical build read upload 18.5 in the morning and 16.2 in the
afternoon). Judge changes by same-hour A/B, never against yesterday's table.
During TCP echo, `tcp_rx_no_chunk`, `tcp_retransmit_timeouts`,
`tcp_fast_retransmits`, `tcp_dup_acks` and the peer's `TcpRetransSegs`/PAWS
counters should ALL stay zero - those are the regression tests that matter.

During TCP echo the device's `tcp_retransmit_timeouts`, `tcp_fast_retransmits`
and `tcp_dup_acks` should all stay ZERO. If they climb again, suspect a TSval
regression first (docs/TODO.md section 0b) and check `nstat | grep PAWS` on
the PC before anything else. `drv.spi_overruns` is a frame the PIO machine
stalled in (reported failed, the driver resyncs at once): 0 in a clean run since
the PIO master (TODO 000017); on the PL022 it counted up with `spi_wedges` in
mode 3 (TODO sections 0e and 000015). `drv.cmd_q_stalls` moving is never normal.

### Measurement discipline - this matters

Run-to-run variance on this board is large. TCP upload has read anywhere from
1.2 to 16.6 Mbit/s across *nominally identical* configurations, and more than
one confident conclusion this project made has been withdrawn afterwards.

- **At least three runs per configuration**, and quote the spread.
- **One variable at a time.**
- Fresh flash, device otherwise idle.
- Prefer a low-variance proxy where one exists. The driver's `tx done: N us,
  len M` log is ±7 us across frames and settles an SPI-level question in one
  run, where end-to-end throughput would need ten.

### Looking at the peer's view

Very often more informative than anything on the device.

```bash
ss -tin dst 192.168.1.237          # during a run: cwnd, snd_wnd, rwnd_limited, retrans
nstat -n; <run a test>; nstat      # kernel deltas: TCPRetransSegs, TCPTimeouts,
                                   # TCPLostRetransmit, TCPOFOQueue, TcpInCsumErrors
```

`rwnd_limited:NN%` says the peer was blocked on **our** advertised window.
`TcpInCsumErrors 0` rules out corruption. `TcpExtPAWSEstab` counts segments
the PC threw away because their TIMESTAMPS went backwards - the failure the
device cannot see at all (TODO section 0b). `nstat` needs no root.

**Packet captures need no root either**: `dumpcap` carries capabilities and
this user is in the wireshark group.

```bash
dumpcap -i enp0s31f6 -f "host 192.168.1.237" -a duration:15 -w /tmp/cap.pcapng
tshark -r /tmp/cap.pcapng -Y "ip.src==192.168.1.237 && tcp.analysis.retransmission" | wc -l
tshark -r /tmp/cap.pcapng -Y "ip.src==192.168.1.237 && tcp.analysis.lost_segment" | wc -l
```

Retransmissions WITHOUT lost segments at the wire = the retransmits are
spurious and the peer is discarding good frames above its capture point -
which is how the PAWS bug was caught.

---

## 7. Traps

**A stale `JLinkExe` holds the probe.** If a flash times out or is killed, the
process survives and every later flash reports `Cannot connect to the
probe/programmer`. Fix:

```bash
pkill -f "JLinkExe -If SWD"; pkill -f JLinkGUIServerExe; sleep 2
```

**The J-Link EDU terms-of-use dialog.** Once per calendar day a dialog blocks
every connect, and `-NoGui 1` does not suppress it. `scripts/jlink_accept_terms.sh`
pre-accepts it deterministically; run it before any J-Link invocation. The
symptom without it is a hang right after `InitTarget() end`, which looks exactly
like dead hardware. (It bit this session because a helper script had the wrong
path to it and silently did nothing.)

**`pgrep -f <pattern>` matches the waiting shell itself**, so
`until ! pgrep -f net_mode_cycle; do ...` never exits. Use `pgrep -x` or match
on something narrower.

**An unbounded loop in the application is the same bug as one in the driver.**
`while(!conn.receive(buf).empty())` looks like the obvious fix for a throughput
cap; with a peer sending flat out the queue never empties, `poll()` is never
reached, and the device leaves the network entirely. Bound every drain loop.

**A watchdog must measure progress, not wall time.** The RX batch watchdog once
timed from when the batch started, so a slow *application* looked identical to a
stalled driver and it reset healthy hardware. Restart the timer on each unit of
work actually completed.

**Every wait needs a bound, including the ones across calls.** `processCommandQ`
bounded itself to 1 ms per call but had no bound across calls, so it spun that
millisecond on every poll for ever. Both remaining hangs this project has had
were of exactly this shape.

**clangd diagnostics used to be frequently wrong here. They are not any more -
but the reason is worth knowing.** The stack is header-only, so the compiler
never sees a header on its own: `main.cpp` includes `HWConfig.hpp` first, which
defines `Kvasir::Chip::part`, and only then the chip and service
headers that consume it. clangd instead opens one header and compiles it
standalone as `-x c++-header`, so that definition was simply absent, the first
chip include failed, and `-ferror-limit` filled the rest of the file with
cascade noise (`no member named 'CurrentChip'`, missing `std::span`, ...). The
Net headers in `kvasir_devices` had it worse: nothing in the firmware's
compilation database mentions them at all, so they got *no* compile command -
no include path, and a default C++ standard old enough to reject `constexpr` on
a defaulted constructor.

Two `.clangd` files fix it. This repo's forces the same prelude the compiler
gets (`-include HWConfig.hpp`); `kvasir_devices/.clangd` points at the host unit
suite's compilation database, which is the only build that compiles those
headers natively with the firmware's own language settings. Both are checked in.

Measured with `scripts/clangd_check.py`, which counts real diagnostics -
**not** clangd's own "All checks completed, N errors" line, which counts every
error-level log message and is dominated by `tweak: DefineOutline ==> FAIL`
noise that has nothing to do with parsing:

| | files clean | diagnostics |
| --- | --- | --- |
| before | 12/38 | 364 (22 files capped by `-ferror-limit`, so really more) |
| after  | 38/38 | 0 |

`kvasir_devices/build/clang/compile_commands.json` has to exist for the
second half of that to hold. `./scripts/run_host_checks.sh` produces it; if the
squiggles ever go strange again, run `scripts/clangd_check.py` before believing
anything, and check that file exists first.

The exercise also found five headers that were not self-contained - they named
`Kvasir::Net::to_text`, `Kvasir::Net::UdpEndpoint`, `Kvasir::Net::PortClass`, `CYW43::Security` and
`readVbus()` without including anything that declares them, and compiled only
because `main.cpp`'s include order happened to get there first. Those are fixed.
A header that needs an include is a real defect even when the build is green:
the includes in `main.cpp` are sorted, so a rename is all it would take to
break one.

---

## 8. Where the interesting code is

- `W5500_raw.hpp` - MACRAW driver. An async SPI command queue (`Commands::`
  variant + `Call_Self` continuations) drives every register access. **Its
  stated invariant: no loop may re-arm itself without a deadline or an attempt
  cap.** Health counters exist for each bound.
- `Tcp.hpp` - the TCP engine: window management, RFC 5681 congestion control,
  SACK, timestamps, out-of-order reassembly. ~2700 lines and the densest file.
- `HybridRxQueue.hpp` - receive queue that keeps large segments in the packet
  they arrived in and copies small ones. `free_space()` **is** the advertised
  window; it must never promise more than the queue can actually store.
- `NetTraits.hpp` - all compile-time sizing and feature switches, plus
  `footprint<T>()` (byte cost, computed at compile time, logged at boot) and
  `validate_traits<T>()` (inconsistent combinations become compile errors).
- `ArenaRing.hpp` / `BufferArena.hpp` - shared-slab ring buffers. Note
  `readable()` returns **at most one block**, so every borrowing loop must loop.

### House rules

- Never vendor third-party driver code. Vendor sources may be read as protocol
  documentation only; firmware blobs are the accepted exception.
- WiFi credentials and secrets never live in a config struct or a build flag -
  they are supplied programmatically through the API (`wifi` on the admin port,
  stored in the board's flash; src/services/WifiSettings.hpp).
- Modern C++26 throughout: enum classes, concepts, `std::span`, serializer
  structs. Not C-with-classes.
- Comments explain *why*, and cite the measurement or RFC that motivated the
  code. Several comments in these files exist because the obvious alternative
  was tried and failed; keep that history.

## Throughput numbers move with binary layout, not just with the change

Measured 2026-08-08. A `std::array<std::byte, N>` static placed before `eth` in
`main()` - padding, not one instruction of the stack changed - moves upload
throughput by 12 %:

| padding | upload (Mbit/s, 3 runs) |
|---|---|
| 16 B | 20.79 20.90 20.77 |
| 64 B | 20.97 20.82 20.86 |
| 256 B | 19.30 19.24 18.68 |
| 1024 B | 19.17 19.06 18.94 |

Runs *within* one build are tight (spread about 0.2). Reflashing the same
binary reproduces its number. So the "huge run-to-run variance" this board is
known for is not run-to-run at all - it is **build-to-build placement**, and it
is as large as almost any effect we go looking for.

What this means in practice:

* A throughput A/B across two builds is only trustworthy if the effect is much
  bigger than 12 %, or if the layout is controlled. Two builds that differ by
  16 bytes of statics are already two different experiments.
* Prefer counted quantities when one will answer the question. `pool.*_peak`,
  `arena.peak`, `arena.service_peak` and the object sizes from
  `arm-none-eabi-nm` are exact and deterministic; they settled both the packet
  pool and arena questions on 2026-08-08 after throughput could not.
* When throughput genuinely is the question, sweep a padding static the way the
  table above does and report the range, not a single build's number.
* Sweep the padding on **both** arms. The table above is an UPLOAD measurement,
  and the band is not the same in the other direction: the same sweep run on
  2026-08-18 moved DOWNLOAD by only about 0.6 %. So "12 %" is not a universal
  threshold to wave an A/B past - it is one direction's band, and the band is
  cheap to measure directly. Controlling both arms is what let a real 2 %
  download difference be told apart from placement (docs/TODO.md 00000).
* An A-B-A repeat across two builds proves nothing here. Reflashing the same
  binary is *expected* to reproduce its number, so a repeat confirms placement
  is stable - not that the code caused the difference.

Earlier conclusions taken from single-build A/B comparisons - including the
arena block table in `ApplicationConfig.hpp` - carry this caveat and are worth
re-running with padding control before they are relied on again.
