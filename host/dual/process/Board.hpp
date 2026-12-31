#pragma once
// <Board.hpp> of wiznet_host_dual: the dual-core application as a process in real time (dual/Platform.hpp).
#include "../../HostNet.hpp"

#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <kvasir/Port/ResetKind.hpp>
#include <sys/time.h>
#include <thread>
#include <unistd.h>

using Clock  = std::chrono::steady_clock;
using NetCfg = HostDhcpNetCfg;

namespace Board {
inline constexpr std::size_t core0StackBytes = std::size_t{1024} * 1024;
inline constexpr std::size_t core1StackBytes = std::size_t{2048} * 1024;
inline constexpr auto        adcPeriod       = std::chrono::milliseconds{20};

inline thread_local std::uint32_t thisCore{0};

inline std::uint32_t core() { return thisCore; }

inline void enterCore(std::uint32_t core) { thisCore = core; }

inline void beforeCore1() {}

inline Kvasir::ResetKind resetKind() { return Kvasir::ResetKind::powerOn; }

inline void adcStarted() {}

inline bool waitForInterrupt() {
    std::this_thread::sleep_for(adcPeriod);
    return true;
}

// The watchdog is the kernel's timer: one that runs out ends the process with SIGALRM, as a watchdog resets the chip,
// and whoever runs it sees a program that died.
inline void watchdogArm(std::chrono::nanoseconds timeout) {
    itimerval once{};
    once.it_value.tv_sec = std::chrono::duration_cast<std::chrono::seconds>(timeout).count();
    (void)::setitimer(ITIMER_REAL, &once, nullptr);
}

inline void watchdogFeed(std::chrono::nanoseconds timeout) { watchdogArm(timeout); }

inline void watchdogDisarm() { watchdogArm(std::chrono::nanoseconds{0}); }

template<typename Link>
void passEnd(Link& link) {
    (void)link.wait(std::chrono::milliseconds{1});
}

[[noreturn]] inline void superviseCores() {
    while(true) { (void)::pause(); }
}
}   // namespace Board
