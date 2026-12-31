#pragma once
// `services` - one machine-readable line per thing the device runs, so a host
// test can assert on every service instead of on the two that happen to answer
// on a socket.
//
// This exists because of a real failure: slook stopped starting on the wired
// board (its UDP socket budget was one short) and NOTHING noticed. The suites
// tested TCP, UDP, ICMP and ARP - all of which kept working perfectly - while
// name resolution, time and discovery were simply absent. A service that cannot
// be asked "are you up?" is a service that fails silently, and the only place
// that knows the answer is the device.
//
// Every value here is either a state the host cannot observe from outside (did
// DNS resolve? is PTP synchronised?) or one it can cross-check against its own
// (the unix time SNTP settled on). See scripts/net_services.py, which asserts
// on all of them.
//
// Two lookups can be started from here, and the caller picks which: `services
// resolve` asks the unicast resolver (DnsClient), `services mdns` the mDNS
// querier (Mdns.hpp's MdnsQuerier: a name in ".local.", RFC 6762 section 3).
// Nothing routes a ".local" name by itself - the stack leaves that choice to
// whoever asks. `services mdns` takes a slot of its own for each lookup, as many
// as the querier has (ServiceSizing::mdnsQueries), so a second lookup can start
// while the first is still out; one still out is never cancelled for it.

#include <algorithm>
#include <array>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <kvasir/Net/AddressText.hpp>
#include <kvasir/Net/Dns.hpp>
#include <kvasir/Net/LineCommandServer.hpp>
#include <kvasir/Net/Mdns.hpp>
#include <optional>
#include <string_view>
#include <type_traits>

template<typename Eth, typename HostServices>
class ServicesCommand {
public:
    using Clock = typename Eth::Clock;

    ServicesCommand(Eth&          eth,
                    HostServices& services)
      : eth_{eth}
      , services_{services} {}

    // Called every pass: a lookup started by `services resolve` or `services
    // mdns` finishes asynchronously, and its answer has to be collected before
    // the slot can be reported and returned.
    // Tick, not now: see Tick.hpp.
    template<typename TickT>
    void service(TickT const& /* tick */) {
        dns_.collect();
        if constexpr(withMdns) {
            for(auto& lookup : mdns_) { lookup.collect(); }
        }
    }

    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("services")) { return false; }

        // Two subcommands, both there so a host test can WATCH the device do
        // the thing rather than take its word for it: `resolve` makes a DNS
        // query happen now, `sntp` makes a time query happen now, and both are
        // visible on the wire while the test is capturing.
        auto const sub = cmd.word(1);
        if(sub == "resolve") {
            auto const name = cmd.word(2);
            if(name.empty()) {
                out.putLine("usage: services resolve <name>");
                return true;
            }
            out.putLine(dns_.start(services_.dns(), name, false) ? "resolving" : "no query slot");
            return true;
        }
        if(sub == "mdns") {
            // `services mdns <name>.local [6]`: the A record (the AAAA one with
            // `6`) of a name another host on the link answers for, asked with
            // RFC 6762 section 5.1's one-shot query. Reported as mdns_query<slot>_*.
            auto const name = cmd.word(2);
            if(name.empty()) {
                out.putLine("usage: services mdns <name>.local [6]");
                return true;
            }
            if constexpr(withMdns) {
                // Refused by the querier too (an invalid handle); said apart from
                // a busy slot here, so that a caller knows to ask the resolver.
                auto const encoded = Kvasir::Net::DnsName::fromText(name);
                if(!encoded || !Kvasir::Net::mdns::inLocal(*encoded)) {
                    out.putLine("not a .local name: ask `services resolve`");
                    return true;
                }
                // A slot of its own, one whose lookup has ended: two can be out at once (as many as the
                // querier has, ServiceSizing::mdnsQueries), and none still out is cancelled for another.
                auto const free
                  = std::ranges::find_if(mdns_, [](auto const& slot) { return !slot.lookup; });
                bool const wantV6 = cmd.word(3) == "6";
                out.putLine(free != mdns_.end()
                                && free->start(services_.mdnsResolver(), name, wantV6)
                              ? "resolving"
                              : "no query slot");
            } else {
                out.putLine(
                  "mdns querier not compiled in (set services.mdnsQueries in the traits)");
            }
            return true;
        }
        if(sub == "sntp") {
            // `services sntp` asks the current server now; `services sntp <ip>
            // [port]` points it at a test server first. Pointing it somewhere
            // is what makes the client testable end to end: the host can then
            // serve a time it CHOSE and check the device reports exactly that,
            // which no amount of watching a public server can prove.
            if(auto const where = cmd.word(2); !where.empty()) {
                auto const address = parseIpv4(where);
                if(!address) {
                    out.putLine("usage: services sntp [<ip> [port]]");
                    return true;
                }
                services_.useTimeServer(Kvasir::Net::IpAddr{*address}, portOr(cmd.word(3), 123));
            }
            out.putLine(services_.queryTimeNow() ? "sntp query sent" : "sntp not ready");
            return true;
        }
        if(sub == "dns") {
            // Same idea for the resolver: point it at a host that will answer
            // with a KNOWN address.
            // A server named here is the ONE the resolver asks from then on
            // (HostServices::useDnsServer): the network's own is not put back
            // behind the test's back. `auto` gives the choice up again.
            // Nothing, or not a dotted quad: from_text says nullopt to both.
            if(cmd.word(2) == "auto") {
                services_.followNetworkDnsServers();
                out.putLine("dns server: the network's");
            } else if(auto const address = parseIpv4(cmd.word(2)); !address) {
                out.putLine("usage: services dns <ip> [port] | auto");
            } else {
                services_.useDnsServer(Kvasir::Net::IpAddr{*address}, portOr(cmd.word(3), 53));
                out.putLine("dns server set");
            }
            return true;
        }

        auto const& mdns = services_.mdns();
        out.put("mdns_started ");
        out.putUint(mdns.started() ? 1U : 0U);
        out.put("\nmdns_conflict ");
        out.putUint(mdns.conflictDetected() ? 1U : 0U);

        // The resolver: whether it has a server at all, what that server is,
        // and whether the name it was asked for actually came back. "Configured
        // but never resolving" and "no resolver" look identical from outside.
        out.put("\ndns_started ");
        out.putUint(services_.resolverStarted() ? 1U : 0U);
        out.put("\ndns_server ");
        out.putOctetsDec(eth_.stack.host.dnsServer.octets);
        out.put("\ndns_name ");
        out.put(services_.timeServerName());
        out.put("\ndns_resolved ");
        out.putUint(services_.timeServerResolved() ? 1U : 0U);

        // SNTP. The unix time is the cross-check: the host knows what it should
        // be to within a second or two.
        auto const& sntp = services_.sntp();
        out.put("\nsntp_configured ");
        out.putUint(sntp.configured() ? 1U : 0U);
        out.put("\nsntp_server ");
        out.putOctetsDec(sntp.server().v4().octets);
        out.put(" ");
        out.putUint(sntp.serverPort());
        if(auto const sample = sntp.last()) {
            out.put("\nsntp_stratum ");
            out.putUint(sample->stratum);
            out.put("\nsntp_unix_s ");
            out.putUint(static_cast<std::uint32_t>(std::chrono::duration_cast<std::chrono::seconds>(
                                                     sample->serverTime.time_since_epoch())
                                                     .count()));
            out.put("\nsntp_round_trip_ms ");
            out.putUint(static_cast<std::uint32_t>(sample->roundTrip.count()));
            // The offset and the local clock it was measured against, in
            // seconds: server == local + offset must hold. Reported so the
            // host suite can check the one output nothing on the device
            // consumes (audit 2026-08-21, H9).
            out.put("\nsntp_offset_s ");
            out.putInt64(std::chrono::duration_cast<std::chrono::seconds>(sample->offset).count());
            out.put("\nsntp_local_s ");
            out.putInt64(
              std::chrono::duration_cast<std::chrono::seconds>(sample->local.time_since_epoch())
                .count());
            out.put("\nsntp_samples 1");
        } else {
            out.put("\nsntp_samples 0");
        }

        // PTP. `synchronized` is time-dependent - a master that stopped talking
        // leaves the last sample in place - so both are reported.
        auto const& ptp = services_.ptp();
        out.put("\nptp_started ");
        out.putUint(ptp.started() ? 1U : 0U);
        out.put("\nptp_synced ");
        out.putUint(ptp.synchronized(Eth::Clock::now()) ? 1U : 0U);
        if(auto const sample = ptp.last()) {
            out.put("\nptp_offset_us ");
            out.putInt(static_cast<std::int32_t>(
              std::chrono::duration_cast<std::chrono::microseconds>(sample->offsetFromMaster)
                .count()));
            out.put("\nptp_path_delay_us ");
            out.putInt(static_cast<std::int32_t>(
              std::chrono::duration_cast<std::chrono::microseconds>(sample->pathDelay).count()));
            // The sequence number of the exchange this sample came from. A
            // host test needs it to tell a fresh measurement from the previous
            // one still sitting in `last()`, which otherwise reads as "the
            // device did not react" when it simply had not measured yet.
            out.put("\nptp_seq ");
            out.putUint(sample->sequence);
            out.put("\nptp_samples 1");
        } else {
            out.put("\nptp_samples 0");
        }

        // The on-demand lookups, each once asked for: dns_query_* and
        // mdns_query<slot>_*. The status is the DnsStatus enum: 0 idle, 1
        // pending, 2 resolved, and the failures above that (see Dns.hpp).
        dns_.report(out, "\ndns_query", std::nullopt);
        if constexpr(withMdns) {
            for(std::uint32_t slot = 0; slot < mdns_.size(); ++slot) {
                mdns_[slot].report(out, "\nmdns_query", slot);
            }
        }

        out.put("\n");
        return true;
    }

    static constexpr std::string_view usage() {
        return "services [resolve <name>|mdns <name>.local [6]|dns <ip> [port]|sntp [<ip> [port]]]";
    }

private:
    // The traits build a querier (ServiceSizing::mdnsQueries above zero): HostServices hands it out.
    static constexpr bool withMdns = requires(HostServices& host) { host.mdnsResolver(); };

    // One lookup asked for from the admin port and collected by service(): the
    // name, how it ended and the address. The name is owned, not a view: the
    // command line lives in the server's input buffer, which is overwritten by
    // the next command.
    template<typename Lookup>
    struct OnDemand {
        Lookup                 lookup{};
        Kvasir::Net::IpAddr    address{};
        std::array<char, 64>   name{};
        std::size_t            nameLength{0};
        Kvasir::Net::DnsStatus lastStatus{Kvasir::Net::DnsStatus::idle};
        bool                   haveAnswer{false};

        // The slot of the previous lookup goes back first, or each command
        // would keep one of the resolver's few.
        template<typename Resolver>
        bool start(Resolver&        resolver,
                   std::string_view text,
                   bool             wantV6) {
            lookup.reset();
            haveAnswer = false;
            lastStatus = Kvasir::Net::DnsStatus::idle;
            nameLength = std::min(text.size(), name.size());
            std::copy_n(text.begin(), nameLength, name.begin());
            lookup = resolver.lookup(text, wantV6);
            return static_cast<bool>(lookup);
        }

        void collect() {
            if(!lookup.done()) { return; }
            if(auto const answer = lookup.address()) {
                address    = *answer;
                haveAnswer = true;
            }
            lastStatus = lookup.status();
            lookup.reset();
        }

        // `<prefix>[<slot>]_name`, `..._status` and, once resolved, `..._addr`
        // - nothing before the first lookup.
        template<typename Writer>
        void report(Writer&                      out,
                    std::string_view             prefix,
                    std::optional<std::uint32_t> slot) const {
            if(nameLength == 0) { return; }
            auto const key = [&](std::string_view field) {
                out.put(prefix);
                if(slot) { out.putUint(*slot); }
                out.put(field);
            };
            key("_name ");
            out.put(std::string_view{name.data(), nameLength});
            key("_status ");
            out.putUint(
              static_cast<std::uint32_t>(lookup ? Kvasir::Net::DnsStatus::pending : lastStatus));
            if(haveAnswer) {
                std::array<char, Kvasir::Net::ipv6TextSize> text{};
                key("_addr ");
                out.put(Kvasir::Net::toText(address, text));
            }
        }
    };

    struct NoMdns {};

    // Dotted quad, or nothing. Ipv4Address::from_text is the checked parser
    // for text off the network; the literal constructor asserts instead, and
    // this file used to carry its own parser to avoid it.
    static std::optional<Kvasir::Net::Ipv4Address> parseIpv4(std::string_view text) {
        return Kvasir::Net::Ipv4Address::fromText(text);
    }

    static std::uint16_t portOr(std::string_view text,
                                std::uint16_t    fallback) {
        std::uint32_t value = 0;
        if(text.empty()) { return fallback; }
        for(char const c : text) {
            if(c < '0' || c > '9') { return fallback; }
            value = value * 10 + static_cast<std::uint32_t>(c - '0');
            if(value > 65535) { return fallback; }
        }
        return value == 0 ? fallback : static_cast<std::uint16_t>(value);
    }

    Eth&                                    eth_;
    HostServices&                           services_;
    OnDemand<typename HostServices::Lookup> dns_{};
    // One a querier slot: each lookup reported until its slot is asked for again.
    [[no_unique_address]] std::conditional_t<
      withMdns,
      std::array<OnDemand<typename HostServices::MdnsLookup>, HostServices::Traits::mdnsQueries>,
      NoMdns> mdns_{};
};

template<typename Eth,
         typename HostServices>
ServicesCommand(Eth&,
                HostServices&) -> ServicesCommand<Eth,
                                                  HostServices>;
