#pragma once
// The admin commands that belong to the device as a whole rather than to one
// service. Services that have something to report (the TCP sink's digest,
// slook's discoveries) answer for themselves - see their own headers.
//
// Each of these is a handler in the sense LineCommandServer.hpp describes:
// `command()` returns true if it recognised the line, and `usage()` is its one
// line of the usage reply.

#include "StackReport.hpp"
#include "services/ApiMode.hpp"

#include <Platform.hpp>
#include <chip/rp_common/BootromReboot.hpp>
#include <chrono>
#include <cmake_git_version/version.hpp>
#include <cstdint>
#include <kvasir/Net/AddressText.hpp>
#include <kvasir/Net/FaultInjection.hpp>
#include <kvasir/Net/LineCommandServer.hpp>
#include <limits>
#include <optional>
#include <string_view>
#include <uc_log/uc_log.hpp>

// `api` reports, `api copy` / `api nocopy` switch. Switching mid-connection is
// safe: every service reads the mode at the top of its own service pass.
class ApiCommand {
public:
    [[nodiscard]] ApiMode mode() const { return mode_; }

    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("api")) { return false; }
        auto const wanted = cmd.word(1);
        if(wanted == "copy") {
            mode_ = ApiMode::copy;
        } else if(wanted == "nocopy" || wanted == "zerocopy") {
            mode_ = ApiMode::zerocopy;
        } else if(!wanted.empty()) {
            out.putLine("usage: api [copy|nocopy]");
            return true;
        }
        out.put("api ");
        out.putLine(toString(mode_));
        UC_LOG_D("admin: api mode is {}", toString(mode_));
        return true;
    }

    static constexpr std::string_view usage() { return "api [copy|nocopy]"; }

private:
    ApiMode mode_{ApiMode::zerocopy};
};

// `status`: who and where this device is. Identity is in here so that a test
// script never has to GUESS which board it is talking to - both boards used to
// default to the wired one's MAC and hostname, which produced two false FAILs
// that looked exactly like a broken stack.
// `Role` is a callable returning what to print for "role" - a constant on the
// wired board, the radio's current mode on the other.
template<typename Eth, typename Role>
class StatusCommand {
public:
    StatusCommand(Eth&              eth,
                  ApiCommand const& api,
                  std::string_view  hostname,
                  Role              role)
      : eth_{eth}
      , api_{api}
      , hostname_{hostname}
      , role_{role} {}

    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("status")) { return false; }
        out.put("ipv4 ");
        out.putOctetsDec(eth_.host.ip.octets);
        out.put("\nrole ");
        out.putLine(role_());
        out.put("api ");
        out.putLine(toString(api_.mode()));
        // The stack high-water mark, on the wire.
        //
        // It has always been in the boot log, which means reading it needs a
        // J-Link attached - the exact problem this port was created to solve
        // ("pulling counters out of the RTT log means a test script needs a
        // J-Link"). Nothing could assert on it, and it grew 62 % in one
        // afternoon when the provisioning portal's buffers landed on the stack
        // without a single test noticing.
        out.putMetric("", "stack_used", static_cast<std::uint32_t>(HW::StackReport::used()));
        out.putMetric("",
                      "stack_capacity",
                      static_cast<std::uint32_t>(HW::StackReport::capacity()));
        out.put("mac ");
        out.putOctetsHex(eth_.host.mac.octets);
        out.put("\nhostname ");
        out.put(hostname_);
        // The IPv6 identity, in full.
        //
        // Every one of these was previously invisible from outside, so a host
        // test could only INFER what the device thought it had by pinging
        // addresses and watching what answered - which cannot distinguish "the
        // address is not configured" from "it is configured but the reply
        // cannot be routed back". Those two look identical from the wire and
        // have completely different causes; telling them apart is what this
        // exists for.
        {
            std::array<char, 48> text{};
            out.put("\nv6_link_local ");
            out.put(Kvasir::Net::toText(eth_.host.v6LinkLocal, text));
            out.put("\nv6_global ");
            out.put(eth_.host.v6HasGlobal() ? Kvasir::Net::toText(eth_.host.v6Global(), text)
                                            : std::string_view{"none"});

            // Every autoconfigured address with its state, because "the global
            // address" is no longer one thing: RFC 4862 renumbering deliberately
            // holds a deprecated address and a preferred one at the same time,
            // and a test that could only see the winner could not tell a
            // completed renumbering from one that never started.
            for(auto const& entry : eth_.host.v6Addresses) {
                if(!entry.inUse) { continue; }
                out.put("\nv6_address ");
                out.put(Kvasir::Net::toText(entry.address, text));
                out.put(entry.tentative    ? " tentative"
                        : entry.deprecated ? " deprecated"
                                           : " preferred");
            }
            out.put("\nv6_dhcp ");
            out.put(eth_.host.v6HasDhcp ? Kvasir::Net::toText(eth_.host.v6Dhcp, text)
                                        : std::string_view{"none"});
            // Both prefixes, separately, because they have separate owners and
            // conflating them is the bug this reported: SLAAC fills the first
            // from a received advertisement, the RouterAdvertiser fills the
            // second with what it advertises.
            out.put("\nv6_prefix ");
            out.put(Kvasir::Net::toText(eth_.host.primaryOnlinkPrefix(), text));
            out.put("\nv6_advertised_prefix ");
            out.put(Kvasir::Net::toText(eth_.host.v6AdvertisedPrefix, text));
            out.put("\nv6_router ");
            out.put(Kvasir::Net::toText(eth_.host.v6Router, text));
            out.put("\nv6_dad_conflict ");
            out.putUint(eth_.host.v6DadConflict ? 1U : 0U);
        }

        out.put("\nstack_used ");
        out.putUint(static_cast<std::uint32_t>(HW::StackReport::used()));
        out.put("\nstack_capacity ");
        out.putUint(static_cast<std::uint32_t>(HW::StackReport::capacity()));
        // Which image this actually is.
        //
        // It carries the build time, so it changes on every build - which is
        // what lets a script PROVE that the device is running the binary that
        // was just flashed, rather than assuming it because the flash command
        // did not obviously fail. A failed flash leaves the previous image
        // running and every test then passes against it, which has wasted more
        // time on this project than any real bug. See scripts/devcheck.sh.
        out.put("\nbuild ");
        out.put(CMakeGitVersion::fullVersion);
        out.put("\n");
        return true;
    }

    static constexpr std::string_view usage() { return "status"; }

private:
    Eth&              eth_;
    ApiCommand const& api_;
    std::string_view  hostname_;
    Role              role_;
};

// `reboot`: restart the device, from the network, without a debug probe.
//
// It exists because "reboot it" was otherwise a physical act, and two things
// this firmware does make that expensive. A radio that has talked itself into a
// corner - the provisioning fallback that started an access point which would
// not come up is the case that motivated this - leaves no way in at all. And
// because credentials given by `mode` or the portal are deliberately NOT stored, a reboot is exactly the
// operation that restores the stored network (`wifi`, WifiSettings.hpp): it is how a test can move
// the board onto another access point and put it back without ever being told a
// passphrase, which is the only way that test can live in a repository.
//
// The reset is DEFERRED, for the same reason RoleCommand holds a role switch
// back: resetting inside command() would discard the reply along with
// everything else, and the caller would see a closed connection and have to
// guess whether it worked.
//
// A station says that it leaves before it resets (`leaveBefore`): a link driver that can leave its network
// (Eth::disconnect - the radio's disassociation) is asked to, after the reply is out. An access point that was
// not told still holds the association when the station is back four seconds later - and on a network of
// several access points the station that joined on top of its own old association was then found associated,
// keyed and without broadcast: no DHCP reply for a minute, five boots of five (docs/TODO.md 000021, item 16).
//
// Compiled out unless Traits::faultInjection, alongside `fault` and for the
// same reason - an unauthenticated port that can reboot the device is a denial
// of service to anyone who can reach it.
template<typename Eth, typename Clock>
class RebootCommand {
public:
    using time_point = typename Clock::time_point;

    explicit RebootCommand(Eth& eth) : eth_{eth} {}

    // Long enough for the reply to reach the wire on either link.
    static constexpr auto delay = std::chrono::milliseconds{400};
    // How long before the reset the link is left: the reply has gone out by then, and the frame that says so
    // has this long to be sent.
    static constexpr auto leaveBefore = std::chrono::milliseconds{150};

    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("reboot")) { return false; }
        if constexpr(Eth::Traits::faultInjection) {
            at_   = Clock::now() + delay;
            left_ = false;
            out.putLine("rebooting");
            UC_LOG_C("admin: reboot requested");
        } else {
            out.putLine("reboot not compiled in (set Traits::faultInjection = true)");
        }
        return true;
    }

    // Runs even while the link is down (Pump::always): a device worth
    // rebooting from the network is often one whose link is the problem, and
    // the reply has already gone out by the time this fires.
    static constexpr auto pump = Kvasir::Net::Pump::always;

    // Tick, not now: see Tick.hpp.
    template<typename TickT>
    void service(TickT const& tick) {
        if constexpr(Eth::Traits::faultInjection) {
            if(at_ && !left_ && tick.now + leaveBefore >= *at_) {
                left_ = true;
                if constexpr(requires { eth_.disconnect(); }) { eth_.disconnect(); }
            }
            if(at_ && tick.now >= *at_) {
                at_.reset();
                // The chip, not this core: SystemControl::SystemReset is the Cortex-M
                // SYSRESETREQ, which on the RP2350 warm-resets only the core that writes
                // it. Served on core 1 (the dual_ builds) that parked core 1 in the bootrom
                // and left core 0 watching a dead partner - docs/TODO.md 000014. A reboot asked for: the boot
                // guard does not count it (the RP2350's ROM reboot reads as a watchdog timeout).
#ifdef USE_DUAL_CORE
                DualCore::PlannedReset::ask<Clock>();   // the guard's record is core 0's
#else
                Runtime::Guard::plannedReset();
#endif
                Kvasir::Bootrom::reboot();
            }
        }
    }

    static constexpr std::string_view usage() { return "reboot"; }

private:
    Eth&                      eth_;
    std::optional<time_point> at_{};
    bool                      left_{false};
};

// `stall <ms> [after_ms]`: hold the whole loop for <ms> (at most maxStall), starting after_ms (default 50) from
// the request, so the reply leaves first. Nothing is polled meanwhile: the link chip keeps what arrives in its own
// buffer and drops the rest, the drivers' watchdogs see a loop gap. Two uses (plans/net_test_strategy, P32 and
// wave E Run 0): a loop pause as board stress - every recovery that follows must count as the driver documents -
// and holding the drain while a burst fills the chip, so what comes out afterwards is its receive buffer, counted.
// Gated like `fault`: an unauthenticated port that stops the device is a denial of service. Below the health
// check's 2 s (NetHealthChecks.hpp) by construction.
template<typename Eth, typename Clock>
class StallCommand {
public:
    using time_point = typename Clock::time_point;

    static constexpr auto maxStall     = std::chrono::milliseconds{1000};
    static constexpr auto defaultAfter = std::chrono::milliseconds{50};

    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("stall")) { return false; }
        if constexpr(Eth::Traits::faultInjection) {
            auto const ms = millis(cmd.word(1));
            if(!ms || *ms == std::chrono::milliseconds{0} || *ms > maxStall) {
                out.putLine("stall <ms 1..1000> [after_ms]");
                return true;
            }
            auto const after
              = cmd.word(2).empty() ? std::optional{defaultAfter} : millis(cmd.word(2));
            if(!after || *after > maxStall) {
                out.putLine("stall <ms 1..1000> [after_ms]");
                return true;
            }
            length_ = *ms;
            at_     = Clock::now() + *after;
            out.put("stall ");
            out.putUint(static_cast<std::uint32_t>(ms->count()));
            out.put(" ms in ");
            out.putUint(static_cast<std::uint32_t>(after->count()));
            out.put(" ms\n");
        } else {
            out.putLine("stall not compiled in (set Traits::faultInjection = true)");
        }
        return true;
    }

    // Always: a stall asked for just before the link went down still happens, and is still bounded.
    static constexpr auto pump = Kvasir::Net::Pump::always;

    template<typename TickT>
    void service(TickT const& tick) {
        if constexpr(Eth::Traits::faultInjection) {
            if(!at_ || tick.now < *at_) { return; }
            at_.reset();
            auto const until = Clock::now() + length_;
            UC_LOG_W("admin: stall {} ms", length_.count());
            while(Clock::now() < until) {}
        }
    }

    static constexpr std::string_view usage() { return "stall <ms> [after_ms]"; }

private:
    static std::optional<std::chrono::milliseconds> millis(std::string_view text) {
        if(text.empty()) { return std::nullopt; }
        std::uint32_t value = 0;
        for(char const c : text) {
            if(c < '0' || c > '9') { return std::nullopt; }
            value = value * 10 + static_cast<std::uint32_t>(c - '0');
            if(value > 100000) { return std::nullopt; }
        }
        return std::chrono::milliseconds{value};
    }

    std::optional<time_point> at_{};
    std::chrono::milliseconds length_{};
};

// `ub`: commit one deliberate piece of undefined behaviour - a signed
// overflow through a volatile, which no optimiser can fold away - so the
// sanitizer's REPORTING path is exercised, not assumed. A sanitize image that
// has never logged a `UB:` line is indistinguishable from one whose handlers
// were never linked; this is how the two are told apart, on either toolchain
// (clang's minimal-runtime handlers and gcc's full-ABI ones in
// kvasir/Runtime/ubsan.hpp are different code). On a non-sanitized image the
// overflow is a plain two's-complement wrap on this core. Gated like `fault`,
// and for the same reason.
template<typename Eth>
class UbProbeCommand {
public:
    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("ub")) { return false; }
        if constexpr(Eth::Traits::faultInjection) {
            std::int32_t volatile x = std::numeric_limits<std::int32_t>::max();
            x                       = x + 1;
            (void)x;
            out.putLine(
              "ub probe fired - a sanitize build now carries 'UB: add_overflow' in its log");
        } else {
            out.putLine("ub not compiled in (set Traits::faultInjection = true)");
        }
        return true;
    }

    static constexpr std::string_view usage() { return "ub"; }
};

// `phy [ms]`: the link chip's PHY watch, where the driver has one (Ch390Raw::watchPhy) - `phy 20` reads the
// internal PHY's registers every 20 ms while the link is up, `phy 0` stops, `phy` reports the last reading (hex) and
// the counts of the undocumented 10h's bit 9 reading 0. A bench hook for the forced-full-duplex dead link
// (plans/net_test_strategy BOARD_RUNS.md): it reads, never writes the PHY.
template<typename Eth, typename Clock>
class PhyCommand {
public:
    explicit PhyCommand(Eth& eth) : eth_{eth} {}

    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("phy")) { return false; }
        if constexpr(requires { eth_.watchPhy(std::chrono::milliseconds{}); }) {
            if(auto const word = cmd.word(1); !word.empty()) {
                std::uint32_t ms = 0;
                for(char const c : word) {
                    if(c < '0' || c > '9' || ms > 10000) {
                        out.putLine("phy [ms 0..10000]");
                        return true;
                    }
                    ms = ms * 10 + static_cast<std::uint32_t>(c - '0');
                }
                eth_.watchPhy(std::chrono::milliseconds{ms});
            }
            auto const& w = eth_.phyWatch;
            out.put("phy every_ms ");
            out.putUint(static_cast<std::uint32_t>(eth_.phyWatchInterval().count()));
            for(std::size_t i = 0; i < w.values.size(); ++i) {
                out.put(" r");
                out.putHex2(static_cast<std::uint32_t>(eth_.watchedPhyRegisters[i]));
                out.put(" ");
                out.putHex2(w.values[i] >> 8U);
                out.putHex2(w.values[i] & 0xFFU);
            }
            out.put(" samples ");
            out.putUint(w.samples);
            out.put(" bit9_low ");
            out.putUint(w.linkValidLow);
            out.put(" low_run ");
            out.putUint(w.lowRun);
            out.put(" longest_low_run ");
            out.putUint(w.longestLowRun);
            out.put(" access_timeouts ");
            out.putUint(w.accessTimeouts);
            out.put("\n");
        } else {
            out.putLine("no PHY watch on this link");
        }
        return true;
    }

    static constexpr std::string_view usage() { return "phy [ms]"; }

    // While the watch runs, its state once a second into the log: the dead link this is for answers nothing on the
    // network, so the log is where its readings are seen.
    static constexpr auto pump = Kvasir::Net::Pump::always;

    template<typename TickT>
    void service(TickT const& tick) {
        if constexpr(requires { eth_.watchPhy(std::chrono::milliseconds{}); }) {
            if(eth_.phyWatchInterval().count() == 0 || tick.now < next_) { return; }
            next_         = tick.now + std::chrono::seconds{1};
            auto const& w = eth_.phyWatch;
            UC_LOG_I(
              "admin: phy 00h {:#06x} 01h {:#06x} 05h {:#06x} 10h {:#06x} samples {} bit9_low {} "
              "run {} longest {} timeouts {}",
              w.values[0],
              w.values[1],
              w.values[2],
              w.values[3],
              w.samples,
              w.linkValidLow,
              w.lowRun,
              w.longestLowRun,
              w.accessTimeouts);
        }
    }

private:
    Eth&                       eth_;
    typename Clock::time_point next_{};
};

// `fault`: deliberately break something, so the recovery path that handles it
// actually runs.
//
//   fault                -> report armed state
//   fault <kind> [count] -> arm (count defaults to 1)
//   fault none           -> disarm
//
// Compiled out unless Traits::faultInjection. See FaultInjection.hpp for why
// this must never ship enabled: the admin port that arms it is
// unauthenticated.
template<typename Eth>
class FaultCommand {
public:
    explicit FaultCommand(Eth& eth) : eth_{eth} {}

    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("fault")) { return false; }
        if constexpr(Eth::Traits::faultInjection) {
            auto const kind = cmd.word(1);
            if(kind.empty()) {
                out.put("fault ");
                out.put(Kvasir::Net::faultName(eth_.faults().kind));
                out.put(" remaining ");
                out.putUint(eth_.faults().remaining);
                out.put(" fired ");
                out.putUint(eth_.faults().fired);
                out.put("\n");
            } else if(kind == "none") {
                eth_.faults().disarm();
                out.putLine("fault disarmed");
            } else if(auto const which = Kvasir::Net::faultFromName(kind);
                      which == Kvasir::Net::FaultKind::none)
            {
                out.putLine("unknown fault; see FaultInjection.hpp");
            } else {
                eth_.faults().arm(which, countOrOne(cmd.word(2)));
                out.putLine("fault armed");
            }
        } else {
            out.putLine("fault injection not compiled in (set Traits::faultInjection = true)");
        }
        return true;
    }

    static constexpr std::string_view usage() { return "fault [<kind> [count]|none]"; }

private:
    static std::uint32_t countOrOne(std::string_view text) {
        std::uint32_t value = 0;
        for(char const c : text) {
            if(c < '0' || c > '9') { break; }
            value = value * 10 + static_cast<std::uint32_t>(c - '0');
            if(value > 100000) { break; }
        }
        return value == 0 ? 1U : value;
    }

    Eth& eth_;
};

// `dhcpd`: start and stop the DHCPv4/DHCPv6 servers on this link.
//
//   dhcpd               -> report state, pool and leases in use
//   dhcpd start [size]  -> start, optionally shrinking the pool
//   dhcpd stop          -> stop
//
// The pool BASE is a build-time constant, not an argument. Two reasons: there
// is no runtime address parser in the stack and adding one for a test command
// would be a second parser to keep correct, and a pool that must not collide
// with whatever else serves DHCP on the link is a property of the network the
// board is wired to, which the image already knows. `size` stays an argument
// because shrinking the pool to one address is how the exhaustion path gets
// tested.
//
// This is what makes those two servers testable without a radio. They ship in
// the AP path, so before this the only way to run one was to become an access
// point - and in the meantime they collected the worst bug history in the
// stack, all of it found by reading rather than by running. Over a wire, with
// scripts/net_dhcp_server.py as the client, they can now be driven directly.
//
// Compiled out unless Traits::dhcpServerControl. It must never ship enabled,
// and the reason is stronger than for `fault` above: arming a fault breaks the
// device that was asked to break, while starting a DHCP server hands addresses,
// routers and DNS servers to every other host on the link.
template<typename Eth, typename Clock, typename Servers>
class DhcpdCommand {
public:
    DhcpdCommand(Servers&                        servers,
                 typename Servers::Config const& defaults)
      : servers_{servers}
      , defaults_{defaults} {}

    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("dhcpd")) { return false; }
        if constexpr(Eth::Traits::dhcpServerControl) {
            auto const now  = Clock::now();
            auto const verb = cmd.word(1);
            if(verb == "start") {
                auto config = defaults_;
                if(auto const size = cmd.word(2); !size.empty()) {
                    auto const wanted = smallCount(size);
                    if(wanted == 0 || wanted > defaults_.poolSize) {
                        out.putLine("dhcpd: size must be 1..configured pool size");
                        return true;
                    }
                    config.poolSize   = static_cast<std::uint8_t>(wanted);
                    config.v6PoolSize = static_cast<std::uint8_t>(wanted);
                }
                servers_.start(config);
                out.putLine("dhcpd started");
            } else if(verb == "stop") {
                servers_.stop();
                out.putLine("dhcpd stopped");
            } else {
                // "running" and "listening" are different states, and saying
                // only the first is how a deaf server looked healthy - see
                // DhcpServer::listening().
                out.put("dhcpd ");
                out.put(servers_.running() ? "running" : "stopped");
                out.put(" bound ");
                out.put(servers_.listening() ? "yes" : "no");
                out.put(" v6bound ");
                out.put(servers_.v6Listening() ? "yes" : "no");
                out.put(" pool ");
                std::array<char, 16> poolText{};
                out.put(Kvasir::Net::toText(servers_.config().poolBase, poolText));
                out.put("/");
                out.putUint(servers_.config().poolSize);
                out.put(" leases ");
                out.putUint(static_cast<std::uint32_t>(servers_.leasesInUse(now)));
                out.put(" v6leases ");
                out.putUint(static_cast<std::uint32_t>(servers_.v6LeasesInUse(now)));
                out.put("\n");
            }
        } else {
            out.putLine("dhcpd not compiled in (set Traits::dhcpServerControl = true)");
        }
        return true;
    }

    static constexpr std::string_view usage() { return "dhcpd [start [size]|stop]"; }

private:
    static std::uint32_t smallCount(std::string_view text) {
        std::uint32_t value = 0;
        for(char const c : text) {
            if(c < '0' || c > '9') { break; }
            value = value * 10 + static_cast<std::uint32_t>(c - '0');
            if(value > 255) { return 255; }
        }
        return value;
    }

    Servers&                 servers_;
    typename Servers::Config defaults_;
};

template<typename Eth,
         typename Role>
StatusCommand(Eth&,
              ApiCommand const&,
              std::string_view,
              Role) -> StatusCommand<Eth,
                                     Role>;
