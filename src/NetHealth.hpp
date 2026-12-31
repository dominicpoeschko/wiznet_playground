#pragma once
// The hardware watchdog the network's health checks gate (NetHealthChecks.hpp: the checks, what beats, what a starved
// one does).
#include "HWConfig.hpp"
#include "NetHealthChecks.hpp"
//
#include <chip/rp_common/watchdog.hpp>

// Gated: only the supervisor feeds, arms and disarms it. pauseOnDebug stays on (the default): a
// panic's halt under the printer stays halted, and the watchdog never resets the chip with the
// probe attached unannounced.
struct WatchdogConfig {
    static constexpr auto clockSpeed  = HW::crystalSpeed;
    static constexpr auto overrunTime = netWatchdogTimeout;
    static constexpr bool gatedFeed   = true;
};

using Watchdog = Kvasir::Watchdog<WatchdogConfig>;
