#pragma once
// `link` - what the 10BASE-T1S node thinks about the segment it is on, and
// the one thing about the segment it can be TOLD at runtime: its PLCA role.
//
// The admin port already carries everything that is the same on every backend:
// addresses and services from `status`, driver health counters from `metrics`
// (`drv.footer_parity` and the rest come out generically). Three facts about
// this link do not fit either, and a host suite cannot obtain any of them
// from outside:
//
//   * `link_up` is NOT `ready`. On this driver they are deliberately different
//     states - the chip can be configured and holding SYNC while the medium is
//     unusable, which is exactly what a PLCA follower looks like before its
//     coordinator appears (Tc6.md, "ready() is not link_up()"). From the host
//     the two are indistinguishable: both are "the device does not answer".
//   * `mode` and the PLCA parameters START compile-time (NetCfg::tc6Link) and
//     may have been replaced since, so the running image is the only place
//     that knows whether the node the suite is talking to is a coordinator, a
//     follower, or a CSMA/CD node - and a PLCA test whose two ends disagree
//     about that reports the wrong failure. Asking the device beats
//     remembering which image was flashed, which is why the report reads the
//     driver's runtime options rather than holding a copy of the config.
//   * `revision` is read out of DEVID during bring-up. It decides which
//     silicon errata apply, and the host cannot see the part at all.
//
// RUNTIME PLCA - `link plca on <id> <count>` / `link plca off`.
//
// PLCA is a property of the segment, not of a node: every node must share one
// node count and hold a distinct identifier, and the host side of this bench
// reconfigures its sticks at runtime (t1s_lab.sh). A compile-time-only role on
// the device meant every point in the PLCA test matrix was a reflash, so the
// matrix never ran. The command stores the new options and applies them a
// beat LATER, from service(), because applying them re-initialises the chip -
// which tears down the very connection the reply has to travel over. Same
// deferral, same reasoning, and the same delay constant as RebootCommand.
//
// Two refusals, both from the data sheet (DS60001734F section 7.2), both
// producing a node that looks DEAD rather than misconfigured if allowed:
//   * an identifier at or past the node count never gets a transmit
//     opportunity - the node reports PLCA up and never speaks;
//   * a count of one is a bus with no room for a second node at all.
//
// t1s builds only: nothing above exists on the other two drivers. See
// scripts/net_t1s.py, which asserts on all of it.

#include <chrono>
#include <cstdint>
#include <kvasir/Net/LineCommandServer.hpp>
#include <kvasir/Net/drivers/Tc6/Lan8650.hpp>
#include <optional>
#include <string_view>
#include <uc_log/uc_log.hpp>

template<typename Eth>
class LinkCommand {
public:
    using Clock      = typename Eth::Clock;
    using time_point = typename Clock::time_point;

    // Long enough for the reply (and its ACK) to cross either link before the
    // chip underneath the connection is re-initialised.
    static constexpr auto applyDelay = std::chrono::milliseconds{400};

    explicit LinkCommand(Eth& eth) : eth_{eth} {}

    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("link")) { return false; }

        if(cmd.word(1) == "plca") {
            plcaCommand(cmd, out);
            return true;
        }

        auto const& options = eth_.linkOptions();
        // `mode` first, because every other line is read differently under it:
        // with PLCA disabled the chip reports no link state at all and
        // `link_up` is a constant, not a measurement. (`end` is the server's
        // to write, since 2026-08-28 - no handler terminates its own reply.)
        out.kv("mode", options.plca.enable ? std::string_view{"plca"} : std::string_view{"csma"});
        out.kv("link_up", eth_.linkUp() ? 1U : 0U);
        out.kv("ready", eth_.ready() ? 1U : 0U);
        out.kv("revision", static_cast<std::uint32_t>(eth_.chipRevision()));
        out.kv("plca_enabled", options.plca.enable ? 1U : 0U);
        out.kv("plca_node_id", static_cast<std::uint32_t>(options.plca.nodeIdentifier));
        out.kv("plca_node_count", static_cast<std::uint32_t>(options.plca.nodeCount));
        out.kv("plca_burst_count", static_cast<std::uint32_t>(options.plca.maximumBurstCount));
        out.kv("plca_burst_timer", static_cast<std::uint32_t>(options.plca.burstTimer));
        // Cut-through changes what a corrupt frame does to this node, so a
        // suite that injects them has to know which of the two behaviours it
        // is entitled to expect.
        out.kv("tx_cut_through", options.transmitCutThrough ? 1U : 0U);
        out.kv("rx_cut_through", options.receiveCutThrough ? 1U : 0U);
        return true;
    }

    // Runs even while the link is down (Pump::always): applying the change
    // drops ready() for the length of a bring-up, and a pump gated on ready
    // would depend on the very state it is about to take away.
    static constexpr auto pump = Kvasir::Net::Pump::always;

    // Tick, not now: see Tick.hpp.
    template<typename TickT>
    void service(TickT const& tick) {
        if(pending_ && tick.now >= applyAt_) {
            auto const next = *pending_;
            pending_.reset();
            auto options = eth_.linkOptions();
            options.plca = next;
            eth_.configureLink(options);
        }
    }

    static constexpr std::string_view usage() { return "link [plca on <id> <count>|plca off]"; }

private:
    template<typename Writer>
    void plcaCommand(Kvasir::Net::CommandLine const& cmd,
                     Writer&                         out) {
        auto const action = cmd.word(2);
        if(action == "off") {
            schedule({.enable = false});
            out.putLine("plca off scheduled - the chip re-initialises in a moment");
            return;
        }
        if(action != "on") {
            out.putLine("usage: link plca on <id> <count> | link plca off");
            return;
        }
        auto const id    = parseU8(cmd.word(3));
        auto const count = parseU8(cmd.word(4));
        if(!id || !count) {
            out.putLine("usage: link plca on <id> <count>  (both 0..255)");
            return;
        }
        // DS60001734F 7.2: transmit opportunities are counted from the beacon,
        // so an identifier at or past the count never comes round - the node
        // reports PLCA up and is silently mute. Refused here for the same
        // reason t1s_lab.sh refuses it on the host side.
        if(*id >= *count || *count < 2) {
            out.putLine(
              "refused: need id < count and count >= 2, or this "
              "node would hold PLCA up and never get a transmit "
              "opportunity");
            return;
        }
        schedule({.enable = true, .nodeIdentifier = *id, .nodeCount = *count});
        out.put("plca on scheduled: id ");
        out.putUint(static_cast<std::uint32_t>(*id));
        out.put(" count ");
        out.putUint(static_cast<std::uint32_t>(*count));
        out.putLine(" - the chip re-initialises in a moment");
    }

    void schedule(Kvasir::Tc6::Lan8650::PlcaConfiguration plca) {
        pending_ = plca;
        applyAt_ = Clock::now() + applyDelay;
        UC_LOG_D("admin: link plca {} requested{}",
                 plca.enable ? std::string_view{"on"} : std::string_view{"off"},
                 plca.enable ? std::string_view{" (id/count in the next tc6 bring-up)"}
                             : std::string_view{""});
    }

    [[nodiscard]] static std::optional<std::uint8_t> parseU8(std::string_view text) {
        if(text.empty() || text.size() > 3) { return std::nullopt; }
        std::uint32_t value = 0;
        for(char c : text) {
            if(c < '0' || c > '9') { return std::nullopt; }
            value = value * 10 + static_cast<std::uint32_t>(c - '0');
        }
        if(value > 255) { return std::nullopt; }
        return static_cast<std::uint8_t>(value);
    }

    Eth&                                                   eth_;
    std::optional<Kvasir::Tc6::Lan8650::PlcaConfiguration> pending_{};
    time_point                                             applyAt_{};
};
