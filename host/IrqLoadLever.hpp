#pragma once
// What carries `irqload` out in the Linux process (services/IrqLoadCommand.hpp): a timer's signal, whose handler stops
// the loop where it is, as an interrupt does on the board, and spins. A process has one kind of interrupt: every
// priority is taken and means the same. There is no XIP cache to evict: `irqload xip` is refused.
#include "services/IrqLoad.hpp"

#include <chrono>
#include <csignal>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <ctime>

namespace HW {

struct IrqLoadLever {
    using Duration  = IrqLoad::Duration;
    using Interrupt = IrqLoad::Interrupt<IrqLoadLever>;

    static constexpr unsigned cores      = 1;
    static constexpr unsigned loopCore   = 0;
    static constexpr unsigned priorities = 16;
    static constexpr bool     evictsXip  = false;

    [[nodiscard]] static constexpr Duration longestHold(unsigned /* priority */) {
        return IrqLoad::longestHold;
    }

    static void clear() { Interrupt::clear(); }

    static void start(IrqLoad::Job const& job) {
        if(!created_) { create(); }
        Interrupt::start(job);
    }

    static void stop() { Interrupt::stop(); }

    [[nodiscard]] static std::uint32_t fired(unsigned /* core */) { return Interrupt::fired(); }

    [[nodiscard]] static Duration held(unsigned /* core */) { return Interrupt::held(); }

    [[nodiscard]] static Duration worstInterrupt(unsigned /* core */) { return Interrupt::worst(); }

    // IrqLoad::Interrupt's three. clock_gettime and timer_settime are what a signal handler may call
    // (signal-safety(7)).
    [[nodiscard]] static Duration now() {
        timespec at{};
        (void)::clock_gettime(CLOCK_MONOTONIC, &at);
        return std::chrono::duration_cast<Duration>(std::chrono::seconds{at.tv_sec}
                                                    + std::chrono::nanoseconds{at.tv_nsec});
    }

    static void arm(Duration when) {
        auto const seconds = std::chrono::floor<std::chrono::seconds>(when);
        itimerspec at{};
        at.it_value.tv_sec  = seconds.count();
        at.it_value.tv_nsec = std::chrono::nanoseconds{when - seconds}.count();
        (void)::timer_settime(timer_, TIMER_ABSTIME, &at, nullptr);
    }

    static bool evict() { return false; }

private:
    static void onSignal(int /* signal */) { Interrupt::fire(); }

    static void create() {
        sigevent event{};
        event.sigev_notify = SIGEV_SIGNAL;
        event.sigev_signo  = SIGALRM;
        // signal() blocks the signal in its own handler and restarts what it interrupted (signal(2)).
        if(std::signal(SIGALRM, &onSignal) == SIG_ERR
           || ::timer_create(CLOCK_MONOTONIC, &event, &timer_) != 0)
        {
            std::fputs("wiznet_host: irqload got no timer\n", stderr);
            std::_Exit(1);
        }
        created_ = true;
    }

    static inline timer_t timer_{};
    static inline bool    created_{false};
};

}   // namespace HW
