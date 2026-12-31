#pragma once
// What the application (src/NetMain.hpp) stands on, in tests/wifi_start_test.cpp: <Platform.hpp> of that program. The
// radio's driver is the firmware's (Cyw43Raw); below it is kvasir_devices' model of the chip (Cyw43Harness.hpp), so a
// stored network goes the whole way: flash, WifiSettings, driver, the requests the chip gets. The flash is RAM, the
// clock moves when the test moves it, and what a pass owes the board is the test's turn (platformTurn).
#include "Cyw43Harness.hpp"
#include "NetTraitsWired.hpp"
#include "services/AddressServerConfig.hpp"
#include "services/BoardHealth.hpp"
#include "services/WifiSettings.hpp"

#include <algorithm>
#include <array>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <kvasir/Hal/Flash.hpp>
#include <kvasir/Net/NetTraits.hpp>
#include <kvasir/Net/drivers/Cyw43/Cyw43Raw.hpp>
#include <kvasir/Runtime/CellStore.hpp>
#include <kvasir/Util/attributes.hpp>
#include <span>
#include <string_view>
#include <uc_log/uc_log.hpp>
#include <vector>

using Clock = Cyw43Test::Clock;

using Kvasir::Net::operator""_mac;
using Kvasir::Net::operator""_ip;
using Kvasir::Net::operator""_gateway;
using Kvasir::Net::operator""_subnet_mask;

// The radio image's counts where the wiring depends on them (src/ApplicationConfig.hpp, WifiNetTraits: the portal's
// listener, the access point's sockets); its windows and arena are not what this program looks at.
struct RadioTraits : WiredNetTraits {
    static constexpr std::size_t ramBudget = 512 * 1024;

    static constexpr Kvasir::Net::TcpSizing     tcp{.connections = 16,
                                                    .listeners   = 6,
                                                    .rxBytes     = 4096,
                                                    .txBytes     = 4096,
                                                    .oooBlocks   = 4};
    static constexpr Kvasir::Net::PacketSizing  packets{.count = 36, .largeSlots = 2};
    static constexpr Kvasir::Net::UdpSizing     udp{.sockets          = 5,
                                                    .rxDatagrams      = 16,
                                                    .serviceSockets   = 13,
                                                    .serviceDatagrams = 2};
    static constexpr Kvasir::Net::ServiceSizing services{.mdnsQueries = 2, .txStagingFrames = 16};
};

struct NetCfg {
    using Traits = RadioTraits;

    static constexpr Kvasir::Net::MacAddress   mac      = "02:00:00:00:00:02"_mac;
    static constexpr std::string_view          hostname = "wifi-start";
    static constexpr Kvasir::Net::DhcpIpConfig ipConfig{};
    static constexpr bool                      enableDhcpv6 = true;

    static constexpr auto dhcpdConfig() {
        return AddressServerConfig{.poolBase   = "192.168.42.100"_ip,
                                   .poolSize   = 8,
                                   .v6PoolBase = Kvasir::Net::Ipv6Address{"fd6b:7076:6e64::100"},
                                   .v6PoolSize = 8,
                                   .v6Prefix   = Kvasir::Net::Ipv6Address{"fd6b:7076:6e64::"}};
    }
};

using Eth = Cyw43Raw<Clock,
                     Cyw43Test::Spi,
                     Cyw43Test::ChipSelect,
                     Cyw43Test::Power,
                     Cyw43Test::HostWake,
                     NetCfg>;

namespace HW {
[[nodiscard]] inline Kvasir::Net::SecretKey harvestEntropy() {
    return {.k0 = 0x7769'6669'2073'7461ULL, .k1 = 0x7274'2074'6573'7430ULL};
}
}   // namespace HW

inline void netLed(Eth& eth,
                   bool on) {
    eth.led(on);
}

inline constexpr bool hasVsysSense = false;

inline void turnEthBus() {}

// services/BoardHealth.hpp: the test sets what the board says.
inline BoardHealth boardSays{};

inline BoardHealth boardHealth() { return boardSays; }

// The test's (wifi_start_test.cpp).
void platformAttach(Eth& eth);
void platformTurn(Eth& eth);
void passSeen(Clock::time_point now,
              bool              live);

template<typename Tick>
inline void netHealthBeats(Tick const& tick) {
    passSeen(tick.now, tick.live);
}

// What `reboot` tells the boot guard first: a process has none.
struct Runtime {
    struct Guard {
        static void plannedReset() {}
    };
};

inline void platformPlannedReset() {}

struct NoSampler {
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

// NOR flash in RAM, two 4096-byte sectors of 256-byte pages as the RP2350's QSPI flash has them; a program clears bits
// only. It outlives a boot: `state` is in memory the boots (processes) share. `refuse`: every program and erase fails
// and changes nothing.
struct RamFlash {
    static constexpr std::uint32_t sectorBytes = 4096;
    static constexpr std::uint32_t pageBytes   = 256;
    static constexpr std::uint32_t sectors     = WifiSettings::flashSectors;

    struct State {
        std::array<std::byte, std::size_t{sectorBytes} * sectors> mem{};
        bool                                                      refuse{false};
    };

    static inline State*                         state{nullptr};
    static inline std::vector<Clock::time_point> refusedAt{};   // this boot's

    static void blank() {
        state->mem.fill(std::byte{0xFF});
        state->refuse = false;
    }

    static bool taken() {
        if(state->refuse) { refusedAt.push_back(Clock::current); }
        return !state->refuse;
    }
};

struct RamRegion
  : Kvasir::Hal::FlashRegionBase<RamRegion,
                                 Kvasir::Hal::FlashGeometry{0x1000'0000U
                                                              + WifiSettings::flashOffset,
                                                            RamFlash::sectorBytes,
                                                            RamFlash::pageBytes,
                                                            RamFlash::sectors},
                                 Kvasir::Hal::PageSplit::split> {
    static void readAt(std::uint32_t        addr,
                       std::span<std::byte> out) {
        std::copy_n(RamFlash::state->mem.begin() + addr, out.size(), out.begin());
    }

    static bool programPage(std::uint32_t                  page,
                            std::span<std::byte const,
                                      RamFlash::pageBytes> bytes) {
        if(!RamFlash::taken()) { return false; }
        for(std::size_t i = 0; i != bytes.size(); ++i) {
            RamFlash::state->mem[page + i] &= bytes[i];
        }
        return true;
    }

    static bool eraseSector(std::uint32_t sector) {
        if(!RamFlash::taken()) { return false; }
        std::fill_n(RamFlash::state->mem.begin() + (std::size_t{sector} * RamFlash::sectorBytes),
                    RamFlash::sectorBytes,
                    std::byte{0xFF});
        return true;
    }

    [[nodiscard]] static bool outsideImage() { return true; }
};

using WifiSettingsCells = Kvasir::Flash::CellStore<RamRegion, WifiSettings::Stored>;

// The board's status LED class, as it is (it drives nothing but the chip's LED request). Down here because it wants
// the names above.
#include "StatusLed.hpp"
