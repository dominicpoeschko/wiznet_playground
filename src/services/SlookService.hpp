#pragma once
// slook: multicast service discovery (UDP 7331 on 239.255.13.37).
//
// The device is BOTH halves of the protocol, which is the point of running it
// here rather than another announce-only responder: it answers queries for the
// services it runs, and it can ask for services other hosts run ("slook find
// <pattern>" on the admin port). Nothing else in this firmware exercises the
// asking direction - mDNS only ever responds.
//
// It runs on the software stack, so it is identical on the wired and radio
// builds; the transport is whichever driver was compiled in.

#include <algorithm>
#include <array>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <kvasir/Net/LineCommandServer.hpp>
#include <kvasir/Net/NetStack.hpp>
#include <slook/kvasir_net.hpp>
#include <string_view>
#include <uc_log/uc_log.hpp>
#include <variant>

// What the device remembers about services OTHER hosts advertise. Deliberately
// not a slook::Service: that carries a 128-byte name and room for 16 addresses
// (~470 bytes each), and all the admin port ever reports is the name, the
// first address and the port.
struct DiscoveredService {
    std::array<char, 40>     name{};
    std::uint8_t             nameLen{0};
    std::array<std::byte, 4> ipv4{};
    bool                     haveIpv4{false};
    std::uint16_t            port{0};

    [[nodiscard]] std::string_view view() const { return {name.data(), nameLen}; }
};

// `Server` is a slook::KvasirNetServer bound to this device's stack. The
// advertised services are given to advertise() rather than being baked in, so
// this component knows nothing about which ports the application runs.
template<typename Eth, typename Server, std::size_t MaxAdvertised = 2, std::size_t MaxFound = 4>
class SlookService {
public:
    using time_point = typename Eth::Clock::time_point;

    struct Advertisement {
        std::string_view name;
        std::uint16_t    port{};
    };

    SlookService(Eth&             eth,
                 std::string_view hostname)
      : eth_{eth}
      , hostname_{hostname} {}

    // "<hostname><suffix>" on `port`. The names share the hostname prefix on
    // purpose: slook matches a trailing '#' as "starts with", so `rp2350#`
    // finds every service on every board on the LAN.
    bool advertise(std::string_view suffix,
                   std::uint16_t    port) {
        if(advertisedCount_ == advertised_.size()) { return false; }
        advertised_[advertisedCount_++] = Advertisement{suffix, port};
        return true;
    }

    // The group resets this on a link loss (ServiceGroup): the server's
    // socket and every discovery it answered belong to the old network.
    static constexpr bool resetOnLinkLoss = true;

    // Tick, not now: see Tick.hpp.
    template<typename TickT>
    void service(TickT const& tick) {
        auto const now = tick.now;
        if(!server_.started()) {
            if(!eth_.stack.host.hasIp()) { return; }
            // Retried on a timer, and reported ONCE per failing streak.
            //
            // Both halves of that are the point. The socket table is shared and
            // briefly full at start-up - DNS and SNTP take one each around an
            // exchange - so a first attempt failing is normal and giving up
            // would leave discovery dead for the whole boot. But retrying on
            // every pass with a log line each time is worse than the failure:
            // at ~2000 iterations a second that is a logging loop, and RTT
            // logging is slow enough to stall poll() - the same shape of stall
            // the control port's metrics dump is rate limited for.
            if(now < startAt_) { return; }
            startAt_ = now + startRetryInterval;
            if(server_.start()) {
                startFailed_ = false;
                UC_LOG_D("slook: joined {}:{}",
                         std::string_view{slook::defaultGroup},
                         slook::defaultPort);
            } else {
                if(!startFailed_) {
                    startFailed_ = true;
                    UC_LOG_C("slook: could not start (out of UDP sockets?), retrying");
                }
                return;
            }
        }

        server_.service();
        announce(now);
        search(now);

        if(server_.sendFailures() != 0 && !failuresReported_) {
            failuresReported_ = true;
            UC_LOG_D("slook: {} send failures", server_.sendFailures());
        }
    }

    // Start over after a link loss - the ServiceGroup calls this. slook holds a
    // UDP socket like everything else here, so it has to give it back: a
    // rebuild that called start() on a port still bound would get an empty
    // handle. The discovered services go too - those addresses were on the old
    // network.
    void reset() {
        server_.stop();
        announced_        = false;
        failuresReported_ = false;
        searching_        = false;
        foundCount_       = 0;
        startFailed_      = false;
        startAt_          = time_point{};
    }

    //   slook                -> state, counters, what we advertise, what we found
    //   slook find <pattern> -> start asking ("name#" is a prefix match, "#" is all)
    //   slook stop           -> stop asking
    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("slook")) { return false; }
        auto const sub = cmd.word(1);
        if(sub == "find") {
            auto const pattern = cmd.word(2);
            if(pattern.empty()) {
                out.putLine("usage: slook find <pattern>");
            } else {
                patternLength_ = std::min(pattern.size(), pattern_.size());
                std::copy_n(pattern.begin(), patternLength_, pattern_.begin());
                foundCount_ = 0;
                searching_  = true;
                searchAt_   = time_point{};   // ask on the next pass
                out.putLine("slook searching");
            }
        } else if(sub == "stop") {
            searching_ = false;
            out.putLine("slook stopped");
        } else if(!sub.empty()) {
            out.putLine("usage: slook [find <pattern>|stop]");
        } else {
            report(out);
        }
        return true;
    }

    static constexpr std::string_view usage() { return "slook [find <pattern>|stop]"; }

private:
    static constexpr auto announceInterval   = std::chrono::seconds{5};
    static constexpr auto searchInterval     = std::chrono::seconds{2};
    static constexpr auto startRetryInterval = std::chrono::seconds{1};

    // "<hostname><suffix>" written into caller-owned storage, because slook
    // takes a string_view and there is nowhere here to own a temporary.
    [[nodiscard]] std::string_view fullName(std::span<char>  into,
                                            std::string_view suffix) const {
        std::size_t n = 0;
        for(char const c : hostname_) {
            if(n < into.size()) { into[n++] = c; }
        }
        for(char const c : suffix) {
            if(n < into.size()) { into[n++] = c; }
        }
        return {into.data(), n};
    }

    // Retried on a timer rather than done once: the first pass normally
    // happens before DHCP has produced an address, and announce() deliberately
    // refuses to publish a service that carries none. Re-announcing costs
    // nothing once it has succeeded - slook only puts a Response on the wire
    // when the service differs from what it last published, so a DHCP renewal
    // that changes the address becomes a fresh announcement and one that does
    // not is silent.
    void announce(time_point now) {
        if(now < announceAt_) { return; }
        announceAt_ = now + announceInterval;

        bool everyOne = true;
        for(std::size_t index = 0; index < advertisedCount_; ++index) {
            std::array<char, slook::maxNameSize> nameBuffer{};
            everyOne = server_.announce(fullName(nameBuffer, advertised_[index].name),
                                        advertised_[index].port,
                                        slook::Protocol::tcp)
                    && everyOne;
        }
        if(everyOne && !announced_ && advertisedCount_ != 0) {
            announced_ = true;
            UC_LOG_D("slook: announcing {} service(s) as {}*", advertisedCount_, hostname_);
        }
    }

    // A search is a repeated question, not a subscription: the answer is a
    // datagram on a multicast group and may simply be lost, and a service that
    // appears later has nothing to respond to unless we ask again.
    void search(time_point now) {
        if(!searching_ || now < searchAt_) { return; }
        searchAt_ = now + searchInterval;
        (void)server_.findServices(
          std::string_view{pattern_.data(), patternLength_},
          [&](auto const& found, slook::Endpoint const&) { remember(found); });
    }

    template<typename Found>
    void remember(Found const& found) {
        std::string_view const name{found.name};
        // Same name seen again: refresh in place rather than filling the table
        // with duplicates, because every repeat of the query is answered again.
        std::size_t slot = foundCount_;
        for(std::size_t i = 0; i < foundCount_; ++i) {
            if(found_[i].view() == name) {
                slot = i;
                break;
            }
        }
        if(slot == found_.size()) { return; }
        if(slot == foundCount_) { ++foundCount_; }

        auto& entry   = found_[slot];
        entry         = DiscoveredService{};
        entry.nameLen = static_cast<std::uint8_t>(std::min(name.size(), entry.name.size()));
        std::copy_n(name.begin(), entry.nameLen, entry.name.begin());
        entry.port = found.port;
        for(auto const& address : found.addresses) {
            if(std::holds_alternative<slook::IPv4Address>(address)) {
                entry.ipv4     = std::get<slook::IPv4Address>(address);
                entry.haveIpv4 = true;
                break;
            }
        }
    }

    template<typename Writer>
    void report(Writer& out) {
        out.put("slook_started ");
        out.putUint(server_.started() ? 1U : 0U);
        out.put("\nslook_announced ");
        out.putUint(announced_ ? 1U : 0U);
        out.put("\nslook_received ");
        out.putUint(server_.received());
        out.put("\nslook_sent ");
        out.putUint(server_.sent());
        out.put("\nslook_send_failures ");
        out.putUint(server_.sendFailures());
        out.put("\nslook_searching ");
        out.putUint(searching_ ? 1U : 0U);
        out.put("\n");
        if(searching_) {
            out.put("slook_pattern ");
            out.put(std::string_view{pattern_.data(), patternLength_});
            out.put("\n");
        }
        for(std::size_t i = 0; i < advertisedCount_; ++i) {
            out.put("slook_advertise ");
            out.put(hostname_);
            out.put(advertised_[i].name);
            out.put(" ");
            out.putUint(advertised_[i].port);
            out.put("\n");
        }
        out.put("slook_found ");
        out.putUint(static_cast<std::uint32_t>(foundCount_));
        out.put("\n");
        for(std::size_t i = 0; i < foundCount_; ++i) {
            auto const& entry = found_[i];
            out.put("slook_service ");
            out.put(entry.view());
            out.put(" ");
            if(entry.haveIpv4) {
                out.putOctetsDec(entry.ipv4);
            } else {
                out.put("-");
            }
            out.put(" ");
            out.putUint(entry.port);
            out.put("\n");
        }
    }

    Eth&             eth_;
    std::string_view hostname_;
    Server           server_{eth_.stack};

    std::array<Advertisement, MaxAdvertised> advertised_{};
    std::size_t                              advertisedCount_{0};

    std::array<DiscoveredService, MaxFound> found_{};
    std::size_t                             foundCount_{0};

    std::array<char, slook::maxNameSize> pattern_{};
    std::size_t                          patternLength_{0};

    time_point announceAt_{};
    time_point searchAt_{};
    time_point startAt_{};
    bool       startFailed_{false};
    bool       announced_{false};
    bool       searching_{false};
    bool       failuresReported_{false};
};
