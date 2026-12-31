#pragma once
// `irqload`: long interrupts and a cold XIP cache on request, and the network loop's turns measured under them. A
// bench lever, compiled in by the CMake option WIZNET_IRQ_LOAD alone (off by default: an unauthenticated port that
// stops the device is a denial of service); docs/IRQ_LOAD.md says how a board is tested with it.
//
//   irqload watch 5s                    measure only: the loop's worst turn without a load
//   irqload hold 2ms 10ms 5s [2 [0]]    an interrupt of priority 2 on core 0 that spins 2 ms, every 10 ms, for 5 s
//   irqload xip 1ms 5s [15 [0]]         an interrupt that invalidates the XIP cache every 1 ms, for 5 s
//   irqload stop                        end it now
//   irqload                             the state and the last job's numbers
//
// The bounds are IrqLoad.hpp's, a request beyond them is refused with the bound. While a job runs another one is
// refused. A turn is the time from one pass of this service to the next, on the lever's own clock (on the board
// TIMER1, not the SysTick the application's clock counts: an interrupt long enough to lose its wraps would shorten
// the turn it caused).

#include "services/IrqLoad.hpp"

#include <algorithm>
#include <chrono>
#include <cstdint>
#include <kvasir/Net/LineCommandServer.hpp>
#include <kvasir/Net/ServiceGroup.hpp>
#include <string_view>
#include <uc_log/uc_log.hpp>

template<typename Lever>
class IrqLoadCommand {
public:
    using Duration = IrqLoad::Duration;

    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("irqload")) { return false; }
        if(cmd.word(1).empty()) {
            report(out);
        } else if(cmd.word(1) == "stop") {
            finish();
            out.putLine("irqload stopped");
        } else if(running_) {
            out.putLine("irqload refused: one is running");
        } else if(auto const job = IrqLoad::parse<Lever>(cmd); !job) {
            out.put("irqload refused: ");
            out.putLine(job.error());
        } else {
            start(*job);
            out.put("irqload started ");
            out.putLine(IrqLoad::toString(job->kind));
        }
        return true;
    }

    static constexpr std::string_view usage() { return IrqLoad::usage; }

    // Always: a job runs out, and is measured, with the link down too.
    static constexpr auto pump = Kvasir::Net::Pump::always;

    template<typename TickT>
    void service(TickT const& /* tick */) {
        if(!running_) { return; }
        auto const now  = Lever::now();
        auto const held = Lever::held(Lever::loopCore);
        if(now >= begin_) {
            auto const turn = now - lastPass_;
            ++turns_;
            if(turn > worstTurn_) {
                worstTurn_     = turn;
                worstTurnHeld_ = held - lastHeld_;
            }
        }
        lastPass_ = now;
        lastHeld_ = held;
        // The interrupt ends by itself; this is the second of the two ends.
        if(now >= begin_ + job_.duration) { finish(); }
    }

private:
    void start(IrqLoad::Job const& job) {
        job_           = job;
        lastPass_      = Lever::now();
        begin_         = lastPass_ + IrqLoad::startDelay;
        lastHeld_      = {};
        turns_         = 0;
        worstTurn_     = {};
        worstTurnHeld_ = {};
        running_       = true;
        UC_LOG_W("admin: irqload {}: {} every {} for {}, priority {}, core {}",
                 IrqLoad::toString(job.kind),
                 job.hold,
                 job.period,
                 job.duration,
                 job.priority,
                 job.core);
        Lever::clear();
        if(job.kind != IrqLoad::Kind::watch) { Lever::start(job); }
    }

    void finish() {
        if(!running_) { return; }
        Lever::stop();
        if constexpr(Lever::evictsXip) { cache_ = Lever::cacheCounters(); }
        running_ = false;
        ran_     = true;
        UC_LOG_W("admin: irqload over: {} interrupts, worst turn {} ({} of it in them)",
                 Lever::fired(job_.core),
                 worstTurn_,
                 worstTurnHeld_);
    }

    // One `<name> <value>` a line, a duration with its unit.
    template<typename Writer>
    void report(Writer& out) const {
        out.kv("irqload", running_ ? "running" : ran_ ? "done" : "idle");
        out.kv("kind", IrqLoad::toString(job_.kind));
        put(out, "hold", job_.hold);
        put(out, "period", job_.period);
        put(out, "duration", job_.duration);
        out.kv("priority", static_cast<std::uint32_t>(job_.priority));
        out.kv("core", static_cast<std::uint32_t>(job_.core));
        out.kv("fired", Lever::fired(job_.core));
        put(out, "held", Lever::held(job_.core));
        put(out, "worst_interrupt", Lever::worstInterrupt(job_.core));
        out.kv("turns", turns_);
        put(out, "worst_turn", worstTurn_);
        put(out, "worst_turn_held", worstTurnHeld_);
        if constexpr(Lever::evictsXip) {
            // `evicted`: the evictions that were seen to work. The counters are the whole job's; both saturate, and
            // once the accesses did, neither they nor `evicted` say anything.
            out.kv("evicted", Lever::evicted(job_.core));
            out.kv("xip_accesses", cache_.accesses);
            out.kv("xip_misses", cache_.accesses - cache_.hits);
        }
    }

    template<typename Writer>
    static void put(Writer&          out,
                    std::string_view name,
                    Duration         value) {
        out.put(name);
        out.put(" ");
        // every duration here is bounded by a job's, 60 s: 32 bits of microseconds hold 71 minutes
        out.putUint(static_cast<std::uint32_t>(value.count()));
        out.put("us\n");
    }

    IrqLoad::Job           job_{};
    Duration               begin_{};
    Duration               lastPass_{};
    Duration               lastHeld_{};
    Duration               worstTurn_{};
    Duration               worstTurnHeld_{};
    std::uint32_t          turns_{0};
    IrqLoad::CacheCounters cache_{};
    bool                   running_{false};
    bool                   ran_{false};
};
