#pragma once
// What carries `irqload` out on the RP2350 (services/IrqLoadCommand.hpp; the option WIZNET_IRQ_LOAD): the interrupt of
// a timer alarm at the priority asked for, on the core asked for, that spins or invalidates the XIP cache.
//
// The hardware (RP2350 datasheet; Armv8-M ARM DDI0553B.y):
//   - TIMER1 counts microseconds from the tick generator, not from the core's clock (12.8, 8.5), and nothing else in
//     these images uses it. The application's clock is SysTick in the single-core images, a 24-bit counter
//     (SYST_RVR.RELOAD, DDI0553B D1.2.243) whose wrap - every 67 ms at 250 MHz - an interrupt counts at priority 0:
//     a hold at priority 0 that covered two wraps would lose one, and every timeout of the stack with it. So a hold
//     there is at most 50 ms; at any lower priority SysTick comes through.
//   - An alarm has an interrupt line of its own (TIMER1_IRQ_0 = 4, Table 95). The NVIC holds 4 bits of priority per
//     line (NVIC_IPRn, PRI_Nx in the upper four bits of each byte; IRQLVL: 4, chapter 3.7), 0 the most urgent. What
//     the images use: SysTick 0, the PIO SPI master its config's level, the DMA completions 3, the ADC 3.
//   - The XIP cache: 2048 lines of 8 bytes, two ways. A write into the maintenance window at 0x18000000 with address
//     bits 2:0 = 0 invalidates the line that bits 13:3 name (way and set), whatever data is written (4.4.1.1). An
//     invalidated line drops what it held without writing it back: these images write nothing through the cache (no
//     PSRAM, no pinned line), the flash is only read through it. Erratum RP2350-E11 is about clean by set/way (0x1),
//     not this one. One cache serves both cores: the core chooses where the interrupt's time goes, not whose lines.
#include "HWConfigCommon.hpp"
#include "services/IrqLoad.hpp"

#include <atomic>
#include <chip/chip.hpp>
#include <chip/rp_common/Timer.hpp>
#include <chip/rp_common/Xip.hpp>
#include <chip/rp_common/flash.hpp>
#include <chrono>
#include <core/Barrier.hpp>
#include <cstdint>
#include <kvasir/Register/Memory.hpp>
#include <ratio>
#include <utility>

namespace HW {

struct IrqLoadClockConfig {
    static constexpr unsigned instance    = 1;
    static constexpr auto     tickClockHz = crystalSpeed;   // clk_ref runs from the crystal
};

using IrqLoadClock = Kvasir::Timer::TimerClockBase<IrqLoadClockConfig>;

// The lever of one core: alarm 0 of a timer that is in this core's Startup list.
template<typename TimerClock>
struct IrqLoadOnCore {
    using Duration = IrqLoad::Duration;
    static_assert(std::ratio_equal_v<typename TimerClock::duration::period,
                                     Duration::period>);
    using Interrupt = IrqLoad::Interrupt<IrqLoadOnCore>;

    static void onAlarm() { Interrupt::fire(); }

    using Alarm
      = Kvasir::Timer::Alarm<TimerClock, 0, &onAlarm, static_cast<int>(IrqLoad::defaultPriority)>;

    static constexpr unsigned priorities = 16;

    // On the core whose list has the alarm: the NVIC is the core's own.
    static void start(IrqLoad::Job const& job) {
        Interrupt::stop();
        Alarm::disarm();
        setPriority(job.priority, std::make_integer_sequence<int, priorities>{});
        Interrupt::start(job);
    }

    // IrqLoad::Interrupt's three.
    [[nodiscard]] static Duration now() { return TimerClock::now().time_since_epoch(); }

    static void arm(Duration at) { Alarm::arm(typename TimerClock::time_point{at}); }

    // Every line of the cache, by set and way: datasheet 4.4.1.1 (the head of this file). Whether it worked, a job's
    // misses do not say - a loop that runs from flash misses many times per eviction by itself. A word of the flash
    // does: read just before, it is in the cache; read again just after, it has to miss.
    [[gnu::always_inline]] static bool evict() {
        constexpr std::uintptr_t maintenanceWindow = 0x1800'0000;
        constexpr std::uintptr_t cacheBytes        = 16 * 1024;
        constexpr std::uintptr_t lineBytes         = 8;
        (void)Kvasir::Memory::load<std::uint32_t>(Kvasir::Flash::xipBase);
        for(std::uintptr_t line = 0; line != cacheBytes; line += lineBytes) {
            Kvasir::Memory::store<std::uint8_t>(maintenanceWindow + line, 0);
        }
        Kvasir::Core::dsb();
        auto const before = misses();
        (void)Kvasir::Memory::load<std::uint32_t>(Kvasir::Flash::xipBase);
        Kvasir::Core::dsb();
        return misses() != before;
    }

private:
    // CTR_ACC less CTR_HIT (4.4.4), read in place: a call into flash from the interrupt would be a miss of its own.
    // In the dual_ images the other core's misses are in it.
    [[nodiscard,
      gnu::always_inline]] static std::uint32_t
    misses() {
        using Ctrl          = Kvasir::Xip::Ctrl;
        auto const accesses = get<0>(apply(read(Ctrl::CTR_ACC::FULLREGISTER)));
        return accesses - get<0>(apply(read(Ctrl::CTR_HIT::FULLREGISTER)));
    }

    // Written with the line masked and nothing pending (start()): the guard has the DSB and ISB behind the write
    // (DDI0553B B7.2.16).
    template<int... Levels>
    static void setPriority(unsigned wanted,
                            std::integer_sequence<int,
                                                  Levels...>) {
        using Irq = typename Alarm::Irq;
        Kvasir::Nvic::InterruptGuard<Irq> const guard;
        (void)((wanted == static_cast<unsigned>(Levels)
                  ? (apply(Kvasir::Nvic::makeSetPriority<Levels>(Irq{})), true)
                  : false)
               || ...);
    }
};

// The cache's own counters (4.4.4), started at zero with a job.
[[nodiscard]] inline IrqLoad::CacheCounters xipCounters() {
    auto const counted = Kvasir::Xip::counters();
    return {.hits = counted.hits, .accesses = counted.accesses};
}

#ifdef USE_DUAL_CORE

// The network loop, which asks, is core 1's; its lever is on TIMER1. Core 0's is on TIMER0, the timer of its list; a
// job for it is handed over and started by core 0's loop (main.cpp, core0Turn), which turns every ~20 ms.
struct IrqLoadLever {
    using Duration = IrqLoad::Duration;
    using OnCore0  = IrqLoadOnCore<TimerClock>;
    using OnCore1  = IrqLoadOnCore<IrqLoadClock>;

    static constexpr unsigned cores      = 2;
    static constexpr unsigned loopCore   = 1;
    static constexpr unsigned priorities = OnCore1::priorities;
    static constexpr bool     evictsXip  = true;

    // The clocks are timers, read without an interrupt: no priority loses their time.
    [[nodiscard]] static constexpr Duration longestHold(unsigned /* priority */) {
        return IrqLoad::longestHold;
    }

    [[nodiscard]] static Duration now() { return OnCore1::now(); }

    static void clear() {
        OnCore0::Interrupt::clear();
        OnCore1::Interrupt::clear();
        Kvasir::Xip::resetCounters();
    }

    static void start(IrqLoad::Job const& job) {
        if(job.core == loopCore) {
            OnCore1::start(job);
        } else {
            handed_ = job;
            waiting_.store(true, std::memory_order_release);
        }
    }

    static void stop() {
        waiting_.store(false, std::memory_order_release);
        OnCore0::Interrupt::stop();
        OnCore1::Interrupt::stop();
    }

    static void core0Turn() {
        if(waiting_.exchange(false, std::memory_order_acquire)) { OnCore0::start(handed_); }
    }

    [[nodiscard]] static std::uint32_t fired(unsigned core) {
        return core == loopCore ? OnCore1::Interrupt::fired() : OnCore0::Interrupt::fired();
    }

    [[nodiscard]] static Duration held(unsigned core) {
        return core == loopCore ? OnCore1::Interrupt::held() : OnCore0::Interrupt::held();
    }

    [[nodiscard]] static Duration worstInterrupt(unsigned core) {
        return core == loopCore ? OnCore1::Interrupt::worst() : OnCore0::Interrupt::worst();
    }

    [[nodiscard]] static std::uint32_t evicted(unsigned core) {
        return core == loopCore ? OnCore1::Interrupt::evicted() : OnCore0::Interrupt::evicted();
    }

    [[nodiscard]] static IrqLoad::CacheCounters cacheCounters() { return xipCounters(); }

    // For the two Startup lists: core 0's timer is its Clock, listed already.
    struct Core0Startup {
        using StartupEntries = brigand::list<OnCore0::Alarm>;
    };

    struct Core1Startup {
        using StartupEntries = brigand::list<IrqLoadClock, OnCore1::Alarm>;
    };

private:
    static inline IrqLoad::Job      handed_{};
    static inline std::atomic<bool> waiting_{false};
};

#else

struct IrqLoadLever {
    using Duration = IrqLoad::Duration;
    using OnCore0  = IrqLoadOnCore<IrqLoadClock>;

    static constexpr unsigned cores      = 1;
    static constexpr unsigned loopCore   = 0;
    static constexpr unsigned priorities = OnCore0::priorities;
    static constexpr bool     evictsXip  = true;

    // The head of this file: SysTick's wraps, counted by an interrupt at priority 0.
    [[nodiscard]] static constexpr Duration longestHold(unsigned priority) {
        constexpr Duration atTheClocksPriority = std::chrono::milliseconds{50};
        static_assert(SystickClock::duration{std::int64_t{1} << 24U} > atTheClocksPriority,
                      "one wrap of SysTick has to be longer than the longest hold at its priority");
        return priority == 0 ? atTheClocksPriority : IrqLoad::longestHold;
    }

    [[nodiscard]] static Duration now() { return OnCore0::now(); }

    static void clear() {
        OnCore0::Interrupt::clear();
        Kvasir::Xip::resetCounters();
    }

    static void start(IrqLoad::Job const& job) { OnCore0::start(job); }

    static void stop() { OnCore0::Interrupt::stop(); }

    [[nodiscard]] static std::uint32_t fired(unsigned /* core */) {
        return OnCore0::Interrupt::fired();
    }

    [[nodiscard]] static Duration held(unsigned /* core */) { return OnCore0::Interrupt::held(); }

    [[nodiscard]] static Duration worstInterrupt(unsigned /* core */) {
        return OnCore0::Interrupt::worst();
    }

    [[nodiscard]] static std::uint32_t evicted(unsigned /* core */) {
        return OnCore0::Interrupt::evicted();
    }

    [[nodiscard]] static IrqLoad::CacheCounters cacheCounters() { return xipCounters(); }

    struct Core0Startup {
        using StartupEntries = brigand::list<IrqLoadClock, OnCore0::Alarm>;
    };
};

#endif

}   // namespace HW
