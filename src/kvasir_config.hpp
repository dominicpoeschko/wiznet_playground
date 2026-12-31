#pragma once
// The image's config header: what the libraries look up by uc_log::Tag::User - the log sink and the log clock, both
// complete. uc_log/uc_log.hpp includes it first (UC_LOG_CONFIG_HEADER, set by target_configure_kvasir for
// src/kvasir_config.hpp), so every TU that logs sees the same specialisations before any log line. Never include
// uc_log/uc_log.hpp here, directly or through another header (that is a named #error).

#include "chip/rp_common/DebuggerPresent.hpp"

#include <chip/rp_common/PinConfig.hpp>

// Kvasir::Chip::part: from the chip package (chip_rp2350, KVASIR_RP2350_MPU=RP2350A, the default)

#ifdef USE_DUAL_CORE
    // The dual-core build logs from both cores. One RTT up buffer per (core, context) is
    // what keeps the lines from interleaving: every ring has exactly one producer, and
    // there is no lock on the log path. The printer shows the buffer index per line, so
    // 2 and 3 are core 1 (thread, ISR). The SIO wrapper that answers "which core" needs
    // the chip variant above, and the backend has to be specialised before uc_log.
    #include <chip/rp_common/Sio.hpp>
    #include <uc_log/RttLog.hpp>

namespace uc_log {
static constexpr auto rttThreadBufferSize = 16384;
static constexpr auto rttIsrBufferSize    = 4096;

// A record from an ISR is written with interrupts masked (IsrPolicy::MaskedRecord), so ISRs at
// different priority levels share a core's ISR buffer; Startup refuses that mix otherwise.
template<>
struct ComBackend<uc_log::Tag::User>
  : public uc_log::RttLog<Kvasir::Chip::DebuggerPresent,
                          uc_log::RingLayout<uc_log::TwoCores<Kvasir::Sio::CpuId>>,
                          uc_log::Rings<rttThreadBufferSize, rttIsrBufferSize>,
                          uc_log::IsrPolicy::MaskedRecord> {};
}   // namespace uc_log
#else
    #include <uc_log/RttLog.hpp>

namespace uc_log {
static constexpr auto rttBufferSize = 16384;

// A record from an ISR is written with interrupts masked (IsrPolicy::MaskedRecord), so ISRs at
// different priority levels share the ISR buffer; Startup refuses that mix of levels otherwise.
template<>
struct ComBackend<uc_log::Tag::User>
  : public uc_log::RttLog<Kvasir::Chip::DebuggerPresent,
                          uc_log::Rings<rttBufferSize>,
                          uc_log::IsrPolicy::MaskedRecord> {};
}   // namespace uc_log
#endif

#include <chip/rp_common/Timer.hpp>
#include <core/Systick.hpp>
#include <uc_log/LogClock.hpp>

namespace HW {
// clk_sys == clk_peri == this (PIO and the PL022 both derive from it), and
// every consumer adapts at compile time: the PLL settings are computed and
// assert-checked (clock_config.hpp), the core voltage is raised for clocks
// above 150 MHz (vregInit), the flash divider and rxdelay follow, Systick /
// chrono rescale, and both SPI configs CHOOSE their divisors from this value
// (HWConfig.hpp) with nanosecond-domain timing asserts in the CYW43 driver.
// 250 MHz -> W5500 /6 = 41.67 MHz, radio div 3 = 41.67 MHz (fast sampling).
static constexpr auto clockSpeedValue = 250'000'000;
static constexpr auto crystalSpeed    = 12'000'000;

struct SystickClockConfig {
    static constexpr auto clockBase = Kvasir::Systick::useProcessorClock;

    static constexpr auto clockSpeed     = clockSpeedValue;
    static constexpr auto minOverrunTime = std::chrono::years(15);
};

using SystickClock = Kvasir::Systick::SystickClockBase<SystickClockConfig>;

// TIMER0: 64-bit, one microsecond, one counter for the whole chip. The dual-core build's
// clock, because SysTick is per core: its overrun count lives in one static that only one
// core's interrupt advances, so read from the other core it is wrong in a way that looks
// like jitter. TIMER0 reads the same on both cores and needs no interrupt. The
// single-core builds keep SysTick and its 4 ns resolution; nothing in the stack needs
// better than a microsecond, but their timing behaviour is measured and stays as it is.
struct TimerClockConfig {
    static constexpr unsigned instance    = 0;
    static constexpr auto     tickClockHz = crystalSpeed;   // clk_ref runs from the crystal
};

using TimerClock = Kvasir::Timer::TimerClockBase<TimerClockConfig>;
}   // namespace HW

namespace uc_log {
#ifdef USE_DUAL_CORE
template<>
struct LogClock<uc_log::Tag::User> : public HW::TimerClock {};
#else
template<>
struct LogClock<uc_log::Tag::User> : public HW::SystickClock {};
#endif
}   // namespace uc_log
