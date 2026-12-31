#pragma once
#include "HWConfigCommon.hpp"

#include <chip/rp_common/SPI.hpp>
#include <chrono>

namespace HW {

#ifdef USE_CYW43

// ---- Pico 2 W: CYW43439 WLAN module --------------------------------------
// The wifi chip owns GPIO23/24/25/29; the board LED is WL_GPIO0 *on the wifi
// chip* (driven through the driver), and VBUS/VSYS sensing hangs off wifi
// GPIOs too, so neither is available as a plain MCU pin here.
namespace Pin {
    using wl_on = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin23));   // WL_REG_ON
    using wl_data
      = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin24));   // shared DATA / IRQ
    using wl_cs  = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin25));   // CSn
    using wl_clk = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin29));   // CLK
}   // namespace Pin

struct PinConfig {
    static constexpr auto powerClockEnable
      = list(clear(Kvasir::Peripheral::RESETS::Registers<>::RESET::io_bank0),
             clear(Kvasir::Peripheral::RESETS::Registers<>::RESET::pads_bank0));

    // WL_REG_ON starts low (chip off, the driver controls power-up timing),
    // CS idles high. DATA/CLK are configured by the wifi SPI driver.
    static constexpr auto initStepPinConfig
      = list(makeOutput(HW::Pin::wl_on{}), makeOutputInitHigh(HW::Pin::wl_cs{}));
};

// WiFi bus (PIO half-duplex SPI on PIO0/SM0): DATA=GPIO24, CLK=GPIO29.
// Same config convention as the SPI peripheral configs; CS (GPIO25) is
// driven manually by the network driver.
struct WifiSpiConfig {
    static constexpr auto clockSpeed = clockSpeedValue;
    // The PIO SPI runs at clockSpeed / (2 * half), a whole number of PIO
    // cycles per clock half, 2 at least. CHOSEN from the clock, not
    // hardcoded: the shortest half whose rate stays under the ceiling this
    // project trusts on real wiring. 42 MHz is that ceiling - the chip's
    // own gSPI limit is 50, and the driver asserts both that limit and the
    // RX sampling-phase timing in nanoseconds (Cyw43PioSpi.hpp), so an
    // unworkable clockSpeedValue fails the build instead of corrupting the
    // bus.
    //   150 MHz -> half 2 = 37.5 MHz (the long-validated configuration)
    //   250 MHz -> half 3 = 41.67 MHz (fast sampling phase, 24 ns period)
    static constexpr auto wifiSpiMaxTrusted = 42'000'000;
    static constexpr auto baudRate          = [] {
        auto half = 2;
        while(clockSpeedValue / (2 * half) > wifiSpiMaxTrusted) { ++half; }
        // Round up where inexact, like the wired config: the driver's
        // near-integer check of the half tolerates the hair either way.
        return (clockSpeedValue + 2 * half - 1) / (2 * half);
    }();
    static_assert(baudRate >= 20'000'000,
                  "an awkward clockSpeedValue left the wifi bus crippled - pick a "
                  "clock whose half divides into the 20-42 MHz range");
    static constexpr auto dataPinLocation = Pin::wl_data{};
    static constexpr auto sclkPinLocation = Pin::wl_clk{};
    static constexpr auto pioInstance     = 0;
    static constexpr auto smInstance      = 0;
};

// On-chip ADC: internal temperature sensor only (GPIO29/ADC3 is the wifi CLK).
struct AdcConfig {
    static constexpr auto clockSpeed           = 48'000'000;
    static constexpr auto callbackFunctionSize = 4;
    static constexpr auto pins                 = brigand::list<>{};
    static constexpr auto enableTempSensor     = true;
    static constexpr auto sampleRate           = 48'000;
    static constexpr auto isrPriority          = 3;
};

#elifdef USE_LAN8650

// ---- Pico 2 W with a LAN8651 10BASE-T1S MAC-PHY on SPI0 -------------------
//
// This used to share the W5500 board's block, on the assumption that a T1S
// board would be that board with a different chip on it. The board that now
// exists is not, and both differences come from the carrier rather than from
// the MAC-PHY:
//
//   * The MAC-PHY is on the LOW SPI0 pin group (GPIO2-7), not the high one
//     (GPIO16-21).
//   * GPIO23/24/25/29 belong to the CYW43439 even in an image that never
//     speaks to it, so this board has no user LED, no VBUS sense and no VSYS
//     divider - all three sit behind the radio. USE_CYW43 is not defined
//     here, so nothing powers the radio up; WL_REG_ON is DRIVEN low rather
//     than left floating, because an undriven enable pin is decided by
//     leakage instead of by us.
//
// The LAN8651 is the LAN8650 in a larger package - one die, one data sheet
// (DS60001734F is titled "LAN8650/1"), one driver. The pins keep their
// `eth_*` names so `ApplicationConfig.hpp` reads identically for all three
// backends.
namespace Pin {
    // The type names are this project's; the trailing comment gives the
    // LAN8651 pin and the RP2350 function it needs.
    using eth_sclk
      = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin2));   // SCLK    SPI0 SCK
    using eth_mosi
      = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin3));   // SDI     SPI0 TX
    using eth_miso
      = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin4));   // SDO     SPI0 RX
    using eth_cs
      = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin5));   // CS_N    manual
    using eth_int
      = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin6));   // IRQ_N   input
    using eth_rst
      = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin7));   // RESET_N manual

    // WL_REG_ON. No radio in this image; see the note above.
    using wl_on = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin23));
}   // namespace Pin

struct PinConfig {
    static constexpr auto powerClockEnable
      = list(clear(Kvasir::Peripheral::RESETS::Registers<>::RESET::io_bank0),
             clear(Kvasir::Peripheral::RESETS::Registers<>::RESET::pads_bank0));

    // SPI0 and the ADC configure their own pins. Only the manually driven
    // controller lines and the digital inputs are set here.
    static constexpr auto initStepPinConfig
      = list(makeOutputInitHigh(HW::Pin::eth_cs{}),
             makeOutputInitHigh(HW::Pin::eth_rst{}),
             // IRQ_N, which this driver never reads - it polls. Pulled up
             // anyway because every LAN8650/1 SPI pin is HIGH IMPEDANCE while
             // the part is in reset (DS60001734F 3.3), and that is precisely
             // the window this firmware spends holding RESET_N low. The data
             // sheet also notes that some hosts need a 10k pull-up to VDDP on
             // this pin; the MCU's own is free.
             action(Kvasir::Io::Action::inputPU, HW::Pin::eth_int{}),
             // Radio off, deliberately rather than by default.
             makeOutput(HW::Pin::wl_on{}));
};

// LAN8651 SPI bus (SPI0): SCLK=GPIO2, SDI=GPIO3, SDO=GPIO4.
// CS_N (GPIO5) and RESET_N (GPIO7) are driven manually; IRQ_N is GPIO6 and
// this driver does not read it.
//
// The baud rate has a measured story now (see below); mode, drive strength and
// slew still come from the data sheet. If bring-up ever reports a PHYID
// mismatch, suspect the baud rate first - that is exactly what a one-bit
// receive error looks like from inside the driver, and it is what happened
// here at 25 MHz.
struct SpiLan8650Config {
    static constexpr auto clockSpeed      = clockSpeedValue;
    static constexpr auto instance        = 0;
    static constexpr auto misoPinLocation = Pin::eth_miso{};
    static constexpr auto mosiPinLocation = Pin::eth_mosi{};
    static constexpr auto sclkPinLocation = Pin::eth_sclk{};
    // 15.625 MHz, and the ceiling above it is MEASURED, not quoted.
    //
    // The data sheet allows 25 MHz (section 5, "supporting SCLK clock rates up
    // to a maximum of 25 MHz") and at a 250 MHz core that is exactly
    // reachable - div 10, CPSDVSR 2 with SCR 4. It does not work on this
    // wiring. Bench leads, 2026-08-26, and the corruption is worth writing
    // down because it names its own cause:
    //
    //   MOSI  00 00 08 00 | 00 00 00 00 | 00 00 00 00
    //   MISO  00 00 00 00 | 00 00 0c 00 | 00 00 00 60   <- at 25 MHz
    //   MISO  00 00 00 00 | 00 00 08 00 | 00 00 00 40   <- at 15.625 MHz
    //
    // Every set bit has acquired the bit below it: the echoed 0x08 reads
    // 0x0c, STATUS0's 0x40 reads 0x60. A single 1 sampled twice is a
    // setup/hold violation on the RECEIVE path, not noise - noise is not
    // that tidy. The PL022 samples MISO on the clock edge with no
    // input-delay compensation, so at a 40 ns period the part's clock-to-out
    // plus the leads eat the budget. The W5500 has the identical story one
    // struct down, at 50 MHz, for the identical reason.
    //
    // The bring-up then failed with "not a LAN8650/1 (PHYID mismatch)",
    // which is worth noting as a symptom: a bus that corrupts one bit
    // reports the wrong CHIP, not a bad bus.
    //
    // THERE IS NOTHING IN BETWEEN. The PL022 divides clk_peri by
    // CPSDVSR * (1 + SCR) with CPSDVSR even, and its solver refuses a
    // request it cannot hit within 1 %. 250 MHz / 12 = 20.83 MHz is not
    // representable within that tolerance and fails the BUILD; the next
    // exact divisor below 25 MHz is 16. So the ladder here is 25.0 (corrupts)
    // then 15.625 (clean), and the cliff cannot be bisected any finer without
    // moving CLK_PERI_DIV or the core clock.
    //
    // MEASURED, three net_t1s.py runs each, one variable changed:
    //
    //             throughput          echoes/6s   ping      corruption
    //    1.95 MHz  1.03 Mbit/s            377     2.35 ms   none
    //   15.62 MHz  3.60 3.61 3.64         ~1310   0.89 ms   none
    //   25.00 MHz  bring-up never completes                 every reply
    //
    // At 15.625 MHz the bus carries 64/68 of the SCLK rate = 14.7 Mbit/s of
    // chunk payload against a 10 Mbit/s wire, so the MEDIUM is the bottleneck
    // again - which is where it belongs, and why the remaining gap to 25 MHz
    // is worth nothing. 3.6 Mbit/s round-trip is 7.2 Mbit/s of wire traffic
    // on a shared half-duplex medium.
    //
    // IF IT MISBEHAVES: lower this first. Judge a change by
    // drv.footer_parity / drv.control_echo / drv.spi_errors over a full
    // net_t1s.py run, never by throughput - throughput improves happily while
    // the error counters climb. And if the wiring is ever made properly
    // (short, grounded, terminated), retry 25 MHz: the limit measured here is
    // the LEADS, not the part.
    static constexpr auto lan8650SpiMaximum = 16'000'000;
    // The divisor must divide the clock EXACTLY, which is what keeps the
    // ceiling above adjustable without a build failure. The solver rejects a
    // request it cannot hit within 1 %, and an inexact division lands just
    // under an achievable rate - so div 12 (20.83 MHz) and div 126 (1.98 MHz)
    // both fail to build, while 10, 16 and 128 are fine. Requiring exactness
    // makes the search skip the rates that do not exist instead of stopping
    // on one.
    static constexpr auto baudRate = [] {
        auto div = 4;
        while(clockSpeedValue / div > lan8650SpiMaximum || clockSpeedValue % div != 0) { div += 2; }
        return clockSpeedValue / div;
    }();
    static_assert(baudRate <= lan8650SpiMaximum,
                  "the LAN8650/1 is specified to 25 MHz and this exceeds it");
    // The floor is where the bus can no longer clock a chunk in the time the
    // driver allows one, NOT where it stops being fast - the paragraphs above
    // own that judgement. It is deliberately far below break-even (10.6 MHz,
    // where 64/68 of the SCLK rate stops covering the wire) so that dropping
    // the ceiling to debug wiring stays a one-line change.
    static_assert(baudRate >= 500'000,
                  "an awkward clockSpeedValue left the T1S bus too slow to clock a chunk");
    // Mode 0, from the data sheet: "On the rising edge of SCLK the data is
    // captured, while on the falling edge of SCLK the data will change", with
    // SCLK idle low in figure 5-1.
    //
    // Mode 3 samples on the same edge and differs only in the idle level, so
    // it is very likely to work too - and it is worth trying, because the
    // PL022 cannot clock CPHA=0 frames back-to-back and that costs ~2 idle
    // SCLK per byte (it was worth 12 % on the W5500, see below). Not chosen
    // here because nothing has verified it on this part, and a wrong guess
    // about clock phase corrupts every byte.
    static constexpr auto mode          = Kvasir::Hal::ClockMode::mode0;
    static constexpr auto driveStrength = Kvasir::Io::DriveStrength::mA8;
    static constexpr auto slewFast      = true;
    static constexpr auto isrPriority   = 1;
};

// On-chip ADC: the internal temperature sensor only. GPIO29 is the radio's
// CLK on this carrier, so there is no VSYS divider to sample - the same
// situation as the wifi build, for the same reason.
struct AdcConfig {
    static constexpr auto clockSpeed           = 48'000'000;
    static constexpr auto callbackFunctionSize = 4;
    static constexpr auto pins                 = brigand::list<>{};
    static constexpr auto enableTempSensor     = true;
    static constexpr auto sampleRate           = 48'000;
    static constexpr auto isrPriority          = 3;
};

#elifdef USE_CH390

// ---- Pico 2 W with a WCH CH390 10/100 Ethernet controller on SPI0 ---------
//
// The same carrier as the LAN8651 block above, and the same consequences of
// it: GPIO23/24/25/29 belong to the radio, so there is no user LED, no VBUS
// sense and no VSYS divider, and WL_REG_ON is driven low.
//
// The controller is an Olimex UEXT-CH390 module (a CH390D) on the SPI0 pin
// group GPIO16-19 (RP2350 datasheet, Table 3: SPI0 RX / CSn / SCK / TX) - the
// four pins the W5500 has on its board, without that board's reset (GPIO20)
// and interrupt (GPIO21) lines. The module brings power and the four SPI
// lines to its connector and nothing else: its reset pin has a pull-up on the
// module and its interrupt pin is not routed. So there is no `eth_rst` and no
// `eth_int` here - the driver resets the chip through a register and polls
// (kvasir_devices/docs/Net/Ch390Raw.md).
//
// SPI0 is the LAN8651's block too, on its other pin group (GPIO2-7): only the
// pins named here get the SPI function, and the LAN8651 is parked rather than
// ignored - its chip select high and its reset low, which also leaves its SPI
// pins high impedance (DS60001734F 3.3) and keeps it off its segment. Nothing
// of this block touches GPIO20/21, where this carrier has the I2C bench chain.
namespace Pin {
    using eth_miso
      = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin16));   // SDO     SPI0 RX
    using eth_cs
      = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin17));   // SCS     manual
    using eth_sclk
      = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin18));   // SCK     SPI0 SCK
    using eth_mosi
      = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin19));   // SDI     SPI0 TX

    // The carrier's other tenants, held quiet by this image.
    using lan8650_cs  = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin5));
    using lan8650_rst = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin7));
    using wl_on       = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin23));
}   // namespace Pin

// The CH390's pins are none of the carrier's other tenants': the LAN8651 on
// GPIO2-7, the I2C chain on GPIO20/21, the radio on GPIO23/24/25/29. A wired
// image that drove one of those would talk into another part's bus.
template<typename P>
inline constexpr bool freeOnThisCarrier = [] {
    auto const n = Kvasir::Io::pinNumber(P{});
    return !(n >= 2 && n <= 7) && n != 20 && n != 21 && !(n >= 23 && n <= 25) && n != 29;
}();
static_assert(freeOnThisCarrier<Pin::eth_sclk> && freeOnThisCarrier<Pin::eth_mosi>
              && freeOnThisCarrier<Pin::eth_miso> && freeOnThisCarrier<Pin::eth_cs>);

struct PinConfig {
    static constexpr auto powerClockEnable
      = list(clear(Kvasir::Peripheral::RESETS::Registers<>::RESET::io_bank0),
             clear(Kvasir::Peripheral::RESETS::Registers<>::RESET::pads_bank0));

    // SPI0 and the ADC configure their own pins. Only the manually driven
    // lines are set here.
    static constexpr auto initStepPinConfig
      = list(makeOutputInitHigh(HW::Pin::eth_cs{}),
             // The LAN8651: not selected, and in reset.
             makeOutputInitHigh(HW::Pin::lan8650_cs{}),
             makeOutput(HW::Pin::lan8650_rst{}),
             // Radio off, deliberately rather than by default.
             makeOutput(HW::Pin::wl_on{}));
};

// CH390 SPI bus (SPI0): SCK=GPIO18, SDI=GPIO19, SDO=GPIO16; SCS (GPIO17) is
// driven manually.
struct SpiCh390Config {
    static constexpr auto clockSpeed      = clockSpeedValue;
    static constexpr auto instance        = 0;
    static constexpr auto misoPinLocation = Pin::eth_miso{};
    static constexpr auto mosiPinLocation = Pin::eth_mosi{};
    static constexpr auto sclkPinLocation = Pin::eth_sclk{};
    // The chip takes 72 MHz (CH390DS1 V1.8, 9.4.1); what limits the rate here
    // is the PL022, which samples MISO on the clock edge half a period after
    // the chip was told to change it, with no input-delay compensation. The
    // chip's output is valid up to 6.5 ns after the falling edge (9.4.1, T6);
    // pads and leads come on top.
    //
    // MEASURED 2026-11-15 on this module's leads (`--only test`, release_log;
    // the exact rates a 250 MHz core has are 62.5, 31.25, 25, 15.625, 12.5):
    //
    //   62.5  MHz  half period  8 ns  the identity reads shifted by one bit
    //                                 (0e00 c828 for 1c00 9151): MISO is
    //                                 sampled a clock late. Not a wiring
    //                                 fault - this rate needs the PIO master.
    //   31.25 MHz  16 ns  clean: upload 23.4, download 21.8, udp-down 26.7
    //   25    MHz  20 ns  clean: upload 19.4, download 18.1, udp-down 21.5
    //   15.625 MHz 32 ns  clean: upload 12.2-13.2, download 12.2, udp-down 14.0
    //
    // "Clean" = drv.spi_align_errors (the chip's own count of SPI frames that
    // ended inside a byte), drv.spi_overruns and drv.rx_pointer_resets all 0.
    // Until that day this stood at 16 MHz, the LAN8651's ceiling on the same
    // carrier (25 MHz corrupts THAT part) taken over unmeasured - which cost
    // this board 40 % of its throughput for no reason of its own.
    //
    // AT 31.25 MHz drv.rx_pointer_resets is NOT always 0: four times in 3 of
    // 13 throughput passes (all three the first pass after a flash, of which
    // there were 8 - which may be chance), never in six passes at 25 MHz,
    // never at 15.625 MHz.
    // Each time the driver stood one full-size record behind an overflow
    // recovery and the chip's write address read below its receive ring. The
    // bus is clean both ways at this rate (no checksum failure in the device's
    // stack nor on the host), the reset recovers it in milliseconds, every
    // suite passes - and the cause is not known (docs/TODO.md 000019). The
    // rate stays here on dominic's word ("ok for now, the wiring is bad at the
    // moment"); 25 MHz is the next rung down.
    //
    // IF IT MISBEHAVES: lower this first, and judge a change by those three
    // counters over a full suite run and by BOTH ends' checksum counters
    // (the device's stack; `nstat` TcpInCsumErrors / UdpInCsumErrors on the
    // host), never by throughput.
    static constexpr auto ch390SpiMaximum = 32'000'000;
    static constexpr auto baudRate        = [] {
        auto div = 4;
        while(clockSpeedValue / div > ch390SpiMaximum || clockSpeedValue % div != 0) { div += 2; }
        return clockSpeedValue / div;
    }();
    static_assert(baudRate <= ch390SpiMaximum);
    static_assert(baudRate >= 500'000,
                  "an awkward clockSpeedValue left the CH390 bus too slow to be useful");
    // Mode 3: the chip takes mode 0 and mode 3 (CH390DS1 8.1, Table 9-5), the
    // driver asks for 3, and the PL022 runs CPHA=1 frames back to back where
    // CPHA=0 costs ~2 idle SCLK per byte (12 % on the W5500, see below).
    static constexpr auto mode = Kvasir::Hal::ClockMode::mode3;
    // The LAN8651's settings on the same leads. The vendor's manual asks for
    // short wires between module and controller (ringing, crosstalk); if the
    // error counters above move, slower edges are the second thing to try.
    static constexpr auto driveStrength = Kvasir::Io::DriveStrength::mA8;
    static constexpr auto slewFast      = true;
    static constexpr auto isrPriority   = 1;
};

    #ifdef USE_CH390_PIO_SPI
// The CH390 on the PIO SPI master (the default since 2026-12-20; CMake option
// WIZNET_CH390_PL022_SPI puts it back on SPI0; chip_rp_common PioSpiQueued.hpp): the same four pins, SPI mode 3, at
// clk_sys / 5 = 50 MHz - the chip's typical SCK (CH390DS1 V1.8, 9.4.1 Table 9-5, T1:
// 50 typical, 72 at most), a rate the PL022 does not have (its prescaler is even, PL022
// TRM DDI0194H 2.2.3: 62.5, 41.67, 31.25 MHz from 250 MHz).
// SCK low 2 cycles (8 ns: MOSI's setup before the rising edge, T4 3 ns) and high 3
// (12 ns: its hold, T5 2 ns). The machine samples each bit during the next one, at the
// cycle the round trip below leaves inside the bit.
//
// THE ROUND TRIP IS MEASURED (2026-12-20, this board, plans/net_test_strategy BOARD_RUNS.md
// "Round eight board re-runs", step 7): the image built at sample lags 6, 7 and 8 (24, 28 and
// 32 ns after the falling edge - every sample cycle this clock has; lag 5 is never chosen),
// ch390_sanitize services + test + limits each: drv.spi_align_errors, drv.spi_overruns,
// drv.rx_pointer_resets and the checksum counters of both ends 0 at all three. A bit is valid
// from the round trip to the round trip plus one bit (20 ns), so 24 ns clean bounds it from
// above and 32 ns from below: 12..24 ns (the estimate had been T6, 2..6.5 ns, plus 9..15 ns of
// leads and pads: 11..22). Its middle keeps the sample at 7 cycles (28 ns). The full battery
// at lag 7 is clean too, and the bus gives +32..41 % over the PL022 at 31.25 MHz.
struct Ch390PioSpiConfig {
    static constexpr auto     clockSpeed   = clockSpeedValue;
    static constexpr auto     pioInstance  = 0;   // this image uses no other PIO
    static constexpr auto     smInstance   = 0;
    static constexpr unsigned cyclesPerBit = 5;
    using Sck                              = Pin::eth_sclk;
    using Mosi                             = Pin::eth_mosi;
    using Miso                             = Pin::eth_miso;
    static constexpr std::chrono::nanoseconds misoRoundTripMin{12};   // measured, see above
    static constexpr std::chrono::nanoseconds misoRoundTripMax{24};
    // the bus's one rate, the driver's ceiling (NetCfg::spiCeiling)
    static constexpr auto baudRate = clockSpeedValue / cyclesPerBit;
    static_assert(baudRate <= 72'000'000,
                  "the CH390 takes 72 MHz at most (CH390DS1 9.4.1, T1)");
};
    #endif

// On-chip ADC: the internal temperature sensor only, as in the LAN8651 block
// (GPIO29 is the radio's on this carrier).
struct AdcConfig {
    static constexpr auto clockSpeed           = 48'000'000;
    static constexpr auto callbackFunctionSize = 4;
    static constexpr auto pins                 = brigand::list<>{};
    static constexpr auto enableTempSensor     = true;
    static constexpr auto sampleRate           = 48'000;
    static constexpr auto isrPriority          = 3;
};

#else

// ---- Pico (non-W) with a W5500 Ethernet controller on SPI0 ----------------
//
// This block carried the LAN8650 build too, until a T1S board existed. It no
// longer does: that board turned out to be a Pico 2 W with the MAC-PHY on a
// different pin group, so it has a block of its own above rather than a set
// of #ifdefs threaded through this one.
namespace Pin {
    using led = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin25));

    // Ethernet controller on SPI0
    using eth_miso = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin16));   // SPI0 RX
    using eth_cs
      = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin17));   // CSn (manual)
    using eth_sclk = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin18));   // SPI0 SCK
    using eth_mosi = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin19));   // SPI0 TX
    using eth_rst
      = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin20));   // RSTn (manual)
    using eth_int
      = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin21));   // INTn (input)

    // VBUS sense: high if VBUS is present, else low
    using vbus_sense = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin24));

    // VSYS/3 monitor on ADC3
    using vsys_sense = decltype(makePinLocation(Kvasir::Io::port0, Kvasir::Io::pin29));
}   // namespace Pin

struct PinConfig {
    static constexpr auto powerClockEnable
      = list(clear(Kvasir::Peripheral::RESETS::Registers<>::RESET::io_bank0),
             clear(Kvasir::Peripheral::RESETS::Registers<>::RESET::pads_bank0));

    // SPI0 / ADC pins are configured by their respective peripherals. Here we only
    // configure the manually driven controller lines and the digital inputs.
    static constexpr auto initStepPinConfig = list(makeOutput(HW::Pin::led{}),
                                                   makeOutputInitHigh(HW::Pin::eth_cs{}),
                                                   makeOutputInitHigh(HW::Pin::eth_rst{}),
                                                   makeInput(HW::Pin::eth_int{}),
                                                   makeInput(HW::Pin::vbus_sense{}));
};

// The W5500 on a PIO SPI master (chip_rp_common PioSpiQueued.hpp) since 2026-11-05: SPI mode 3 at clk_sys / 4 = 62.5
// MHz, MISO sampled during the next bit (6 machine cycles = 24 ns after the falling edge that put it out, chosen at
// compile time from the round trip below). It replaced the PL022 (SPI0 at the smallest even divider under 42 MHz:
// 41.67 at 250 MHz), which samples at the rising edge and read VERSIONR wrong at 50 MHz on this wiring (2026-08-04);
// that configuration's history - mode 3, the SEND_OK wedge, the drive strength - is in docs/TODO.md section 5 and git.
// A PIO machine read the W5500 clean at 75 MHz (test_examples 208_w5500_pio_spi_probe, on this board, 2026-11-05), and
// the bit offsets placed MISO's change 14..18 ns after the falling edge as the machine sees the pin (synchroniser
// bypassed, 8 mA, fast slew). W5500 pins: MISO GPIO16, SCLK 18, MOSI 19; CSn (17) and RSTn (20) are driven by the
// driver.
struct EthPioSpiConfig {
    static constexpr auto clockSpeed  = clockSpeedValue;
    static constexpr auto pioInstance = 0;   // the wired builds use no other PIO
    static constexpr auto smInstance  = 0;
    using Sck                         = Pin::eth_sclk;
    using Mosi                        = Pin::eth_mosi;
    using Miso                        = Pin::eth_miso;
    static constexpr std::chrono::nanoseconds misoRoundTripMin{14};
    static constexpr std::chrono::nanoseconds misoRoundTripMax{18};
};

// On-chip ADC: VSYS/3 monitor on ADC3 (GPIO29) plus the internal temperature sensor.
struct AdcConfig {
    static constexpr auto clockSpeed           = 48'000'000;
    static constexpr auto callbackFunctionSize = 4;
    static constexpr auto pins                 = brigand::list<Pin::vsys_sense>{};
    static constexpr auto enableTempSensor     = true;
    static constexpr auto sampleRate           = 48'000;
    static constexpr auto isrPriority          = 3;
};

#endif

}   // namespace HW
