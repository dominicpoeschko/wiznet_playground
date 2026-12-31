#pragma once
// <Platform.hpp> of the dual-core application on Linux: what src/main.cpp and src/NetMain.hpp stand on when they are
// compiled with USE_DUAL_CORE for a PC. The two cores are two threads (Cores.cpp starts them as the Startup lists do);
// everything between them is the firmware's own:
//
//   src/main.cpp              core1Main and core 0's main, compiled as it is (`main` renamed on the command line)
//   src/DualCore.hpp          the heartbeat, the remote sampler, core 1's stack report, the planned reset
//   src/AdcSampler.hpp        the averages core 0's ADC interrupt writes and core 1's telemetry reads
//   src/NetHealthChecks.hpp   the checks, on the SDK's Health::Supervisor over a gated watchdog
//   src/Telemetry.hpp, src/StackUsage.hpp, the SDK's BootGuard and StackProtector
//
// What stands in for the chip is <Board.hpp>, of which each program has its own: the clock, the network's addresses, a
// wait for an interrupt, the watchdog's counter, the end of a pass. process/ has the one for a process that serves a
// network in real time (wiznet_host_dual), tests/dual_core/ the one with a time of its own (dual_core_test).
//
// Not here: the SDK's SecondaryCore (the launch through the boot ROM, core 1's vectors - its entry is Arm assembly) and
// the Startup lists of ApplicationConfig.hpp. Cores.cpp says the order they give.
#include "../HostNet.hpp"
#include "AdcSampler.hpp"
#include "DualCore.hpp"
#include "NetHealthChecks.hpp"
#include "StackUsage.hpp"
#include "services/BoardHealth.hpp"

#include <Board.hpp>
#include <array>
#include <atomic>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <kvasir/Health/WatchdogFront.hpp>
#include <kvasir/Net/drivers/Linux/FdLink.hpp>
#include <kvasir/Net/drivers/Linux/Open.hpp>
#include <kvasir/Port/LinkerSymbols.hpp>
#include <kvasir/Port/ResetKind.hpp>
#include <kvasir/Util/attributes.hpp>
#include <optional>
#include <span>
#include <string_view>
#include <uc_log/uc_log.hpp>

using Eth = Kvasir::Linux::FdLink<Clock, NetCfg>;

// ---- the chip package's names -------------------------------------------------------------------

namespace Kvasir::PM {
inline ResetKind resetKind() { return Board::resetKind(); }

inline std::string_view resetCause() { return "none"; }

inline std::uint32_t resetSources() { return 0; }
}   // namespace Kvasir::PM

namespace Kvasir::Sio {
inline std::uint32_t cpuId() { return Board::core(); }
}   // namespace Kvasir::Sio

namespace Kvasir::Startup {
template<typename S>
struct Start {};
}   // namespace Kvasir::Startup

#include <kvasir/Health/Health.hpp>
#include <kvasir/Runtime/BootGuard.hpp>
#include <kvasir/Runtime/StackProtector.hpp>

// ---- core 0's -----------------------------------------------------------------------------------

// The ADC: two channels in turn, a buffer every Board::adcPeriod, its completion an interrupt on the core that
// started it - Kvasir::Core::wfi() below, the only place core 0 waits at.
struct HostAdc {
    using Callback = void (*)(std::span<std::uint16_t>,
                              std::size_t);

    static constexpr std::array<std::uint8_t, 2>  channels{3, 4};
    static constexpr std::array<std::uint16_t, 2> values{2068, 891};   // 5.0 V on VSYS, 20 C

    static inline Callback callback{nullptr};

    static void start(Callback whenFull) {
        Board::adcStarted();
        callback = whenFull;
    }

    static std::uint8_t channelAt(std::size_t firstSlot,
                                  std::size_t index) {
        return channels[(firstSlot + index) % channels.size()];
    }

    static void bufferFull() {
        std::array<std::uint16_t, 64> samples{};
        for(std::size_t i = 0; i < samples.size(); ++i) { samples[i] = values[i % values.size()]; }
        callback(samples, 0);
    }
};

using Sampler       = AdcSampler<HostAdc>;
using RemoteSampler = DualCore::RemoteSamplerOf<Sampler>;

namespace Kvasir::Core {
inline void wfi() {
    if(Board::waitForInterrupt()) { HostAdc::bufferFull(); }
}
}   // namespace Kvasir::Core

// ---- core 1 -------------------------------------------------------------------------------------

// The names of the SDK's SecondaryCore that the wiring uses, on a thread whose stack is the region between the linker
// symbols, painted before it starts (Cores.cpp).
struct Core1 {
    static constexpr std::uint32_t stackFill = 0xFFDEFFDE;

    static inline std::atomic<bool> ready{false};

    static void runtimeInit();

    [[nodiscard]] static bool running() { return ready.load(std::memory_order_acquire); }

    [[nodiscard]] static std::size_t stackSize() {
        return reinterpret_cast<std::uintptr_t>(&_LINKER_stack1_end_)
             - reinterpret_cast<std::uintptr_t>(&_LINKER_stack1_start_);
    }

    [[nodiscard]] static std::size_t stackHighWater() {
        auto const*       word = reinterpret_cast<std::uint32_t const*>(&_LINKER_stack1_start_);
        std::size_t const n    = stackSize() / sizeof(std::uint32_t);
        std::size_t       fill = 0;
        while(fill < n && word[fill] == stackFill) { ++fill; }
        return (n - fill) * sizeof(std::uint32_t);
    }
};

// ---- both ---------------------------------------------------------------------------------------

// What Health::Supervisor and main.cpp ask a Startup list.
struct Startup {
    template<typename Hook>
    using ExtendsOn = NetHealthChecks::Extends;

    template<typename Hook>
    static void run() {}

    template<typename Hook>
    static void runChipEntries() {}
};

struct Watchdog : Kvasir::Health::WatchdogFront<Watchdog, true> {
    static constexpr std::chrono::nanoseconds timeout = netWatchdogTimeout;

private:
    friend struct Kvasir::Health::WatchdogFront<Watchdog, true>;

    static void armNow() { Board::watchdogArm(timeout); }

    static void feedNow() { Board::watchdogFeed(timeout); }

    static void disarmNow() { Board::watchdogDisarm(); }
};

using Health = Kvasir::Health::Supervisor<Startup, Watchdog, Clock>;

inline void healthTurn() { Health::service(); }

struct Runtime {
    // Runtime::Standard's guard (the SDK's StandardGuardConfig, whose header wants a fault handler)
    struct GuardConfig {
        static constexpr std::uint16_t limit        = 3;
        static constexpr auto          healthyAfter = std::chrono::seconds{30};
    };

    using Guard          = Kvasir::BootGuard::Guard<GuardConfig, Clock>;
    using StackProtector = Kvasir::StackProtector<>;
};

// ---- what a pass of netMain owes its platform ---------------------------------------------------

inline void netLed(Eth&,
                   bool) {}

inline constexpr bool hasVsysSense = true;

inline bool readVbus() { return true; }

inline Eth* boardLink{nullptr};

void platformAttach(Eth& eth);

// The last thing of a pass, on the core that holds the link: where a board spins, a process waits for a frame.
inline void turnEthBus() { Board::passEnd(*boardLink); }

// No DMA here (services/BoardHealth.hpp).
inline BoardHealth boardHealth() { return {}; }

// Starts both cores in the Startup lists' order and does not return: core 0's list, core 1 last in it, main().
[[noreturn]] void startCores();

// Core 0's main(), src/main.cpp under another name (`main` is the process's here).
int core0Main();

// The stack the reporters on core 1 report (src/rp2350/StackReport.hpp).
namespace HW { using StackReport = DualCore::StackReportOf<Core1>; }   // namespace HW

// The application's own, down here because they want the names above.
#include "StatusLed.hpp"
#include "Telemetry.hpp"
