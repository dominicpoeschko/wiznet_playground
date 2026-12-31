# Long interrupts and XIP cache pressure: `irqload`

What does the network loop do when an interrupt takes 5 ms out of every 20, or when its code is thrown out of the
flash cache a thousand times a second? No image could be asked: `stall` stops the loop, not the interrupts, and the
bus masters' completions kept coming. With `-DWIZNET_IRQ_LOAD=ON` the network images carry one more admin command that
does both, for a bounded time. It is **off by default** - the admin port is unauthenticated, and this is a way to take
the device's time from it - and an image without the option holds nothing of it.

| file | |
|---|---|
| `src/services/IrqLoad.hpp` | the bounds, the reading of a request, the interrupt's body and schedule |
| `src/services/IrqLoadCommand.hpp` | the command, and the measurement of the loop's turns |
| `src/rp2350/IrqLoadLever.hpp` | the RP2350's lever: TIMER1's alarm, the NVIC priority, the cache maintenance |
| `host/IrqLoadLever.hpp` | the Linux process's: a timer's signal; no cache, no priorities |
| `host/tests/irq_load_test.cpp` | bounds, schedule, both ends, the report, on a made-up clock (`hostcheck.sh`, CI) |
| `scripts/net_irqload.py` | the device suite (`run_all.sh`: `irqload`); `--self-test` in `run_host_checks.sh` |

## The command

```
irqload watch 5s                    measure only: the loop's worst turn without a load
irqload hold 2ms 10ms 5s [2 [0]]    an interrupt that spins 2 ms, every 10 ms, for 5 s; NVIC priority 2, core 0
irqload xip 1ms 5s [15 [0]]         an interrupt that invalidates all of the XIP cache, every 1 ms, for 5 s
irqload stop                        end it now
irqload                             the state and the last job's numbers, durations with their unit
```

Without a priority it is 2; without a core it is the network loop's (0, in the `dual_` images 1). `worst_turn` is the
longest time from one pass of the loop to the next, `worst_turn_held` the interrupts' part of it. In the `dual_` images
that part is the network core's: a load on core 0 shows in `fired` and `held` only.

**Bounds** - a request beyond one is refused, and says which:

| | |
|---|---|
| length of a hold | 10 us .. 1 s; at priority 0 of the single-core images 50 ms |
| period | 100 us .. 10 s, and at least the length and a ninth more, 50 us at least |
| the whole job | 100 ms .. 60 s, one at a time |

An interrupt that takes longer than its period allows (an eviction every 100 us) comes later instead: the loop always
has a tenth of the time. The job ends by itself twice over: its interrupt does not arm again past the end, and the
loop disarms it there.

**The watchdog stays fed.** It bites after 10 s without a healthy turn (`src/NetHealth.hpp`), and between two passes
of the loop lie at most one hold and ten times the pass's own time. A watchdog reset under an accepted load is a
finding, not the load's expected end. The one case where it is the expected end: TIMER1 itself stops inside a hold, so
that the spin never ends - then the watchdog is what brings the board back.

## The hardware (RP2350 datasheet)

- **Priorities** (3.7: 4 bits, 16 levels, 0 the most urgent). In these images: SysTick 0, the PIO SPI masters 1, the
  DMA completions and the ADC 3. So 2 delays the DMA completions but not the PIO master's; 15 delays the loop alone;
  0 delays everything, the clock too.
- **Why 50 ms at priority 0**: the single-core images' clock is SysTick, 24 bits (67 ms at 250 MHz), whose wraps an
  interrupt of priority 0 counts. A hold over two wraps would lose one, and all the stack's timeouts with it. The
  `dual_` images run on TIMER0 and have no such limit.
- **The timer** is TIMER1 (12.8: 1 us, independent of the core's clock), which nothing else uses; its alarm 0 is
  `TIMER1_IRQ_0` (Table 95).
- **The eviction** writes to the 2048 set/way addresses of the maintenance window at `0x18000000` (4.4.1.1, operation
  0: invalidate). It drops lines without writing them back; these images write nothing through the cache. One cache
  serves both cores.
- **That it evicted** is the report's `evicted`: after each eviction a word that was in the cache just before is read
  again, and has to miss (CTR_ACC less CTR_HIT, 4.4.4). `xip_misses`, the whole job's, does not say it: a loop that
  runs from flash misses about two million times a second by itself, more than any load evicts.

## Without a board

`./scripts/hostcheck.sh --only irqload` runs the suite against the Linux process: the command, the transfers and the
judge are the board's, the interrupt is a signal's handler. The evictions are left out there (a [SKIP] line each), and
the throughput after the loads is not judged: the process shares the PC with whatever else runs.

## On a board

The `ch390_`, `t1s_` and `wifi_` images; the wired and `dual_` ones need a W5500 board that is not the debug probe. The option
gets a build tree of its own, so that the usual one keeps the images that are flashed otherwise:

```bash
tree="$PWD/build/irqload"
just build_dir="$tree" configure                # once
just build_dir="$tree" set-probe usb:<serial> ch390   # a board on a Kvasir probe; the same for t1s and wifi
cmake "$tree" -DWIZNET_IRQ_LOAD=ON              # the tree keeps it
BUILD_DIR="$tree" ./scripts/devcheck.sh ch390_sanitize --skip-host --only services,irqload
BUILD_DIR="$tree" ./scripts/devcheck.sh t1s_sanitize --skip-host --only services,irqload
BUILD_DIR="$tree" ./scripts/devcheck.sh wifi_sanitize --skip-host --only services,irqload
```

The new tree has the default `WIZNET_ADMIN_ALLOW` (CMakeLists.txt): a radio board that joins another network answers no
admin command there, and the suite cannot load it. Add that network's prefix to the default list in the `cmake` line.

`services` first is the check that the board is well before it is loaded. Expected: `irqload: ok, 11 loads, 0
failures`, a worst turn near the hold's length in every `hold` row, and no watchdog or panic line in the device's log.
One load by itself: `./scripts/net_irqload.py <ip> --load "hold 1s 2s 2" --seconds 10`.

What a failure means: `scripts/net_irqload.py`'s head. In short - a wrong byte or a counter that nothing explains is
the firmware's; a driver's watchdog that fired although the loop's worst turn was shorter than its bound blamed the
chip for the loop's pause; throughput that does not come back after the load is a window or a pool that did not
recover. A failure of the first `watch`, before any load, is no finding about interrupts: a counter that this image's
ordinary traffic moves and neither the script's lists nor `scripts/known/weather.txt` name. The line under a cell names
what moved and is explained, with its count: the frames a load cost.
