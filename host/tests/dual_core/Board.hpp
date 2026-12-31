#pragma once
// <Board.hpp> of the dual-core test (dual_core_test.cpp; host/dual/Platform.hpp says what a Board is): two cores in a
// time of their own.
//
// TIME. Each core has a clock of its own that only its work moves: a reading of the clock costs a microsecond, a pass
// of the network loop what the case says, a wait for an interrupt lasts until the interrupt. The core whose time is
// earlier runs, the other stands still, so the order in which the two do things is the same on every run and on every
// machine, however loaded. The cost of a reading is varied from a seed: another seed is another interleaving, and the
// same one again whenever it is given.
//
// WHAT THREADSANITIZER SEES. The hand-over between the two threads is made of relaxed atomics and a futex the
// sanitizer is not told about. To it the two cores are not ordered by it at all: they run at the same time, as on the
// chip, and only what the wiring itself does - its release stores and acquire loads - orders them. An access to a
// shared object without such an order is therefore reported by every run that makes it, not by a lucky one. (With
// acquire and release here every access of one core would happen before the other's next, and no race could be seen.)
// The other sanitizers do not care, and get the ordered form.
//
// What that leaves unseen: core 1's telemetry acquires core 0's ADC averages twice a second, and with them all that
// core 0 did before. A write of core 0's that core 1 touches only after its next reading counts as ordered, by
// accident. So a case that is to show a race of that direction puts the two close together (reboot-when-healthy).
#include "../../HostNet.hpp"

#include <atomic>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <kvasir/Port/ResetKind.hpp>

struct Clock {
    using duration                  = std::chrono::microseconds;
    using rep                       = duration::rep;
    using period                    = duration::period;
    using time_point                = std::chrono::time_point<Clock>;
    static constexpr bool is_steady = true;

    static time_point now();
};

struct NetCfg : HostNetCfg {
    static constexpr Kvasir::Net::StaticIpConfig ipConfig{"192.0.2.2"_ip,
                                                          "192.0.2.1"_gateway,
                                                          "255.255.255.0"_subnet_mask};
};

namespace Board {
using namespace std::chrono_literals;

inline constexpr std::size_t core0StackBytes = std::size_t{512} * 1024;
inline constexpr std::size_t core1StackBytes = std::size_t{768} * 1024;
inline constexpr auto        adcPeriod       = 20ms;

[[nodiscard]] std::uint32_t core();

void enterCore(std::uint32_t core);
void beforeCore1();

[[nodiscard]] Kvasir::ResetKind resetKind();

void adcStarted();
bool waitForInterrupt();

void watchdogArm(std::chrono::nanoseconds timeout);
void watchdogFeed(std::chrono::nanoseconds timeout);
void watchdogDisarm();

void passOver();

template<typename Link>
void passEnd(Link& /* link */) {
    passOver();
}

[[noreturn]] void superviseCores();
}   // namespace Board
