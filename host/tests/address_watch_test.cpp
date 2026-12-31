// src/services/AddressWatch.hpp on a made-up clock: each address is reported once and its group joined once, a link
// loss starts that anew, and the walk over the address table is made ten times a second at most.
#include "services/AddressWatch.hpp"

#include <chrono>
#include <cstdio>
#include <kvasir/Net/Address.hpp>
#include <kvasir/Net/IpAddr.hpp>
#include <kvasir/Net/Tick.hpp>
#include <string_view>

namespace {

using namespace std::chrono_literals;
using Kvasir::Net::Ipv4Address;
using Kvasir::Net::Ipv6Address;

int failures = 0;

void check(bool             ok,
           std::string_view what) {
    if(!ok) {
        ++failures;
        std::printf("FAIL %.*s\n", static_cast<int>(what.size()), what.data());
    }
}

// The questions AddressWatch puts to a host, and how often it puts the one that walks the address table. What it only
// logs is not asked for here: the tests' uc_log evaluates no argument.
struct FakeHost {
    Ipv4Address ip{};
    Ipv6Address v6LinkLocal{};
    Ipv6Address global{};
    Ipv6Address v6Dhcp{};
    bool        v6HasDhcp{false};
    mutable int walks{0};

    [[nodiscard]] bool hasIp() const { return ip != Ipv4Address{}; }

    [[nodiscard]] bool hasV6() const { return !v6LinkLocal.isUnspecified(); }

    [[nodiscard]] bool v6HasGlobal() const {
        ++walks;
        return !global.isUnspecified();
    }
};

struct FakeEth {
    using Clock = std::chrono::steady_clock;

    FakeHost host{};
    int      joined4{0};
    int      joined6{0};

    void joinMulticast(Ipv4Address) { ++joined4; }

    void joinMulticast(Ipv6Address) { ++joined6; }
};

struct Bench {
    FakeEth               eth{};
    AddressWatch<FakeEth> watch{eth, Ipv4Address{"239.6.7.8"}, Ipv6Address{"ff02::6:7708"}};

    FakeEth::Clock::time_point now{1h};

    // A pass a millisecond, `time` long. How often the table was walked in it.
    int run(std::chrono::milliseconds time) {
        int const before = eth.host.walks;
        for(auto left = time; left > 0ms; left -= 1ms) {
            watch.service({.now = now});
            now += 1ms;
        }
        return eth.host.walks - before;
    }
};

void testTheGroupsAreJoinedAtOnce() {
    Bench b;
    (void)b.run(50ms);
    check(b.eth.joined4 == 0 && b.eth.joined6 == 0, "without an address nothing is joined");
    b.eth.host.ip          = Ipv4Address{"192.0.2.50"};
    b.eth.host.v6LinkLocal = Ipv6Address{"fe80::50"};
    (void)b.run(1ms);
    check(b.eth.joined4 == 1 && b.eth.joined6 == 1,
          "both groups joined in the pass that sees the addresses");
    (void)b.run(500ms);
    check(b.eth.joined4 == 1 && b.eth.joined6 == 1, "and once");
}

void testTheTableIsWalkedTenTimesASecond() {
    Bench b;
    check(b.run(1ms) == 1, "the first pass looks for a global address");
    check(b.run(99ms) == 0, "the next 99 ms do not");
    check(b.run(1000ms) == 10, "ten looks a second while there is none");
    b.eth.host.global = Ipv6Address{"2001:db8::50"};
    check(b.run(100ms) == 1, "one that comes is seen within the interval");
    check(b.run(1000ms) == 0, "and not looked for again");
}

void testALinkLossStartsAnew() {
    Bench b;
    b.eth.host.ip          = Ipv4Address{"192.0.2.50"};
    b.eth.host.v6LinkLocal = Ipv6Address{"fe80::50"};
    (void)b.run(1ms);   // looked for a global address, in vain: the next look is 100 ms away
    b.eth.host.global = Ipv6Address{"2001:db8::50"};
    b.watch.reset();
    check(b.run(1ms) == 1, "the first pass after a link loss looks at once");
    check(b.eth.joined4 == 2 && b.eth.joined6 == 2, "and joins the groups again");
    check(b.run(300ms) == 0, "the address it found is reported once");
    b.watch.reset();
    check(b.run(1ms) == 1, "reported again after the next link loss");
}

}   // namespace

int main() {
    testTheGroupsAreJoinedAtOnce();
    testTheTableIsWalkedTenTimesASecond();
    testALinkLossStartsAnew();
    if(failures == 0) { std::puts("address_watch_test: ok"); }
    return failures == 0 ? 0 : 1;
}
