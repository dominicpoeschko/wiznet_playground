#pragma once
// The network's health checks (Kvasir::Health; the SDK's kvasir/Health/Health.hpp is the user guide); the hardware
// watchdog they gate is in NetHealth.hpp. No board header here: the host build of the dual-core wiring (host/dual)
// judges the same checks. The supervisor - `Health` in Platform.hpp - feeds the
// RP2350's watchdog only while every check below beats within its window; the checks are listed in
// each image's Startup list (NetHealthChecks, ApplicationConfig.hpp), on core 0 in the dual build,
// where the supervisor runs, while the beats come from the core that runs the stack.
//
// What beats, per pass of the network loop (netMain, main.cpp) - progress, never the clock:
//
//   net.link  every pass that Kvasir::Net::Tick::live calls live: the stack is not holding the
//             link silent. A silent link is frames out and nothing in, the neighbour heard from
//             last asked and silent (Net/LinkSilence.hpp); the stack has the driver restart its
//             chip at once, again after twice the window, and so on; a frame in ends it. Five
//             minutes after the first restart (two more come in them) the check starves and the
//             chip resets - what is left when restarting the network chip did not help.
//             A link that is merely down - no cable, no access point - keeps beating: the driver
//             retries by itself, and a reset would add nothing.
//   net.loop  (dual build) every pass of core 1's loop. Core 0 runs the supervisor, so a core 1
//             that stops going round - a wait with no bound, a fault - starves it in two seconds,
//             the period the heartbeat watch in main.cpp already logs a stall at.
//
// In the single-core images the loop that beats is the loop that feeds: a pass that never comes
// back stops Health::service() too, and the watchdog bites after its timeout with no record (the
// boot report then says watchdog reset, nothing starved).
//
// A starved check takes the default policy (Kvasir::Health::StopFeeding): the line naming it, the
// KHLT record, the reset announced to the printer, the feed stopped; the next boot's report and
// Health::logReport() name the check. The watchdog's timeout is 10 s because one pass of the radio
// driver can wait for ioctl answers that long when a chip stops answering (each times out after
// 500 ms, Cyw43Ll::ioctlWait, and a role's configuration step sends several).
#include <chrono>
#include <kvasir/Health/Check.hpp>
#include <kvasir/Mpl/brigand.hpp>
#include <string_view>

struct NetLinkHealth {
    static constexpr std::string_view name        = "net.link";
    static constexpr auto             maxInterval = std::chrono::minutes{5};
};

#ifdef USE_DUAL_CORE
struct NetLoopHealth {
    static constexpr std::string_view name        = "net.loop";
    static constexpr auto             maxInterval = std::chrono::seconds{2};
    // core 1's netMain builds the node and every service before its first pass
    static constexpr auto graceAfterBoot = std::chrono::seconds{10};
};
#endif

// The checks, as a Startup entry (Health::Check<C> is no entry by itself).
struct NetHealthChecks {
#ifdef USE_DUAL_CORE
    using Extends
      = brigand::list<Kvasir::Health::Check<NetLinkHealth>, Kvasir::Health::Check<NetLoopHealth>>;
#else
    using Extends = brigand::list<Kvasir::Health::Check<NetLinkHealth>>;
#endif
};

// One pass of the network loop came back with `tick`: its beats.
template<typename Tick>
[[gnu::always_inline]] inline void netHealthBeats(Tick const& tick) {
#ifdef USE_DUAL_CORE
    Kvasir::Health::checkIn<NetLoopHealth>();
#endif
    if(tick.live) { Kvasir::Health::checkIn<NetLinkHealth>(); }
}

// The watchdog's timeout (above: why ten seconds).
inline constexpr auto netWatchdogTimeout = std::chrono::seconds{10};
