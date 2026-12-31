#pragma once
#include "AdcSampler.hpp"
#include "HWConfig.hpp"
#include "NetHealth.hpp"
#include "services/AddressServerConfig.hpp"
#include "services/BoardHealth.hpp"
///

#include <array>
#include <atomic>
#include <chip/rp_common/ADC.hpp>
#include <chip/rp_common/DMA.hpp>
#include <chip/rp_common/PioSpiQueued.hpp>
#include <chip/rp_common/SPIQueued.hpp>
#include <chip/rp_common/Trng.hpp>
#include <cstdint>
#include <kvasir/Runtime/Standard.hpp>
#include <kvasir/StartUp/StartUp.hpp>
#include <optional>
#include <span>
#include <string_view>

#ifdef USE_CYW43
    #include "kvasir/Net/drivers/Cyw43/Cyw43PioSpi.hpp"
    #include "kvasir/Net/drivers/Cyw43/Cyw43Raw.hpp"
#elifdef USE_LAN8650
    #include <kvasir/Net/drivers/Tc6/Lan8650.hpp>
#elifdef USE_CH390
    #include <kvasir/Net/drivers/Ch390/Ch390Raw.hpp>
#else
    #include <kvasir/Net/drivers/W5500_raw.hpp>
#endif

#ifdef WIZNET_IRQ_LOAD
    #include "IrqLoadLever.hpp"
#endif

#ifdef USE_DUAL_CORE
    #if defined(USE_CYW43) || defined(USE_LAN8650) || defined(USE_CH390)
        #error "USE_DUAL_CORE is a wired (W5500) variant only"
    #endif
    #include "DualCore.hpp"

    #include <kvasir/StartUp/SecondaryCore.hpp>
// Per core: SysTick would be wrong from the other core. See HWConfigCommon.hpp.
using Clock = HW::TimerClock;
#else
using Clock = HW::SystickClock;
#endif
// the fault handler, the stack protector, a boot-loop guard and the boot report (kvasir/Runtime/Standard.hpp)
using Runtime = Kvasir::Runtime::Standard<Clock>;

// The RP2350's true random number generator, checked samples (chip/rp_common/Trng.hpp): the
// stack's 128-bit key comes from it (Entropy.hpp).
using Trng = Kvasir::Trng::Trng<>;

// The address types and literals NetCfg and main.cpp spell unqualified, in every
// variant.
using Kvasir::Net::DhcpIpConfig;
using Kvasir::Net::Gateway;
using Kvasir::Net::Ipv4Address;
using Kvasir::Net::MacAddress;
using Kvasir::Net::StaticIpConfig;
using Kvasir::Net::SubnetMask;
using Kvasir::Net::operator""_mac;
using Kvasir::Net::operator""_ip;
using Kvasir::Net::operator""_gateway;
using Kvasir::Net::operator""_subnet_mask;

#ifdef USE_CYW43

// ---- Pico 2 W: CYW43439 WLAN + software TCP/IP stack ----------------------

struct DmaConfig {
    // ch0: ADC
    static constexpr auto numberOfChannels     = 1;
    static constexpr auto callbackFunctionSize = 4;
};

using Dma = Kvasir::DMA::DmaBase<DmaConfig>;

using Adc
  = Kvasir::ADC::ADCDmaBehavior<HW::AdcConfig, Dma, Dma::Channel::ch0, Dma::Priority::low, 1000>;

// Stack sizing/timing is a traits type: derive from the library defaults and
// override only what this application needs. Everything in the stack (pools,
// rings, caches, timers) is templated on it.
struct WifiNetTraits : Kvasir::Net::BaseNetTraits {
    // A build-time ceiling on what these traits may cost. footprint() - the
    // same arithmetic Node logs at boot - must stay under it, so a config
    // that quietly grows becomes a BUILD error naming the number instead of
    // a boot-log line one flash too late. A RATCHET like the coverage
    // threshold: raise it deliberately, with the growth in hand, never to
    // turn a red build green. Measured 221688 B on 2026-08-28; 229304 B on
    // 2026-11-26, 72 B under the 224 KiB this was, and 229816 B with the tail
    // loss probe on (its state: 32 B on each of the 16 connections) - raised
    // for that, by one step of 4 KiB. Kept at that by dominic on 2026-11-27,
    // asked with the alternatives (225 KiB; 224 KiB and no probe on the radio).
    // 244 with the arena's eight blocks more (arenaBlocks below): 16 KiB.
    static constexpr std::size_t ramBudget = 244 * 1024;

    // A mechanism the library leaves off by default, on for this board
    // (dominic, 2026-11-26). The tail loss probe with loss detection by time
    // (RFC 8985): a lost LAST segment is sent again after about two round
    // trips instead of waiting out the retransmission timer - with two or
    // three segments in flight that is every loss. What it costs here:
    // docs/TODO.md 000021.
    static constexpr Kvasir::Net::TcpFeatures features{.lossProbe = true};

    // Sizing lives in aggregates; see net/NetTraits.hpp. This
    // is deliberately spelled out rather than inherited, because these values
    // are what the test suites assume.
    //
    // WINDOWS ARE SIZED BY THE RADIO'S ROUND TRIP, WHICH IS THE WHOLE POINT.
    // A TCP connection cannot carry more than one window per round trip, and
    // the radio's RTT is an order of magnitude worse than the wire's: ~4 ms
    // idle and ~20 ms while a transfer runs (measured 2026-08-05; that is wifi
    // aggregation and power-save, not this stack). With the 4 KiB windows this
    // used to have, a single connection was pinned near 6 Mbit/s while UDP -
    // which has no window feedback at all - managed 30 on the same radio in
    // the same minute. Four parallel TCP streams reached 14.8: THAT is what
    // proved the limit was per-connection, not the bus, the CPU or the radio.
    //
    // Measured on hardware, three runs each, one variable at a time
    // (2026-08-05, 41.67 MHz bus, station mode):
    //
    //             4 KiB      4 KiB      16 KiB     32 KiB     <- rx/tx window
    //             no arena   arena      arena      arena
    //   upload    2.45-2.81  2.54-2.91  14.9-15.6  16.6-18.0  Mbit/s
    //   download  6.28-6.37  4.65-5.11  16.8-17.4  22.8-23.1
    //   echo      4.53-4.57  3.22-3.42  9.68-9.95  10.9-11.0
    //
    // Two things to read off that table. The window was worth 3-6x. And the
    // arena is NOT free on the radio - at unchanged windows it cost 24 % of
    // download and 27 % of echo, which refutes what this comment used to
    // claim ("the radio shows no such penalty"). It is still the right trade,
    // because it is what makes the windows affordable at all, and the window
    // gain dwarfs it - but the next person to size this should know they are
    // buying the window WITH the arena's overhead, not getting it free.
    //
    // Why the arena is needed: rxBytes/txBytes are then the most one
    // connection may hold rather than what all sixteen permanently reserve, so
    // an idle connection costs one reserved block instead of a full window
    // pair. Reserving 32 KiB pairs outright would be 16 x 64 KiB = 1 MiB on a
    // part with 520 KiB. As configured this is 128 KiB of arena - the same
    // TCP footprint as the 4 KiB contiguous rings it replaced.
    //
    // The wired board makes the OPPOSITE choice, and both are measured: the
    // arena costs the W5500 about 6x on the round-trip tests (echo 3.32 ->
    // 0.54 Mbit/s, upload 12.63 -> 1.90, at 25 and again at 37.5 MHz). A
    // segmented ring hands out one block-sized run at a time, so borrowing
    // views loop far more often per segment; the W5500's per-frame SPI budget
    // is tight enough for that to dominate, and its RTT is low enough that it
    // does not need the big window in the first place.
    //
    // Stopping at 32 KiB is deliberate: a single stream now reaches 23 Mbit/s
    // against a 28 Mbit/s four-stream ceiling, so the remaining headroom is
    // device-wide rather than per-connection, and on a lossy medium a larger
    // window buys bufferbloat rather than throughput.
    //
    // SIX listeners. The four test/admin ports (8080-8083), the diagnostics
    // page on 8084, and the provisioning portal on 80. `TcpEngine::listen()`
    // scans a fixed array and returns false when it is full, and every service
    // discards that return with `(void)port_.open()` - so a port too many on
    // a full table does not fail loudly, it simply never listens, and the only
    // symptom is a connection refused from one service that nothing in the
    // device's own reporting explains.
    static constexpr Kvasir::Net::TcpSizing tcp{.connections = 16,
                                                .listeners   = 6,
                                                // One half-open per connection: WiredNetTraits.
                                                .backlog           = 16,
                                                .rxBytes           = 32768,
                                                .txBytes           = 32768,
                                                .rxKeepPacketBytes = 512,
                                                .rxChunks          = 5,
                                                // 16, not 8: see the T1S board's sizing below.
                                                .oooBlocks = 16,
                                                // 72, not 64: a ring no longer grows into
                                                // the sixteen blocks promised to eight
                                                // connections (ArenaRing::lendableTo): 64
                                                // lend 44, 72 lend 52. Measured on the
                                                // board (release_log), one upload |
                                                // download beside three connections that
                                                // take nothing and leave the device's
                                                // answers unread, Mbit/s:
                                                //   before, 64    12.8 | 13.7
                                                //   64             0.03 |  2.8
                                                //   72            13.1 | 13.9
                                                // Beside two and none all three are alike
                                                // (23 | 24; 64 about 5 % less beside two),
                                                // beside four the downloads (2.8) too.
                                                .arenaBlocks                = 72,
                                                .arenaBlockBytes            = 2048,
                                                .arenaReservedBlocksPerConn = 1,
                                                // The two the wired board grew on
                                                // 2026-08-19 and this one did not.
                                                //
                                                // Without them the arena is
                                                // first-come: four connections whose
                                                // peer stops reading take every
                                                // block, and the next connection is
                                                // accepted, answers pings, and can
                                                // never queue a byte - `free_space()`
                                                // on a queue holding no block is
                                                // exactly what the arena has spare.
                                                // `net_scenarios.py -t
                                                // arena-starvation` reproduces it on
                                                // demand and FAILED here on
                                                // 2026-08-20: "a download got 0 B in
                                                // 3 s - the device sourced nothing".
                                                //
                                                // The floor is four blocks - two
                                                // rings each for one bulk connection
                                                // and the admin port - held back from
                                                // any queue that already holds
                                                // storage. The cap bounds reservation
                                                // at sixteen blocks instead of the
                                                // thirty-two that sixteen connections
                                                // would otherwise pin.
                                                //
                                                // MEASURED on this board, three runs
                                                // each side, nocopy, one variable:
                                                //   before  echo 9.78 11.25 10.68
                                                //           up   17.74 17.07 16.69
                                                //           down 21.85 21.90 21.30
                                                //   after   echo 11.12 10.00 10.92
                                                //           up   16.98 18.39 16.66
                                                //           down 21.61 21.73 21.50
                                                // Every one inside the other's spread:
                                                // free here too. And arena-starvation
                                                // went from "sourced nothing" to
                                                // "delivered 908 KiB, first byte after
                                                // 0.01 s, admin port still answering".
                                                .arenaReservingConnections = 8,
                                                .arenaFloorBlocks          = 4};

    // 36 ordinary slots plus 2 large ones. Only the large slots are sized for
    // a reassembled datagram; sizing every slot for that case cost 32 KiB.
    // 36, not 32 (2026-11-06, docs/TODO.md 000018): the demand is bounded at
    // ~30 (a UDP echo overload fills the 16-frame staging ring and the echo
    // socket's queue; 48 slots also peaked at 30, no allocation was refused,
    // throughput unchanged), and at 32 the limits suite's headroom check kept
    // landing on 32 of 32. Four more slots (1634 B each) is all the RAM budget
    // above takes without a raise.
    static constexpr Kvasir::Net::PacketSizing packets{.count = 36, .largeSlots = 2};

    // Sockets held at once: 3 for the demo services (echo/sink/source), one
    // each for the DHCPv4 and DHCPv6 clients, one for the mDNS responder
    // (which must listen continuously), and two for PTP - which must
    // listen continuously, so it cannot give them back. DNS and SNTP open a
    // socket only around an exchange and release it afterwards, so they need
    // one transiently rather than one each permanently.
    // Both radio roles live in one firmware and can be switched at runtime, so
    // the budget has to cover BOTH sets of services at once: the station-era
    // mDNS/PTP/DNS/SNTP sockets stay bound while the access point additionally
    // wants a DHCPv4 and a DHCPv6 server. At ten this overflowed by one and the
    // UDP test ports silently failed to open after a switch.
    // Split by what the port is for. Of the fourteen, most are request/response
    // services that hold one message at a time - both DHCP clients, both DHCP
    // servers in AP mode, mDNS, PTP event and general, and the DNS and SNTP
    // ephemerals - and only the three demo ports carry bulk traffic. A queued
    // datagram costs 48 bytes.
    //
    // The arena is deliberately NOT re-sized here the way the wired board's
    // is. The reservation cap measured free on the wire, but the radio's arena
    // sizing has its own measured history (see the table above) and there is
    // no radio on this bench to re-run it against. Apply the same change to
    // `Tcp` once there is.
    //
    // THIRTEEN service sockets, not twelve. The thirteenth is the captive
    // portal's DNS responder (src/services/CaptiveDns.hpp), which binds port 53
    // for as long as this board is an access point. It is a service socket by
    // the same rule as the rest: one small query in, one small answer out.
    //
    // Getting this number wrong is silent in a specific and expensive way,
    // which the wired board's copy of this comment records: whichever service
    // asks LAST simply never binds, reports itself running, and every packet
    // for it lands in `udp_dropped_no_socket`. On the radio that would most
    // likely be the DNS responder, and the symptom would be "the phone joins
    // the AP and the portal never pops up" - which looks like an HTTP problem.
    static constexpr Kvasir::Net::UdpSizing udp{.sockets          = 5,
                                                .rxDatagrams      = 16,
                                                .serviceSockets   = 13,
                                                .serviceDatagrams = 2};
    // Set explicitly, as the other two boards do. This one inherited the
    // library default (16 staging frames) without anyone having chosen it -
    // the one sizing knob left unconsidered on the link with the slowest
    // transmit (audit 2026-08-21). Sixteen is kept: the radio's TX credit
    // flow is what actually bounds the queue, and a deeper ring in front of
    // it adds standing latency the way the T1S comment describes. Named so
    // a change is a decision rather than a default. Measured against 12
    // (2026-11-06, docs/TODO.md 000018): 12 lowers the packet pool's peak by 4
    // and costs ~1 % on the UDP modes the board paces itself, TCP unchanged.
    // The last 4 of the 16 stay free for what cannot wait: TCP's new data waits in its connection's queue instead of
    // being refused at a full ring. On since 2026-12-22 (dominic), measured that day (scenarios and mixed load, two
    // placements, three runs each): 5 frames refused instead of 289, down -2 %, up +6 %, both inside the runs' spread.
    // Two lookups of a `.local` name at once (Mdns.hpp's MdnsQuerier, ~330 B a slot): the admin port's `services
    // mdns` starts each in a slot of its own and never cancels one still out (ServicesCommand.hpp).
    static constexpr Kvasir::Net::ServiceSizing services{.mdnsQueries      = 2,
                                                         .txStagingFrames  = 16,
                                                         .txStagingReserve = 4};

    // On for the same reason as the wired board: it is a development board on
    // a bench, and the radio's recovery paths (TX credit stall -> restart and
    // rejoin) are otherwise never executed - they had never run on hardware
    // at all until the fault suite could arm them. The wired and T1S traits
    // both had this; the radio was the one build where fault injection
    // mattered most and the one where it was silently absent. Must be false
    // in anything deployed - the admin port that arms it is bounded by an
    // address check and an optional clear-text token, nothing more.
    static constexpr bool faultInjection = true;
    // The admin port (8083, main.cpp): off in the library's defaults, on here - the suites ask this board
    // everything through it. Bounded by WIZNET_ADMIN_ALLOW and WIZNET_ADMIN_TOKEN (CMakeLists.txt,
    // AdminAccess.hpp); 50 sessions a second rather than the library's 10, because a suite asks in bursts.
    static constexpr bool                                    adminServer = true;
    static constexpr Kvasir::Net::Rate<std::chrono::seconds> adminSessionRate{.count = 50};
};

// Note: WiFi credentials are NOT part of this config - the application
// provides them programmatically via eth.connect(ssid, passphrase).
struct NetCfg {
    using Traits = WifiNetTraits;

    // Which radio roles are compiled in. Both by default; set one to false and
    // its bring-up states, credentials and configuration API are removed from
    // the image entirely rather than merely never called. A disabled role's
    // connect()/start_ap() still exist and return `role_disabled`, so nothing
    // outside this file has to change.
    //
    //   {.access_point = false}   // station only  - a sensor that joins a network
    //   {.station      = false}   // AP only       - a device that IS the network
    static constexpr Kvasir::CYW43::Roles wifiRoles{};

    // fallback only - normally the MAC comes from the chip's OTP
    static constexpr MacAddress mac = "de:ad:be:ef:00:02"_mac;

    static constexpr std::string_view hostname = "rp2350-cyw43";

    static constexpr DhcpIpConfig ipConfig{};   // DHCPv4
    static constexpr bool         enableDhcpv6 = true;

    // The pool the `dhcpd` admin command would hand out from. It matches the AP
    // pool in main.cpp because that is the subnet this board owns when it is
    // the network - but dhcpServerControl is false here, so nothing can start
    // them except becoming an access point. On a radio, `dhcpd` would be a way
    // for anyone in range to run a DHCP server on somebody else's WiFi.
    static constexpr auto dhcpdConfig() {
        return AddressServerConfig{.poolBase   = "192.168.42.100"_ip,
                                   .poolSize   = 8,
                                   .v6PoolBase = Kvasir::Net::Ipv6Address{"fd6b:7076:6e64::100"},
                                   .v6PoolSize = 8,
                                   .v6Prefix   = Kvasir::Net::Ipv6Address{"fd6b:7076:6e64::"}};
    }
};

// The transport is any bus with the CYW43 driver's two calls (write, transceive). Here: the
// PIO-based half-duplex SPI (the Pico 2 W wifi pins cannot reach the SPI peripheral); on a
// board with proper SPI wiring a queued master through Kvasir::CYW43::QueuedSpi.
using WifiSpi = Kvasir::CYW43::PioSpi<Clock, HW::WifiSpiConfig>;

// The PIO bus is polled inside each transfer: nothing to do once a service-loop turn.
inline void turnEthBus() {}

using Eth = Cyw43Raw<Clock,
                     WifiSpi,
                     HW::Pin::wl_cs,     // chip select (manual)
                     HW::Pin::wl_on,     // WL_REG_ON power
                     HW::Pin::wl_data,   // host-wake IRQ (shared DATA pin)
                     NetCfg>;

// The board LED is WL_GPIO0 on the wifi chip.
inline void netLed(Eth& eth,
                   bool on) {
    eth.led(on);
}

// VBUS/VSYS sensing sits on wifi-chip GPIOs on the Pico 2 W - not wired up here.
inline constexpr bool hasVsysSense = false;
inline constexpr bool hasVbusSense = false;

inline bool readVbus() { return false; }

using Startup = Kvasir::Startup::Startup<HW::ClockSettings,
                                         Clock,
                                         HW::ComBackend,
                                         Runtime,
                                         HW::PinConfig,
                                         Trng,   // Entropy.hpp keys the stack from it
                                         Dma,
                                         WifiSpi,
                                         Adc,
                                         Eth,   // for its pin claims: CS, WL_REG_ON, host wake
    #ifdef WIZNET_IRQ_LOAD
                                         HW::IrqLoadLever::Core0Startup,
    #endif
                                         NetHealthChecks>;   // the watchdog's checks

#else

// ---- A wired controller on SPI0 with the software TCP/IP stack ------------
//
// Either the W5500 in MACRAW mode on a Pico, or the LAN8651 10BASE-T1S
// MAC-PHY on a Pico 2 W. The DMA layout and the SPI peripheral are the same
// for both; the pin group, the bus parameters, the driver and what the
// carrier board can sense are not - see HWConfig.hpp, which now keeps one
// block per board rather than one shared one.

    #ifdef USE_DUAL_CORE

// Two DMA instances, because the controller is shared but its interrupt lines are not:
// each core enables one line in its own NVIC, and the completion callbacks of a channel
// then run on the core that started the transfer. Dma1 (channels 0 and 1, DMA_IRQ_1)
// belongs to the SPI and so to core 1; Dma0 (channel 2, DMA_IRQ_0) to the ADC on core 0.
// Both instances release the controller's reset; the second one finds it already clear.
struct Dma0Config {
    static constexpr auto channels          = Kvasir::DMA::Channels<Kvasir::DMA::DMAChannel::ch2>{};
    static constexpr auto interruptInstance = 0;
    static constexpr auto callbackFunctionSize = 4;
};

struct Dma1Config {
    static constexpr auto channels
      = Kvasir::DMA::Channels<Kvasir::DMA::DMAChannel::ch0, Kvasir::DMA::DMAChannel::ch1>{};
    static constexpr auto interruptInstance    = 1;
    static constexpr auto callbackFunctionSize = 4;
};

using Dma0 = Kvasir::DMA::DmaBase<Dma0Config>;
using Dma1 = Kvasir::DMA::DmaBase<Dma1Config>;
using Dma  = Dma1;   // the SPI's

struct SpiEthDMAConfig {
    static constexpr auto channelA = Dma1::Channel::ch0;   // TX
    static constexpr auto channelB = Dma1::Channel::ch1;   // RX
    static constexpr auto priority = Dma1::Priority::high;
};

// The queued master (one request in flight, an 8-byte callback: the driver's pointer and generation); main's
// service loops call Spi::turn() (its timeouts).
// The W5500 on the PIO master (HWConfig.hpp, EthPioSpiConfig).
using Spi = Kvasir::SPI::PioSpiQueued<HW::EthPioSpiConfig,
                                      Clock,
                                      Dma1,
                                      Kvasir::SPI::QueuedDma<Dma1,
                                                             SpiEthDMAConfig::channelA,
                                                             SpiEthDMAConfig::channelB,
                                                             SpiEthDMAConfig::priority>,
                                      2,
                                      8>;

using Adc
  = Kvasir::ADC::ADCDmaBehavior<HW::AdcConfig, Dma0, Dma0::Channel::ch2, Dma0::Priority::low, 1000>;

    #else

struct DmaConfig {
    // ch0: SPI TX, ch1: SPI RX, ch2: ADC
    static constexpr auto numberOfChannels     = 3;
    static constexpr auto callbackFunctionSize = 4;
};

using Dma = Kvasir::DMA::DmaBase<DmaConfig>;

struct SpiEthDMAConfig {
    static constexpr auto channelA = Dma::Channel::ch0;   // TX
    static constexpr auto channelB = Dma::Channel::ch1;   // RX
    static constexpr auto priority = Dma::Priority::high;
};

    // The queued master (one request in flight, an 8-byte callback: the driver's pointer and generation); main's
    // service loops call Spi::turn() (its timeouts).
        #ifdef USE_LAN8650
using Spi = Kvasir::SPI::SPIQueued<
  HW::SpiLan8650Config,
  Clock,
  Dma,
  Kvasir::SPI::
    QueuedDma<Dma, SpiEthDMAConfig::channelA, SpiEthDMAConfig::channelB, SpiEthDMAConfig::priority>,
  2,
  8>;
        #elifdef USE_CH390
            #ifdef USE_CH390_PIO_SPI
// The CH390 on the PIO master (HWConfig.hpp, Ch390PioSpiConfig), the default; WIZNET_CH390_PL022_SPI picks SPI0.
using Spi = Kvasir::SPI::PioSpiQueued<
  HW::Ch390PioSpiConfig,
  Clock,
  Dma,
  Kvasir::SPI::
    QueuedDma<Dma, SpiEthDMAConfig::channelA, SpiEthDMAConfig::channelB, SpiEthDMAConfig::priority>,
  2,
  8>;
static_assert(Spi::rateHz == HW::Ch390PioSpiConfig::baudRate);
static_assert(Spi::sampleLag == 7,
              "the round trip of HWConfig.hpp: MISO sampled 28 ns after the falling edge");
            #else
// The CH390 on the PL022 (SPI0; HWConfig.hpp, SpiCh390Config).
using Spi = Kvasir::SPI::SPIQueued<
  HW::SpiCh390Config,
  Clock,
  Dma,
  Kvasir::SPI::
    QueuedDma<Dma, SpiEthDMAConfig::channelA, SpiEthDMAConfig::channelB, SpiEthDMAConfig::priority>,
  2,
  8>;
            #endif
        #else
// The W5500 on the PIO master (HWConfig.hpp, EthPioSpiConfig).
using Spi = Kvasir::SPI::PioSpiQueued<
  HW::EthPioSpiConfig,
  Clock,
  Dma,
  Kvasir::SPI::
    QueuedDma<Dma, SpiEthDMAConfig::channelA, SpiEthDMAConfig::channelB, SpiEthDMAConfig::priority>,
  2,
  8>;
        #endif

using Adc
  = Kvasir::ADC::ADCDmaBehavior<HW::AdcConfig, Dma, Dma::Channel::ch2, Dma::Priority::low, 1000>;

    #endif

// Once a service-loop turn: the queued SPI master's timeouts (a lost completion becomes a failed request the driver
// recovers).
inline void turnEthBus() { Spi::turn(); }

    #ifdef USE_LAN8650

// ---- LAN8651 10BASE-T1S -----------------------------------------------------
//
// The same application and the same software stack as the W5500 build, on a
// tenth of the bandwidth and a shared medium.
//
// Verified on hardware 2026-08-26, driver and sizing both. The windows below
// are now MEASURED; the rest of this struct is still derived.
struct T1sNetTraits : Kvasir::Net::BaseNetTraits {
    // The same windows as the wired board, and the reasoning that said
    // otherwise was WRONG. It is kept here because it is a good wrong answer
    // and the failure it caused is not obvious.
    //
    // The argument was: at 10 Mbit/s a 5 ms round trip holds about 6 KB in
    // flight ACROSS THE WHOLE SEGMENT - it is a segment, not a link - so the
    // wired board's 16 KiB receive window on each of twenty connections offers
    // three hundred kilobytes against a six-kilobyte pipe. From that, 4 KiB
    // receive and 2 KiB transmit. Every step of that is true about
    // BANDWIDTH-DELAY and it still produced a link that ran at a tenth of the
    // medium, because a TCP window is not only a bandwidth-delay budget: it is
    // also what keeps the ACK clock running.
    //
    // MEASURED, three runs each, one constant changed at a time (2026-08-26,
    // 15.625 MHz bus, nocopy, against a 10 Mbit/s half-duplex segment whose
    // UDP ceiling is 7.5 Mbit/s):
    //
    //   rx / tx        upload            download
    //   4096 / 2048    0.63 Mbit/s       2.67 Mbit/s     <- the derived sizing
    //   4096 / 8192    0.63              6.69
    //   8192 / 8192    3.53              6.70
    //  16384 / 8192    5.92 6.02 6.11    6.47 6.72 6.72
    //  16384 / 16384   (2026-08-28, PLCA zero-loss segment, so not directly
    //                  comparable to the CSMA rows above)
    //                  6.1-6.4           7.75 7.76 7.81  <- was 6.99 at tx 8192
    //
    // WHY tx 8192 STILL CAPPED DOWNLOAD ON A LOSSLESS SEGMENT. Once PLCA
    // removed collision loss the download rate froze at 6.99 +/- 0.005 -
    // 8192 bytes in flight against a ~9 ms self-inflicted round trip (most of
    // the "flight" is our own staging ring and the chip buffer, measured on a
    // wire capture as window-refill gaps between frames). 8192/9.3ms is the
    // 879 KiB/s that was observed; doubling tx bought +11 %.
    //
    // WHY tx 2048 HALVED DOWNLOAD. It is below two MSS. The ring holds one
    // full segment plus a ~600 byte remainder, that remainder is a partial
    // segment with data in flight, and Nagle rightly holds it - so the
    // connection shipped one segment per round trip and averaged 1018 bytes
    // per segment against an MSS of 1448. At 8192 the average is 1443 and
    // `tcp_nagle_held` falls from 19371 to 4162 over ten seconds.
    //
    // WHY rx 4096 COST TEN TIMES MORE. At 4096 the host could hold 2 x 1448
    // unacked with 1200 bytes left - less than a segment - so it stopped. The
    // delayed-ACK rule of that time counted payload alone: 2896 bytes stayed
    // below 2 x 1460, so the ACK waited out the 40 ms timer. The stack counts
    // the timestamp option too now and acknowledges the second segment at
    // once, so that timer no longer costs this; what a small window still
    // costs is the pause of a round trip after every two segments, not
    // measured since. The host's own TCP_INFO said it exactly then:
    // `rwnd_limited 98.1%`, `snd_wnd:4096`, and an RTT of 43.5 ms against a
    // minimum of 1.24. 4096 bytes per 43.5 ms is 0.75 Mbit/s, which is the
    // number that was measured.
    //
    // These are CAPS on rings drawn from the arena, not allocations, so this
    // cost no RAM at all - `net buffers` reports the same 119 KiB. What it did
    // cost is arena occupancy: at 16 KiB/8 KiB a single bulk stream peaked at
    // 24 of the 32 blocks (it was 5), and at 16/16 the battery peaks at 31 of
    // 32 - the reservation caps and the four-block floor are what keep that
    // survivable, and `arena-starvation` + `pool-saturation` were re-run and
    // pass (2026-08-28). That pair is the gate for ANY change here.
    //
    // THE WINDOW MUST FIT THE CHIP'S RECEIVE BUFFER, as on the W5500 and the
    // CH390 (dominic, 2026-12-17: assert + linkRxBytes, then a board
    // throughput check). The LAN8650 keeps what the peers send in 48 buffers
    // of 64 bytes of its 8 kB SRAM (DS60001734F 4.6.2.1, 11.1.8; the count
    // read on the part, plans/net_test_strategy/BOARD_RUNS.md wave E Run 0,
    // 2026-12-19: the loop held by `stall`, a burst counted): two full frames
    // (Lan8650Registers.hpp), one when anything else came with them, and what
    // does not fit is dropped there (STATUS0.RXBOE, drv.data_path). Tc6Raw
    // asserts it. Shared by all connections; a connection alone is offered
    // the two. It replaced 3 frames (taken from the data sheet's 5120-byte
    // bound) and before that a 16384-byte window; the throughput check is
    // plans/net_test_strategy (TC6 window, wave E).
    static constexpr std::size_t segmentPayload = 1448;   // MSS 1460 less the timestamp option
    static_assert(Kvasir::Tc6::Lan8650::receiveBufferFrames(1514,
                                                            64)
                  == 2);
    static constexpr Kvasir::Net::TcpSizing tcp{
      .connections = 20,
      // FIVE: 8080-8083 plus the diagnostics page on 8084. A listener table
      // that is one short does not fail loudly - see the note in
      // WifiNetTraits, which is where that trap is written down.
      .listeners         = 5,
      .backlog           = 20,   // one half-open per connection: WiredNetTraits
      .rxBytes           = 16384,
      .txBytes           = 16384,
      .rxKeepPacketBytes = 512,
      .rxChunks          = 5,
      // 16, not 8 (2026-12-04, dominic): the board-sized host node against the Linux kernel, load cell, same 32-frame
      // pool - 8 / 16 / 24 blocks: 381 / 230 / 230 retransmission timeouts, 484 / 133 / 94 segments dropped out of
      // order, ~7.5 / ~6 / ~6 s (plans/net_test_strategy). Shared by all connections; 8 entries more.
      .oooBlocks = 16,
      // Same block COUNT and reservation cap as the wired board - the same
      // twenty connections, and 32 blocks only cover their reservations
      // because the cap bounds those at sixteen (20 x 2 rings uncapped would
      // need 40) - at half the block size, because the windows above are a
      // quarter the size.
      //
      // 44 since the arena keeps what it promised to eight connections (kvasir_devices docs/Net/Buffers.md): sixteen
      // promised, four of floor, 24 to lend where 32 leaves 12. A block here is less than a segment: an upload that
      // finds only the one it was promised moves about one every 210 ms. Measured on the board, an upload beside
      // two | four connections that send and read no answer: 4.42 | 0.00 Mbit/s before, 4.37 | 0.04 with 32 blocks,
      // 7.34 | 4.34 with 44. Beside five and more it was 0.04 with 44 as well: therefore two blocks promised to receive
      // with, a whole segment, and 52 blocks, so that 24 stay to lend. Beside five | six | seven 4.4 | 4.4 | 3.9, and
      // eight downloads at once move as before. 20 KiB of RAM for both.
      .arenaBlocks                  = 52,
      .arenaBlockBytes              = 1024,
      .arenaReservedBlocksPerConn   = 1,
      .arenaReservedRxBlocksPerConn = 2,
      .arenaReservingConnections    = 8,
      // Same four blocks held back as the wired board, for the same reason: one
      // greedy peer must not be able to own every block and leave the next
      // connection unable to queue its first byte. Four is two rings each for
      // one bulk connection and the admin port.
      .arenaFloorBlocks = 4,
      // The chip's receive buffer, shared as the window note above says.
      .linkRxBytes = Kvasir::Tc6::Lan8650::receiveBufferFrames(1514, 64) * segmentPayload,
      .linkRxFills = Kvasir::Tc6::Lan8650::receiveBufferFills};
    // On for the same reason as the wired board: it is a development board on
    // a bench, and the recovery paths are otherwise never executed. Must be
    // false in anything deployed - the admin port that arms it is bounded by
    // an address check and an optional clear-text token, nothing more.
    static constexpr bool faultInjection = true;
    // The admin port (8083, main.cpp): off in the library's defaults, on here - the suites ask this board
    // everything through it. Bounded by WIZNET_ADMIN_ALLOW and WIZNET_ADMIN_TOKEN (CMakeLists.txt,
    // AdminAccess.hpp); 50 sessions a second rather than the library's 10, because a suite asks in bursts.
    static constexpr bool                                    adminServer = true;
    static constexpr Kvasir::Net::Rate<std::chrono::seconds> adminSessionRate{.count = 50};
    // A build-time ceiling on what these traits may cost. footprint() - the
    // same arithmetic Node logs at boot - must stay under it, so a config
    // that quietly grows becomes a BUILD error naming the number instead of
    // a boot-log line one flash too late. A RATCHET like the coverage
    // threshold: raise it deliberately, with the growth in hand, never to
    // turn a red build green. Measured 123112 B on 2026-08-28; 124904 B on
    // 2026-11-26 with the tail loss probe on (+640 B: 32 B on each of the 20
    // connections); 20 KiB more with the arena's twenty blocks more (above).
    static constexpr std::size_t ramBudget = 152 * 1024;

    // A mechanism the library leaves off by default, on for this board
    // (dominic, 2026-11-26). The tail loss probe with loss detection by time
    // (RFC 8985): a lost LAST segment is sent again after about two round
    // trips instead of waiting out the retransmission timer - with two or
    // three segments in flight that is every loss. What it costs here:
    // docs/TODO.md 000021.
    static constexpr Kvasir::Net::TcpFeatures features{.lossProbe = true};
    // Same bargain, same warning, and it is a real one here. A 10BASE-T1S
    // segment is a multidrop bus in a vehicle or a building, which is the last
    // place to let an unauthenticated admin port hand out addresses, routers
    // and DNS servers. MUST be false in anything deployed.
    //
    // True on this bench because `DhcpServer` and `Dhcpv6Server` have the
    // worst bug history in the stack and `dhcpd` is the only way either has
    // ever run on real hardware - the first wired run found four defects,
    // including an unauthenticated RELEASE. `scripts/net_dhcp_server.py` stops
    // and starts the server itself, so it is not left running between tests.
    static constexpr bool                      dhcpServerControl = true;
    static constexpr Kvasir::Net::PacketSizing packets{.count = 32, .largeSlots = 2};
    // The same bulk/service split as the other two boards. This one never
    // adopted it: twelve bulk sockets at sixteen datagrams each was 9 KB of
    // queue slots on the board with the least headroom, for ports that hold
    // one small request at a time (audit 2026-08-21, traits review).
    static constexpr Kvasir::Net::UdpSizing udp{.sockets          = 4,
                                                .rxDatagrams      = 16,
                                                .serviceSockets   = 10,
                                                .serviceDatagrams = 2};
    // A shallower staging ring than the wired board's 24. A deep queue in
    // front of a slow wire buys nothing but latency: at 10 Mbit/s twenty-four
    // full frames take 29 ms to drain, which is several round trips of
    // standing queue for TCP to mistake for a long path.
    // Two lookups of a `.local` name at once (Mdns.hpp's MdnsQuerier, ~330 B a slot): the admin port's `services
    // mdns` starts each in a slot of its own and never cancels one still out (ServicesCommand.hpp).
    static constexpr Kvasir::Net::ServiceSizing services{.mdnsQueries = 2, .txStagingFrames = 12};
};

struct NetCfg {
    using Traits = T1sNetTraits;

    static constexpr MacAddress mac = "de:ad:be:ef:00:03"_mac;

    static constexpr std::string_view hostname = "rp2350-t1s";

    // The MAC-PHY's SPI clock ceiling: the bus's own (measured) rate, HWConfig.hpp.
    static constexpr auto spiCeiling = Kvasir::Units::hertz(HW::SpiLan8650Config::baudRate);

    static constexpr DhcpIpConfig ipConfig{};   // DHCPv4
    static constexpr bool         enableDhcpv6 = true;

    // The pool the `dhcpd` command serves from. Enabled by
    // `T1sNetTraits::dhcpServerControl` - which lives in the TRAITS, not here;
    // putting it in this struct compiles perfectly and does nothing at all,
    // because `ResolvedTraits` reads it from `Traits_`. That mistake cost a
    // flash cycle and reported `dhcpd not compiled in` from a build that
    // looked correct.
    //
    // THE POOL IS DELIBERATELY ON ANOTHER SUBNET. 10.0.0.x, not the segment's
    // 10.43.0.x, because this bench's host serves DHCP on that segment
    // (NetworkManager `t1s-lab`, 10.43.0.1) and two servers offering the same
    // subnet would fight over real leases. The suite drives its own client
    // over AF_PACKET and checks the offer against whatever pool the device
    // reports, so nothing here needs to be routable.
    static constexpr auto dhcpdConfig() {
        return AddressServerConfig{.poolBase   = "10.0.0.100"_ip,
                                   .poolSize   = 8,
                                   .v6PoolBase = Kvasir::Net::Ipv6Address{"fd10::100"},
                                   .v6PoolSize = 8,
                                   .v6Prefix   = Kvasir::Net::Ipv6Address{"fd10::"}};
    }

    // How this node sits on the segment: PLCA, node 2 of 3, since 2026-08-29.
    //
    // The bench is two EVB-LAN8670-USB sticks (PLCA nodes 0 and 1, held by
    // `t1s_lab.sh plca-hold 3`, which `t1s_lab.sh up` and `devcheck.sh` arm)
    // and this board. It was CSMA/CD before, deliberately - PLCA only works if
    // every node agrees on the count and holds a distinct identifier - and it
    // changed for a measured reason: LAN8650/1 erratum s4. Under CSMA/CD the
    // MAC drops a frame after 16 collisions and then may stop transmitting
    // altogether (7-20 halts per 40 contended cycles on this bench, none in
    // 40 under PLCA; docs/GCC_BUILD.md §13). The driver now detects the halt
    // in 250 ms, but a segment where it cannot happen is the errata sheet's
    // own remedy - and the same measurement found TCP with zero retransmits
    // and the echo round trip 3x faster under PLCA (docs/T1S_LAB.md).
    //
    // Identifier 0 is the coordinator and sends the beacon; exactly one node
    // on the segment may be it - here that is stick 0. On any other segment
    // edit these three numbers, or switch at runtime without a reflash:
    // `link plca on <id> <count>` / `link plca off` on the admin port.
    static constexpr Kvasir::Tc6::LinkOptions tc6Link{
      .plca = {.enable = true, .nodeIdentifier = 2, .nodeCount = 3}
    };
};

// One driver timing turned from a measurement, and only after its partner in
// T1sNetTraits: `chunkBudget` is how long one poll() may stay on the bus
// exchanging chunks before the rest of the main loop runs. The default 2 ms
// buys ~29 data chunks and then pays a full service pass (~0.5 ms) of wire
// drain; with the 16 KiB transmit window above there is enough staged backlog
// for a longer stay to be pure win.
//
// MEASURED (2026-08-28, PLCA id2/count3 zero-loss segment, three runs each,
// one variable at a time - the full grid is in docs/T1S_LAB.md):
//
//   tx window / chunkBudget / backpressurePoll   download Mbit/s
//    8 KiB      2 ms          50 us              6.99 6.99 6.99
//    8 KiB      6 ms          10 us              7.03 7.03 7.04
//   16 KiB      2 ms          50 us              7.07 7.07 7.07
//   16 KiB      2 ms          10 us              7.11 7.11 7.16
//   16 KiB      6 ms          50 us              7.76 7.77 7.81   <- this
//   16 KiB     10 ms          50 us              7.74 7.74 7.79
//
// Read the shape, not one row: EACH knob alone is worth ~1 %, the PAIR is
// worth 11 %. Two constraints bound the same rate, so relieving either one
// alone moves nothing - which is how both were first measured as "no effect"
// and nearly discarded. 10 ms is flat against 6, so 6 stands: past it the
// limiter is elsewhere (the ~70 us/chunk exchange cost against the wire's
// ~52 - see the batching row of the Tier 2 table in docs/T1S_LAB.md).
// `backpressurePoll` at 10 us was worth ~1 % everywhere and stays default.
//
// The latency this buys download with: during a bulk transfer the main loop
// (every service, the admin port, PTP) can stall up to 6 ms per pass rather
// than 2. Idle traffic never fills the budget, so idle latency is untouched.
//
// Measured again on 2026-12-26 with the driver's batches: 2 ms carries eight downloads 2 % faster and one stream and
// uploads alone the same - and an upload beside connections that send now and then a fifth to a third slower (beside
// four of 100 octets every 50 ms 5.7 instead of 7.2 Mbit/s, beside eight of 1448 octets 3.9 instead of 6.0). 6 stands.
struct T1sDriverTraits : Kvasir::Tc6::DefaultTraits {
    static constexpr Kvasir::Tc6::Timing timings{.chunkBudget{std::chrono::milliseconds{6}}};
};

using Eth
  = Kvasir::Tc6::Lan8650Raw<Clock, Spi, HW::Pin::eth_cs, HW::Pin::eth_rst, NetCfg, T1sDriverTraits>;

    #elifdef USE_CH390

// ---- CH390 10/100 Ethernet ---------------------------------------------------
//
// The same application and the same software stack as the W5500 build, on a
// second wired controller. The physics are the W5500's - a 100 Mbit/s wire
// that fills the chip's receive memory far faster than SPI drains it - so the
// sizing is `WiredNetTraits`'s, whose comments carry the measurements and the
// reasons; what differs is said here. Every number below that is not a
// consequence of the chip's memory is the wired board's; the board has run the
// whole battery on them (docs/TODO.md 000019: 22-24 Mbit/s up, 20-22 down,
// which is this board's 31.25 MHz SPI bus and not the sizing).
struct Ch390NetTraits : Kvasir::Net::BaseNetTraits {
    // A ratchet, as on the wired board (see WiredNetTraits). Measured
    // 157240 B on 2026-11-15 (the wired board's traits: 157160 B); 159032 B on
    // 2026-11-26 with the tail loss probe on (+640 B); 16 KiB more with the
    // arena's eight blocks more, as there.
    static constexpr std::size_t ramBudget = 176 * 1024;

    // A mechanism the library leaves off by default, on for this board
    // (dominic, 2026-11-26). The tail loss probe with loss detection by time
    // (RFC 8985): a lost LAST segment is sent again after about two round
    // trips instead of waiting out the retransmission timer - with two or
    // three segments in flight that is every loss. What it costs here:
    // docs/TODO.md 000021.
    static constexpr Kvasir::Net::TcpFeatures features{.lossProbe = true};

    // THE RECEIVE WINDOW MUST FIT THE CHIP'S RECEIVE RING, as on the W5500
    // (see WiredNetTraits): what the peer may have in flight waits in the
    // chip until the driver reads it, and what does not fit is dropped by the
    // chip, seen only as out-of-order segments. The CH390's ring is 13312
    // bytes and a full frame costs 1522 of them (4 bytes of record header,
    // 1514 of frame, 4 of check sequence): eight frames, with 1136 bytes to
    // spare for ARP and ACKs.
    static constexpr std::size_t segmentPayload = 1448;   // MSS 1460 less the timestamp option
    static constexpr Kvasir::Net::TcpSizing tcp{
      .connections = 20,
      .listeners   = 5,
      .backlog     = 20,   // one half-open per connection: WiredNetTraits
      .rxBytes = Kvasir::Ch390::receiveRingBytes / Kvasir::Ch390::fullFrameInRing * segmentPayload,
      .txBytes = 16384,
      .rxKeepPacketBytes = 512,
      .rxChunks          = 5,
      // 16, not 8 (2026-12-04, dominic): the board-sized host node against the Linux kernel, load cell, same 32-frame
      // pool - 8 / 16 / 24 blocks: 381 / 230 / 230 retransmission timeouts, 484 / 133 / 94 segments dropped out of
      // order, ~7.5 / ~6 / ~6 s (plans/net_test_strategy). Shared by all connections; 8 entries more.
      .oooBlocks       = 16,
      .arenaBlocks     = 40,   // sixteen promised, four of floor, twenty to lend: WiredNetTraits
      .arenaBlockBytes = 2048,
      .arenaReservedBlocksPerConn = 1,
      .arenaReservingConnections  = 8,
      .arenaFloorBlocks           = 4,
      // One ring for all connections, as on the W5500 (WiredNetTraits): shared, the parts add up to it.
      .linkRxBytes
      = Kvasir::Ch390::receiveRingBytes / Kvasir::Ch390::fullFrameInRing * segmentPayload,
      // Eight receivers keep a frame each. Taking turns, eight echo connections moved 13 % less (14.9 instead of 17.1
      // Mbit/s: every window opening was a segment of its own), and without the turns nobody stood still on this chip
      // for longer than one timeout (8 + 2 uploads, also without pause frames).
      .linkRxTurnsWhenFull = false};
    static_assert(Kvasir::Ch390::receiveRingBytes / Kvasir::Ch390::fullFrameInRing == 8);
    // A development board on an isolated bench network, as the wired one:
    // fault injection and the DHCP servers' control are on for the suites and
    // must be off in anything deployed (see WiredNetTraits).
    static constexpr bool faultInjection    = true;
    static constexpr bool dhcpServerControl = true;
    // The admin port (8083, main.cpp): off in the library's defaults, on here - the suites ask this board
    // everything through it. Bounded by WIZNET_ADMIN_ALLOW and WIZNET_ADMIN_TOKEN (CMakeLists.txt,
    // AdminAccess.hpp); 50 sessions a second rather than the library's 10, because a suite asks in bursts.
    static constexpr bool                                    adminServer = true;
    static constexpr Kvasir::Net::Rate<std::chrono::seconds> adminSessionRate{.count = 50};
    static constexpr Kvasir::Net::PacketSizing               packets{.count = 32, .largeSlots = 2};
    static constexpr Kvasir::Net::UdpSizing                  udp{.sockets          = 6,
                                                                 .rxDatagrams      = 16,
                                                                 .serviceSockets   = 12,
                                                                 .serviceDatagrams = 2};
    // The wired board's depth. The T1S board halved it for latency on a slow
    // wire; here the wire is fast and the bus is the slow part, so which of
    // the two this link resembles is for `drv.stage_drops` and the echo round
    // trip to say.
    // Two lookups of a `.local` name at once (Mdns.hpp's MdnsQuerier, ~330 B a slot): the admin port's `services
    // mdns` starts each in a slot of its own and never cancels one still out (ServicesCommand.hpp).
    static constexpr Kvasir::Net::ServiceSizing services{.mdnsQueries = 2, .txStagingFrames = 24};
};

struct NetCfg {
    using Traits = Ch390NetTraits;

    static constexpr MacAddress mac = "de:ad:be:ef:00:04"_mac;

    static constexpr std::string_view hostname = "rp2350-ch390";

        // The bus's own rate (HWConfig.hpp); the chip itself takes 72 MHz.
        #ifdef USE_CH390_PIO_SPI
    static constexpr auto spiCeiling = Kvasir::Units::hertz(HW::Ch390PioSpiConfig::baudRate);
        #else
    static constexpr auto spiCeiling = Kvasir::Units::hertz(HW::SpiCh390Config::baudRate);
        #endif

    static constexpr DhcpIpConfig ipConfig{};   // DHCPv4
    static constexpr bool         enableDhcpv6 = true;

    // The pool the `dhcpd` admin command hands out from: the wired board's
    // shape, for its reason, on this board's own test network. The host
    // serves 10.45.0.10-254 there (`ch390-lab`, scripts/wired_lab.sh), so
    // 10.45.0.2-9 sits below it and the two pools cannot overlap. Not the
    // wired board's 10.42.0.2-9: that subnet is the host's OTHER lab port,
    // so an address from it is one this link cannot reach.
    static constexpr auto dhcpdConfig() {
        return AddressServerConfig{.poolBase   = "10.45.0.2"_ip,
                                   .poolSize   = 8,
                                   .v6PoolBase = Kvasir::Net::Ipv6Address{"fd45:0:0:1::100"},
                                   .v6PoolSize = 8,
                                   .v6Prefix   = Kvasir::Net::Ipv6Address{"fd45:0:0:1::"}};
    }
};

// No reset and no interrupt pin: the module routes neither (HWConfig.hpp).
using Eth = Kvasir::Ch390::Ch390Raw<Clock, Spi, HW::Pin::eth_cs, NetCfg>;

    #else

        // The wired board's stack sizing: a file of its own, shared with the Linux build
        // of the application (host/).
        #include "NetTraitsWired.hpp"

// W5500 in MACRAW mode (socket 0) with the software TCP/IP stack. DHCP for the
// address; CS/RST are the manually driven GPIO17/GPIO20.
struct NetCfg {
    using Traits = WiredNetTraits;

    static constexpr MacAddress mac = "de:ad:be:ef:00:01"_mac;

    static constexpr std::string_view hostname = "rp2350-wiznet";

    // The W5500's own SPI ceiling (datasheet 1.1.0, 5.5.4: 80 MHz); the PIO master runs its one rate, clk_sys / 4.
    static constexpr auto spiCeiling = Kvasir::Units::hertz(80'000'000);

    static constexpr DhcpIpConfig ipConfig{};   // DHCPv4
    static constexpr bool         enableDhcpv6 = true;

    // The pool the `dhcpd` admin command hands out from, so the DHCPv4/DHCPv6
    // servers can be tested over a wire instead of only from an access point.
    //
    // 10.42.0.2-9 is chosen to sit BELOW the host's own dnsmasq range on the
    // isolated test network (10.42.0.10-254). Two DHCP servers on one link is
    // legal and the client picks whichever answers - but if the pools overlap,
    // the two can hand the same address to different hosts, and the resulting
    // duplicate-address fault looks nothing like a DHCP bug. Keep this
    // disjoint from whatever else serves the link.
    static constexpr auto dhcpdConfig() {
        return AddressServerConfig{.poolBase   = "10.42.0.2"_ip,
                                   .poolSize   = 8,
                                   .v6PoolBase = Kvasir::Net::Ipv6Address{"fd42:0:0:1::100"},
                                   .v6PoolSize = 8,
                                   .v6Prefix   = Kvasir::Net::Ipv6Address{"fd42:0:0:1::"}};
    }
};

// eth_int is the chip's INTn line. Passing it lets the driver wait for transmit
// completion on a GPIO instead of polling Sn_IR over SPI for the whole of a
// frame's wire time. Drop the last argument to go back to pure SPI polling.
using Eth = W5500Raw<Clock, Spi, HW::Pin::eth_cs, HW::Pin::eth_rst, NetCfg>;

    #endif

    #if defined(USE_LAN8650) || defined(USE_CH390)

// The T1S board (and the CH390, which is on the same carrier) is a Pico 2 W, so the one LED is WL_GPIO0 on a radio this
// image never powers up, and VBUS/VSYS sensing sits on radio GPIOs. All three
// are absent rather than merely unused: `StatusLed` still runs its state
// machine and still logs every transition, which is the half that carries the
// information anyway - see the `net status:` lines in the RTT log.
inline void netLed(Eth&,
                   bool) {}

inline constexpr bool hasVsysSense = false;
inline constexpr bool hasVbusSense = false;

inline bool readVbus() { return false; }

    #else

inline void netLed(Eth&,
                   bool on) {
    if(on) {
        apply(set(HW::Pin::led{}));
    } else {
        apply(clear(HW::Pin::led{}));
    }
}

inline constexpr bool hasVsysSense = true;
inline constexpr bool hasVbusSense = true;

inline bool readVbus() { return get<0>(apply(read(HW::Pin::vbus_sense{}))); }

    #endif

    #ifdef USE_DUAL_CORE

// ---- Two cores: the network on core 1, the board on core 0 ------------------
//
// Core 1 owns the W5500 and everything above it: the SPI, its two DMA channels and their
// interrupt line, the driver, the stack, every service, the admin port, the LED and the
// telemetry. Its whole world is `netMain()` in main.cpp, the same function the single-core
// build runs from main(). Core 0 keeps what does not belong to a network: the ADC and its
// DMA line, the log, the entropy source at boot, and a heartbeat watch on core 1.
//
// The driver and the stack are single-threaded by design (one poll loop feeds the W5500
// command queue, the SPI DMA completion chain drains it), which is why the split is at the
// peripheral and not inside the stack: nothing on core 0 touches a socket, a counter or a
// driver field. The two things core 1 reads that core 0 writes are the ADC averages
// (acquire/release atomics, see AdcSampler) and nothing else; the one thing core 0 reads
// that core 1 writes is the heartbeat, with the health checks' beats (NetHealthChecks.hpp).
// A reboot asked for on core 1 has its own handshake (DualCore::PlannedReset). All of it is in
// DualCore.hpp, and host/tests/dual_core_test.cpp runs it on two threads.

// Core 1's fault handler runs on core 1's stack; its reserve has to fit inside
// CORE1_STACK_SIZE (48 KB in CMakeLists.txt) and above the loop's high-water mark.
using Core1FaultHandler = Kvasir::Fault::HandlerFor<Kvasir::Fault::Options{.reserveBytes = 8192},
                                                    Kvasir::Startup::Core1StackTop>;

// Core 1's Startup list: what the network needs and nothing else. LaunchTimeout bounds
// core 0's wait for this list to complete on TIMER0.
using Core1 = Kvasir::Startup::SecondaryCore<&core1Main,
                                             Kvasir::Startup::LaunchTimeout<Clock, 3000>,
                                             Core1FaultHandler,
                                             Dma1,
                                             Spi,
        #ifdef WIZNET_IRQ_LOAD
                                             HW::IrqLoadLever::Core1Startup,
        #endif
                                             Eth>;   // for its pin claims: CS and RST

// Core 0's. Core1 is last: its runtimeInit launches core 1 after everything above it has
// run, and returns once core 1's own list has completed.
// The TRNG on core 0's list: it is set up before core 1 starts, which draws the key from it.
// NetHealthChecks: core 1's beats, judged here by the supervisor (NetHealthChecks.hpp).
using Startup = Kvasir::Startup::Startup<HW::ClockSettings,
                                         Clock,
                                         HW::ComBackend,
                                         Runtime,
                                         HW::PinConfig,
                                         Trng,
                                         Dma0,
                                         Adc,
                                         NetHealthChecks,
        #ifdef WIZNET_IRQ_LOAD
                                         HW::IrqLoadLever::Core0Startup,
        #endif
                                         Core1>;

    #else

using Startup = Kvasir::Startup::Startup<HW::ClockSettings,
                                         Clock,
                                         HW::ComBackend,
                                         Runtime,
                                         HW::PinConfig,
                                         Trng,   // Entropy.hpp keys the stack from it
                                         Dma,
                                         Spi,
                                         Adc,
                                         Eth,   // for its pin claims: CS and RST
        #ifdef WIZNET_IRQ_LOAD
                                         HW::IrqLoadLever::Core0Startup,
        #endif
                                         NetHealthChecks>;   // the watchdog's checks

    #endif

#endif

using Sampler = AdcSampler<Adc>;

// services/BoardHealth.hpp. In the dual-core build the two cores count in a DMA instance each.
inline BoardHealth boardHealth() {
#ifdef USE_DUAL_CORE
    return {.dmaBusErrors = Dma0::busErrors() + Dma1::busErrors(),
            .adcBusErrors = Adc::busErrors()};
#else
    return {.dmaBusErrors = Dma::busErrors(), .adcBusErrors = Adc::busErrors()};
#endif
}

#ifdef USE_DUAL_CORE
using RemoteSampler = DualCore::RemoteSamplerOf<Sampler>;
#endif

// ---------------------------------------------------------------------------
// The two TCP sizing rules, enforced at COMPILE time on whichever backend is
// being built.
//
// These exist because the 10BASE-T1S board shipped with `rxBytes = 4096` and
// `txBytes = 2048` and ran at a tenth of its medium - 0.63 Mbit/s upload,
// 2.67 Mbit/s download, against a 7.5 Mbit/s UDP ceiling - and NOTHING said
// so. Both numbers came from a bandwidth-delay argument that was correct about
// bandwidth-delay; every host test passed, every fuzz target passed, all
// twelve targets built clean, and the defect was visible only as a throughput
// figure on a bench with a real peer. It cost a day to find and two constants
// to fix.
//
// So the rules are asserted where the numbers are written, and they are rules
// about MECHANISM rather than about any particular link:
//
//   TX >= 2 x MSS, and this one is provable. Below it, once a single full
//   segment is in flight the remainder of the ring is necessarily smaller than
//   a segment, so Nagle holds it - correctly - until that flight is
//   acknowledged. The connection then ships exactly one segment per round trip
//   no matter how fast the wire is. Measured: an average segment of 1018 bytes
//   against an MSS of 1448, and `tcp_nagle_held` at 19371 in ten seconds.
//
//   RX >= 3 x MSS. The sender needs room for two full segments in flight plus
//   one more arriving while the acknowledgement for them is still on the wire;
//   below that it runs out of window and stops for the rest of the round trip,
//   after every two segments. (Before the stack acknowledged every second
//   segment beside timestamps, each such stop lasted until the 40 ms timer:
//   `rwnd_limited 98.1%`, `snd_wnd 4096`, RTT 43.5 ms against a 1.24 ms
//   minimum.) A link that keeps the received frames itself offers less than
//   this on purpose where its ring is smaller (linkRxBytes).
//
// The mechanism behind both is tested on the host, with deliberately
// undersized traits so the pathology is reproduced rather than described -
// kvasir_devices/test/net/test_tcp_window_sizing.cpp. That is what these
// numbers mean; this is only where they are checked.
//
// A FLOOR, not a recommendation. Passing says a link will not be strangled by
// its own buffers, not that it is well sized - that still needs a measurement.
template<typename Sizing>
consteval bool tcpWindowsAreWorkable() {
    using T = Kvasir::Net::ResolvedTraits<Sizing>;
    // IPv4 and TCP headers with no options. Options make the real payload cap
    // smaller, which only makes this floor safer.
    constexpr std::size_t mss = T::ethMtu - 40;
    static_assert(T::tcpTxBytes >= 2 * mss,
                  "txBytes is below two MSS: once one full segment is in flight the rest of "
                  "the ring can only ever be a partial segment, which Nagle holds, so this "
                  "connection will ship one segment per round trip whatever the link can do");
    static_assert(T::tcpRxBytes >= 3 * mss,
                  "rxBytes is below three MSS: the peer cannot keep two full segments in "
                  "flight plus one more in the air, so it stops for the rest of the round trip "
                  "after every two segments");
    return true;
}

static_assert(tcpWindowsAreWorkable<NetCfg::Traits>());
