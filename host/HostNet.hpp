#pragma once
// The network configuration of the Linux builds and their link: a file descriptor (kvasir_devices' FdLink) with the
// W5500 board's traits. Platform.hpp and dual/Platform.hpp stand on it; each includes it after its `Clock`.
#include "NetTraitsWired.hpp"
#include "services/AddressServerConfig.hpp"

#include <kvasir/Net/NetTraits.hpp>
#include <kvasir/Net/drivers/Linux/FdLink.hpp>
#include <string_view>

using Kvasir::Net::operator""_mac;
using Kvasir::Net::operator""_ip;
using Kvasir::Net::operator""_gateway;
using Kvasir::Net::operator""_subnet_mask;

struct HostNetCfg {
    // The W5500 board's traits, the struct itself: a limit one of the device suites finds here is the limit it
    // finds on the board.
    using Traits = WiredNetTraits;

    static constexpr Kvasir::Net::MacAddress mac = "02:00:00:00:00:02"_mac;

    static constexpr std::string_view hostname = "host-wiznet";

    static constexpr bool enableDhcpv6 = true;

    static constexpr auto dhcpdConfig() {
        return AddressServerConfig{.poolBase   = "192.0.2.200"_ip,
                                   .poolSize   = 8,
                                   .v6PoolBase = Kvasir::Net::Ipv6Address{"2001:db8:0:2::100"},
                                   .v6PoolSize = 8,
                                   .v6Prefix   = Kvasir::Net::Ipv6Address{"2001:db8:0:2::"}};
    }
};

// As the board: its address from a DHCP server.
struct HostDhcpNetCfg : HostNetCfg {
    static constexpr Kvasir::Net::DhcpIpConfig ipConfig{};
};

namespace HW { [[nodiscard]] Kvasir::Net::SecretKey harvestEntropy(); }   // namespace HW
