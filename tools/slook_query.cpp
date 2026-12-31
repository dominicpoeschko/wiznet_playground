// A slook speaker for the host, so the device's service discovery can be
// tested from the other side.
//
// slook is peer to peer: every speaker both answers queries for the services it
// runs and asks for services others run. The device does both (see
// src/services/SlookService.hpp), but with one board there is nobody to talk
// to - the admin port can show that it *sent* a query and nothing more. This
// tool is the other speaker.
//
//   slook_query find <pattern> [seconds] [interface-address]
//       Ask the group for <pattern> and print every answer. `name#` matches by
//       prefix, `#` matches everything. This proves the device ANSWERS.
//
//   slook_query advertise <name> <port> [seconds] [interface-address]
//       Advertise a service and stay up. While it runs, `slook find <name>` on
//       the device's admin port must find it. This proves the device ASKS.
//
// Built by scripts/net_services.py, which also drives both halves as a test.
// Standalone (slook and aglio are the sibling checkouts):
//
//   clang++ -std=c++23 -O1 -o slook_query tools/slook_query.cpp \
//     -I ../slook/src -I ../aglio/src \
//     -I build/_deps/glaze-src/include \
//     -I build/_deps/enchantum-src/include -lpthread

#include <charconv>
#include <chrono>
#include <cstdio>
#include <format>
#include <optional>
#include <slook/boost_asio.hpp>
#include <string>
#include <string_view>
#include <vector>

// slook's server logs through a policy type; this one goes to stderr so the
// findings on stdout stay machine readable. NOT in an anonymous namespace: it
// is a template argument of the reflected message types, and glaze's name
// lookup cannot see through internal linkage.
struct Log {
    template<typename... Ts>
    void operator()(std::format_string<Ts...> fmt,
                    Ts&&... ts) const {
        std::fputs(std::format(fmt, std::forward<Ts>(ts)...).c_str(), stderr);
        std::fputc('\n', stderr);
    }
};

namespace {

using Server = slook::AsioServer<Log>;

std::string to_text(slook::IPAddress const& address) {
    if(std::holds_alternative<slook::IPv4Address>(address)) {
        auto const& o = std::get<slook::IPv4Address>(address);
        return std::format("{}.{}.{}.{}",
                           std::to_integer<unsigned>(o[0]),
                           std::to_integer<unsigned>(o[1]),
                           std::to_integer<unsigned>(o[2]),
                           std::to_integer<unsigned>(o[3]));
    }
    auto const& o = std::get<slook::IPv6Address>(address);
    std::string text;
    for(std::size_t i = 0; i < o.size(); i += 2) {
        if(i != 0) { text += ':'; }
        text += std::format("{:02x}{:02x}",
                            std::to_integer<unsigned>(o[i]),
                            std::to_integer<unsigned>(o[i + 1]));
    }
    return text;
}

void usage() {
    std::fputs(
      "usage: slook_query find <pattern> [seconds]\n"
      "       slook_query advertise <name> <port> [seconds]\n",
      stderr);
}

int seconds_or(std::string_view text,
               int              fallback) {
    int value = fallback;
    if(!text.empty()) { std::from_chars(text.data(), text.data() + text.size(), value); }
    return value;
}

}   // namespace

int main(int    argc,
         char** argv) {
    std::vector<std::string_view> const args{argv + 1, argv + argc};
    if(args.size() < 2) {
        usage();
        return 2;
    }

    // The last argument names WHICH link to speak on. Without it asio picks the
    // default route's interface, which on a machine with a test network on a
    // second port is the wrong one - and a multicast group joined on the wrong
    // interface is silent in exactly the way a broken device is.
    std::optional<boost::asio::ip::address> interface_address;
    std::string_view const                  last = args.back();
    if(args.size() >= 3 && last.find('.') != std::string_view::npos) {
        boost::system::error_code ec;
        auto const                parsed = boost::asio::ip::make_address(std::string{last}, ec);
        if(!ec) { interface_address = parsed; }
    }

    boost::asio::io_context ioc;
    auto                    server
      = std::make_shared<Server>(ioc, slook::defaultPort, slook::defaultGroup, interface_address);
    server->start();

    int found      = 0;
    int stop_after = 5;

    if(args[0] == "find") {
        stop_after = seconds_or(args.size() > 2 ? args[2] : std::string_view{}, 5);
        // Asked repeatedly rather than once: the query is a
        // multicast datagram, the answer one to this program's own port, and either may simply be lost.
        server->findServices(std::string{args[1]},
                             [&](Server::Service const& service, slook::Endpoint const&) {
                                 ++found;
                                 std::string addresses;
                                 for(auto const& address : service.addresses) {
                                     if(!addresses.empty()) { addresses += ','; }
                                     addresses += to_text(address);
                                 }
                                 std::printf("service %s %s %u %s\n",
                                             service.name.c_str(),
                                             addresses.empty() ? "-" : addresses.c_str(),
                                             static_cast<unsigned>(service.port),
                                             service.protocol == slook::Protocol::tcp ? "tcp"
                                                                                      : "udp");
                                 std::fflush(stdout);
                             });
    } else if(args[0] == "advertise") {
        if(args.size() < 3) {
            usage();
            return 2;
        }
        stop_after = seconds_or(args.size() > 3 ? args[3] : std::string_view{}, 20);

        Server::Service service{};
        service.name     = std::string{args[1]};
        service.port     = static_cast<std::uint16_t>(seconds_or(args[2], 0));
        service.protocol = slook::Protocol::tcp;
        // A service with no address tells a client a name and a port it has no
        // way to reach, so every local IPv4 address goes in.
        for(auto const& address : slook::localIpv4Addresses()) {
            if(address.is_loopback()) { continue; }
            auto const         bytes = address.to_v4().to_bytes();
            slook::IPv4Address octets{};
            for(std::size_t i = 0; i < octets.size(); ++i) {
                octets[i] = static_cast<std::byte>(bytes[i]);
            }
            service.addresses.push_back(octets);
        }
        server->addService(service);
        std::printf("advertising %s on port %u for %d s\n",
                    service.name.c_str(),
                    static_cast<unsigned>(service.port),
                    stop_after);
        std::fflush(stdout);
    } else {
        usage();
        return 2;
    }

    boost::asio::steady_timer deadline{ioc, std::chrono::seconds{stop_after}};
    deadline.async_wait([&](auto const&) { ioc.stop(); });
    ioc.run();

    if(args[0] == "find") {
        std::printf("found %d\n", found);
        return found > 0 ? 0 : 1;
    }
    return 0;
}
