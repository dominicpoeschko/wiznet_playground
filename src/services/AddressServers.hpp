#pragma once
// The address servers - DHCPv4, DHCPv6 and the router advertisement - as a
// MECHANISM, with no opinion about when they should be running.
//
// They used to live inside ApServices, which decides that question for the
// radio: run while we are the access point, stop when we are not. That is the
// right policy for a radio and it is the only policy there was, so on the wired
// board these three components were never constructed at all - `ApServices` sits
// behind `#ifdef USE_CYW43` in main.cpp.
//
// The cost of that was not obvious until someone counted: DhcpServer and
// Dhcpv6Server have the worst bug history in the stack - a server that had never
// handed out a lease, a v6 pool that wrapped onto the subnet-router anycast
// address, an unauthenticated RELEASE, an over-long DUID that burned a lease -
// and every one of those was found by READING the code, because running it
// needed a radio, a second board and a station willing to join.
//
// So the policy is split from the mechanism. ApServices keeps the radio policy
// and calls this. The wired build constructs this directly and the `dhcpd`
// admin command starts it, which makes the servers testable over a wire from an
// ordinary host - see scripts/net_dhcp_server.py.
//
// Nothing here is radio-specific: the servers are ordinary stack components
// bound to ordinary UDP sockets, and they behave the same way on either link.

#include "services/AddressServerConfig.hpp"

#include <cstddef>
#include <cstdint>
#include <kvasir/Net/DhcpServer.hpp>
#include <kvasir/Net/Dhcpv6Server.hpp>
#include <kvasir/Net/IpAddr.hpp>

template<typename Eth, typename Clock>
class AddressServers {
public:
    using Config = AddressServerConfig;

    explicit AddressServers(Eth& eth) : eth_{eth} {}

    [[nodiscard]] bool running() const { return dhcp_.running; }

    // Started AND actually bound. Reported separately because the difference is
    // a real state a device gets stuck in: with the service socket pool full,
    // both servers report `running` while every request on the link falls
    // through to `udp_dropped_no_socket`. That happened here the first time
    // these were started on the wired board.
    [[nodiscard]] bool listening() const { return dhcp_.listening(); }

    [[nodiscard]] bool v6Listening() const { return dhcpv6_.listening(); }

    [[nodiscard]] Config const& config() const { return config_; }

    void start(Config config) {
        if(dhcp_.running) { stop(); }
        config_ = config;

        dhcp_.start({.poolBase = config_.poolBase, .poolSize = config_.poolSize});
        dhcpv6_.start({.poolBase = config_.v6PoolBase, .poolSize = config_.v6PoolSize});

        // DHCPv6 is addressed to All_DHCP_Relay_Agents_and_Servers, and a
        // server that has not joined the group simply never sees a SOLICIT.
        eth_.joinMulticast(Kvasir::Net::Ipv6Address{"ff02::1:2"});

        // Announce ourselves as the IPv6 router: clients SLAAC from the prefix
        // and, with Managed/Other set, also consult our DHCPv6.
        eth_.stack.advertiser.start({
          .prefix  = config_.v6Prefix,
          .managed = true,
          .other   = true,
        });
    }

    void stop() {
        if(!dhcp_.running) { return; }
        dhcp_.stop();
        dhcpv6_.stop();
        eth_.stack.advertiser.stop();
    }

    // Tick, not now: see Tick.hpp.
    template<typename TickT>
    void service(TickT const& tick) {
        if(!dhcp_.running) { return; }
        dhcp_.service(tick);
        dhcpv6_.service(tick);
    }

    // Lease accounting, for the admin port's `dhcpd` status line. Counted
    // rather than exposed as a container: a test wants to know whether the pool
    // is filling up, not which addresses are in it.
    [[nodiscard]] std::size_t leasesInUse(typename Clock::time_point now) const {
        return dhcp_.leases.usedCount(now);
    }

    [[nodiscard]] std::size_t v6LeasesInUse(typename Clock::time_point now) const {
        return dhcpv6_.leases.usedCount(now);
    }

private:
    Eth&   eth_;
    Config config_{};

    Kvasir::Net::DhcpServer<typename Eth::Stack>   dhcp_{eth_.stack};
    Kvasir::Net::Dhcpv6Server<typename Eth::Stack> dhcpv6_{eth_.stack};
};
