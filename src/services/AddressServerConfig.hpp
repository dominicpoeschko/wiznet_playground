#pragma once
// The pool the address servers hand out from.
//
// Its own header, and deliberately not a member of the AddressServers template,
// because ApplicationConfig.hpp has to name this type to supply the pool - and
// ApplicationConfig.hpp is what defines `Eth` in the first place. Pulling in
// AddressServers.hpp there instead drags DhcpServer/Dhcpv6Server into a header
// that the drivers themselves include, which is a cycle.

#include <cstdint>
#include <kvasir/Net/IpAddr.hpp>

struct AddressServerConfig {
    Kvasir::Net::Ipv4Address poolBase{};
    std::uint8_t             poolSize{};
    Kvasir::Net::Ipv6Address v6PoolBase;
    std::uint8_t             v6PoolSize{};
    Kvasir::Net::Ipv6Address v6Prefix;
};
