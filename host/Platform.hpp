#pragma once
// What the application (src/NetMain.hpp) stands on, on Linux: <Platform.hpp> of the host build (this directory is
// on its include path; the firmware has src/rp2350 in that place).
#include "HostNet.hpp"
#include "services/BoardHealth.hpp"

#include <chrono>
#include <cstdint>
#include <kvasir/Net/drivers/Linux/FdLink.hpp>
#include <kvasir/Net/drivers/Linux/Open.hpp>
#include <kvasir/Util/attributes.hpp>
#include <uc_log/uc_log.hpp>

using Clock = std::chrono::steady_clock;

using NetCfg = HostDhcpNetCfg;

using Eth = Kvasir::Linux::FdLink<Clock, NetCfg>;

inline void netLed(Eth&,
                   bool) {}

inline constexpr bool hasVsysSense = false;

template<typename Tick>
inline void netHealthBeats(Tick const&) {}

inline void turnEthBus() {}

// No DMA here (services/BoardHealth.hpp).
inline BoardHealth boardHealth() { return {}; }

void platformAttach(Eth& eth);

// A process waits where a board spins: until a frame can be read, or a millisecond.
inline void platformTurn(Eth& eth) { (void)eth.wait(std::chrono::milliseconds{1}); }

struct Runtime {
    struct Guard {
        static void plannedReset() {}
    };
};

// The board's telemetry is its ADC and its stack paint: here a member of the group that does nothing.
struct HostSampler {
    [[nodiscard]] std::uint16_t read(std::uint8_t) const { return 0; }
};

template<typename Eth_, typename Clock_, typename Sampler>
class Telemetry {
public:
    struct Config {
        std::uint8_t temperatureChannel{};
        std::uint8_t vsysChannel{};
        bool         hasVsys{false};
    };

    Telemetry(Eth_&,
              Sampler&,
              Config) {}

    void countLoop() {}

    template<typename Tick>
    void service(Tick const&) {}
};

// The board's status LED class, as it is: it drives nothing here (netLed above), and NetMain.hpp names it. Down
// here because it wants the names above.
#include "StatusLed.hpp"
