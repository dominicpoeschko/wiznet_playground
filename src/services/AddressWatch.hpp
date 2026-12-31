#pragma once
// Watches the host's addresses appear and does the two things that have to
// happen exactly once per address: say so in the log, and join the multicast
// groups the application serves.
//
// The joins are the part that is not cosmetic. They used to hang off the same
// one-shot latches as the log lines, so after a link cycle the device silently
// left both groups and never rejoined - multicast tests then failed with
// nothing in the log to explain it. reset() re-arms all of it together.

#include <chrono>
#include <kvasir/Net/Address.hpp>
#include <kvasir/Net/IpAddr.hpp>
#include <kvasir/Net/NetStack.hpp>
#include <kvasir/Net/Tick.hpp>
#include <uc_log/uc_log.hpp>

template<typename Eth>
class AddressWatch {
    using Clock      = typename Eth::Clock;
    using time_point = typename Clock::time_point;

public:
    // How often a global address is looked for while there is none. That question walks the host's address table, and
    // on a network without a router its answer stays no for as long as the device runs; the others read a flag. Behind
    // it hangs a log line, nothing the network waits for.
    static constexpr std::chrono::milliseconds globalLook{100};

    AddressWatch(Eth&                     eth,
                 Kvasir::Net::Ipv4Address v4Group,
                 Kvasir::Net::Ipv6Address v6Group)
      : eth_{eth}
      , v4Group_{v4Group}
      , v6Group_{v6Group} {}

    // The group resets this on a link loss (ServiceGroup) - a new link is a
    // new set of addresses to report.
    static constexpr bool resetOnLinkLoss = true;

    // Tick, not now: see Tick.hpp.
    void service(Kvasir::Net::Tick<Clock> const& tick) {
        if(!haveV4_ && eth_.host.hasIp()) {
            haveV4_ = true;
            UC_LOG_D("DHCP lease: {}", eth_.host.ip);
            eth_.joinMulticast(v4Group_);
            UC_LOG_D("joined UDP multicast {}", v4Group_);
        }
        if(!haveV6LinkLocal_ && eth_.host.hasV6()) {
            haveV6LinkLocal_ = true;
            UC_LOG_D("IPv6 link-local: {}", eth_.host.v6LinkLocal);
            eth_.joinMulticast(v6Group_);
            UC_LOG_D("joined UDP multicast {}", v6Group_);
        }
        if(!haveV6Global_ && tick.now >= nextGlobalLook_) {
            nextGlobalLook_ = tick.now + globalLook;
            if(eth_.host.v6HasGlobal()) {
                haveV6Global_ = true;
                UC_LOG_D("IPv6 global (SLAAC): {}", eth_.host.v6Global());
            }
        }
        if(!haveV6Dhcp_ && eth_.host.v6HasDhcp) {
            haveV6Dhcp_ = true;
            UC_LOG_D("IPv6 (DHCPv6): {}", eth_.host.v6Dhcp);
        }
    }

    void reset() {
        haveV4_          = false;
        haveV6LinkLocal_ = false;
        haveV6Global_    = false;
        haveV6Dhcp_      = false;
        nextGlobalLook_  = time_point{};
    }

private:
    Eth&                     eth_;
    Kvasir::Net::Ipv4Address v4Group_;
    Kvasir::Net::Ipv6Address v6Group_;

    bool haveV4_{false};
    bool haveV6LinkLocal_{false};
    bool haveV6Global_{false};
    bool haveV6Dhcp_{false};

    time_point nextGlobalLook_{};
};

template<typename Eth>
AddressWatch(Eth&,
             Kvasir::Net::Ipv4Address,
             Kvasir::Net::Ipv6Address) -> AddressWatch<Eth>;
