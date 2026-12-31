#pragma once
// WHEN the address servers should run on a radio: while this device IS the
// network, and never once it has merely joined somebody else's.
//
// This file is policy only. The servers themselves - DHCPv4, DHCPv6 and the
// router advertisement - are in AddressServers.hpp, because they are ordinary
// stack components that work the same way on either link and the wired build
// needs to be able to start them too (see the `dhcpd` admin command). Keeping
// them here is what left them untestable without a radio for so long.
//
// Serving the access point is a RUNTIME condition, not a compile-time one:
// both roles ship in the same firmware and the admin port switches between
// them, so these have to start when the AP actually comes up rather than when
// the image was built. Equally, they must STOP when it goes down - a DHCP
// server left running on a network we merely joined would hand out leases for
// somebody else's subnet.

#include "services/AddressServers.hpp"

template<typename Eth, typename Clock>
class ApServices {
public:
    using Config = typename AddressServers<Eth, Clock>::Config;

    // The servers are borrowed, not owned. main.cpp constructs one set for the
    // whole image: they are several hundred bytes of lease tables and two UDP
    // sockets, and a second copy that only the AP path can reach would spend
    // that RAM twice on a build where both this and the `dhcpd` command exist.
    ApServices(Eth&                   eth,
               AddressServers<Eth,
                              Clock>& servers,
               Config                 config)
      : servers_{servers}
      , eth_{eth}
      , config_{config} {}

    // Tick, not now: see Tick.hpp.
    template<typename TickT>
    void service(TickT const& tick) {
        if constexpr(!Eth::apRole) {
            return;
        } else {
            if(eth_.mode() != Eth::Mode::accessPoint) {
                servers_.stop();
                return;
            }
            if(!servers_.running()) { servers_.start(config_); }
            servers_.service(tick);
        }
    }

private:
    AddressServers<Eth, Clock>& servers_;
    Eth&                        eth_;
    Config                      config_;
};
