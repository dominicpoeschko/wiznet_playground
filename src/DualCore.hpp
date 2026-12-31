#pragma once
// What the two cores of the dual-core build share, all of it (ApplicationConfig.hpp says what runs where). Core 1 runs
// netMain, core 0 the board and an eye on core 1 (main.cpp). Every object here has one writer:
//
//   heartbeat          core 1 writes, core 0 reads
//   the ADC averages   core 0 writes (AdcSampler.hpp), core 1 reads (RemoteSamplerOf)
//   core 1's stack     core 1 writes, core 0 reads its paint (StackReportOf, SecondaryCore::stackHighWater())
//   PlannedReset       core 1 asks, core 0 answers
//   the health beats   core 1 writes, core 0's supervisor reads (NetHealthChecks.hpp)
//
// No board header here: the firmware's Platform.hpp and the host's (host/dual, two threads under ThreadSanitizer) take
// the same file.
#include "StackUsage.hpp"

#include <atomic>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <kvasir/Port/LinkerSymbols.hpp>
#include <optional>

[[noreturn]] void core1Main();   // main.cpp

namespace DualCore {
// Bumped by core 1 once per pass of its service loop; core 0 watches it move.
inline std::atomic<std::uint32_t> heartbeat{0};

// What core 1's telemetry holds instead of the Sampler itself: the same static reads, but
// no constructor, because constructing a Sampler starts the ADC and that is core 0's.
template<typename Sampler>
struct RemoteSamplerOf {
    static std::optional<std::uint16_t> read(std::uint8_t channel) {
        return Sampler::read(channel);
    }
};

// "The stack high-water mark" for the reporters that run on core 1: core 1's own (rp2350/StackReport.hpp).
template<typename Core1>
struct StackReportOf {
    static std::size_t used() { return Core1::stackHighWater(); }

    static std::size_t capacity() { return Core1::stackSize(); }

    static std::uint32_t usedPercent() { return HW::StackUsage::percentOf(used(), capacity()); }

    // Core 1's stack a slice at a time (PaintSweep): the region and the fill pattern the SDK paints at launch.
    static HW::PaintSweep sweep() {
        return HW::PaintSweep{reinterpret_cast<std::uint32_t const*>(&_LINKER_stack1_start_),
                              reinterpret_cast<std::uint32_t const*>(&_LINKER_stack1_end_),
                              Core1::stackFill};
    }
};

// A reboot asked for on core 1 is the boot guard's business, and the guard's record has one writer (Kvasir::Persistent
// is not safe against two): core 0, whose loop marks the run healthy in it. plannedReset() called on core 1 could meet
// that write - the planned mark lost, or the record torn, and the next boot counted a reboot on request as a failed
// run. So core 1 asks and waits, and core 0 writes; after the answer core 0 leaves the record alone, because the reset
// stops it wherever it is.
struct PlannedReset {
    // Core 0's loop turns every ~20 ms (the ADC's interrupt). One that has stopped turning does not get to answer: the
    // reboot goes ahead, and the next boot counts a failed run - which a core 0 that stopped was.
    static constexpr auto answerWithin = std::chrono::milliseconds{200};

    static inline std::atomic<bool> asked{false};
    static inline std::atomic<bool> answered{false};

    // Core 1, right before the reboot.
    template<typename Clock>
    static void ask() {
        asked.store(true, std::memory_order_release);
        auto const until = Clock::now() + answerWithin;
        while(!answered.load(std::memory_order_acquire) && Clock::now() < until) {}
    }

    // Core 0, every turn of its loop, in place of the guard's own turn.
    template<typename Guard>
    static void turn() {
        if(answered.load(std::memory_order_relaxed)) { return; }
        if(asked.load(std::memory_order_acquire)) {
            Guard::plannedReset();
            answered.store(true, std::memory_order_release);
        } else {
            Guard::turn();
        }
    }
};
}   // namespace DualCore
