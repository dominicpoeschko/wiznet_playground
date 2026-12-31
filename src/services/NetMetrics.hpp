#pragma once
// Everything that reads the stack's and the driver's counters, in one place.
//
// There are three consumers and they used to be three separate hand-written
// lists that fell out of step with each other and with the drivers: the admin
// reply, the on-demand log dump, and the periodic "what moved" report. All
// three now walk the same tables - the stack's counters, the driver's health
// fields and the board's (BoardHealth.hpp) - so a counter added anywhere shows
// up in all of them and in none of them by name.
//
// This is also the ONLY place that used to need #ifdef USE_CYW43: both drivers
// describe their health the same way now (see Net/CounterFields.hpp), so
// nothing here knows which one it is talking to.

#include "BoardHealth.hpp"

#include <array>
#include <cstdint>
#include <kvasir/Net/CounterFields.hpp>
#include <kvasir/Net/Counters.hpp>
#include <kvasir/Net/LineCommandServer.hpp>
#include <string_view>
#include <type_traits>
#include <uc_log/uc_log.hpp>

namespace NetMetrics {

// Packet-pool occupancy, per slot class.
//
// `net.packet_pool_exhausted` already says whether a configuration FAILED, but
// only after the fact and only as a yes/no. Sizing the classes needs the other
// number: the most slots of each class ever in use at once. Reported alongside
// the configured count so a reader can see the headroom directly, without
// having to know what the firmware was built with.
//
// The lines by name, in the order they are written: `writePool` fills in the values, `poolTextBytes` is what they
// can come to - one list, so that a line added here is a line the reply buffer has room for.
struct PoolMetric {
    std::string_view prefix;
    std::string_view name;
};

inline constexpr std::array poolMetrics{
  PoolMetric{ "pool.",   "tiny_slots"},
  PoolMetric{ "pool.",    "tiny_peak"},
  PoolMetric{ "pool.",  "small_slots"},
  PoolMetric{ "pool.",   "small_peak"},
  PoolMetric{ "pool.",  "large_slots"},
  PoolMetric{ "pool.",   "large_peak"},
  // Arena occupancy, and whose it is. `arena.service_peak` against
  // `arena.peak` is the whole case for or against splitting the arena by
  // port class: a service class that never holds much cannot pay for a
  // second slab, however tidy the separation would be.
  PoolMetric{"arena.",       "blocks"},
  PoolMetric{"arena.",         "peak"},
  PoolMetric{"arena.",    "bulk_peak"},
  PoolMetric{"arena.", "service_peak"},
};

inline constexpr std::size_t poolTextBytes = [] {
    std::size_t bytes = 0;
    for(auto const& metric : poolMetrics) {
        bytes += Kvasir::Net::metricLineBytes(metric.prefix, metric.name);
    }
    return bytes;
}();

template<typename Eth,
         typename Writer>
void writePool(Eth&    eth,
               Writer& out) {
    auto const* pool = eth.stack.host.pool;
    if(pool == nullptr) { return; }

    using Pool       = std::remove_reference_t<decltype(*pool)>;
    auto const peak  = pool->peakInUse();
    auto const arena = eth.stack.tcp.arenaUsage();

    std::array<std::uint32_t, poolMetrics.size()> const values{
      static_cast<std::uint32_t>(Pool::tinySlots),
      static_cast<std::uint32_t>(peak.tiny),
      static_cast<std::uint32_t>(Pool::smallSlots),
      static_cast<std::uint32_t>(peak.small),
      static_cast<std::uint32_t>(Pool::largeSlots),
      static_cast<std::uint32_t>(peak.large),
      static_cast<std::uint32_t>(arena.blocks),
      static_cast<std::uint32_t>(arena.peak),
      static_cast<std::uint32_t>(arena.bulkPeak),
      static_cast<std::uint32_t>(arena.servicePeak)};
    for(std::size_t i = 0; i < values.size(); ++i) {
        out.putMetric(poolMetrics[i].prefix, poolMetrics[i].name, values[i]);
    }
}

// `<name> <value>` per line, every counter including the zeroes - a zero is
// evidence that a path was never taken, which is exactly what a test wants to
// assert.
template<typename Eth,
         typename Writer>
void write(Eth&    eth,
           Writer& out) {
    eth.stack.host.stats.forEach([&](std::string_view name, std::string_view, std::uint32_t value) {
        out.putMetric("net.", name, value);
    });
    Kvasir::Net::forEachCounter(eth.health(), [&](std::string_view name, std::uint32_t value) {
        out.putMetric("drv.", name, value);
    });
    Kvasir::Net::forEachCounter(boardHealth(), [&](std::string_view name, std::uint32_t value) {
        out.putMetric("board.", name, value);
    });
    writePool(eth, out);
}

// The whole picture, to the log, with the documentation each counter carries.
// This is what you want when you arrive at a device and need everything -
// including the zeroes that prove a path was never taken.
template<typename Eth>
void logAll(Eth& eth) {
    UC_LOG_D("---- stack metrics ----");
    std::uint32_t shown = 0;
    eth.stack.host.stats.forEach([&]([[maybe_unused]] std::string_view name,
                                     [[maybe_unused]] std::string_view doc,
                                     [[maybe_unused]] std::uint32_t    value) {
        ++shown;
        UC_LOG_D("  {} = {}   ({})", name, value, doc);
    });
    if(shown == 0) { UC_LOG_D("  (compiled out: Traits::metrics is false)"); }
    UC_LOG_D("---- driver health ----");
    Kvasir::Net::forEachCounter(
      eth.health(),
      []([[maybe_unused]] std::string_view name,
         [[maybe_unused]] std::string_view doc,
         [[maybe_unused]] std::uint32_t value) { UC_LOG_D("  {} = {}   ({})", name, value, doc); });
    UC_LOG_D("---- board health ----");
    Kvasir::Net::forEachCounter(
      boardHealth(),
      []([[maybe_unused]] std::string_view name,
         [[maybe_unused]] std::string_view doc,
         [[maybe_unused]] std::uint32_t value) { UC_LOG_D("  {} = {}   ({})", name, value, doc); });
    UC_LOG_D("---- end ----");
}

// The periodic report: only what MOVED since the last pass. A healthy device
// is then silent, and anything that appears is worth reading.
template<typename Eth>
class ChangeReporter {
public:
    explicit ChangeReporter(Eth& eth) : eth_{eth} {}

    // The reference is held from construction rather than passed per pass, so
    // this takes the same one argument as everything else that is pumped.
    // Tick, not now: see Tick.hpp.
    template<typename TickT>
    void service(TickT const& /* tick */) {
        auto const& eth   = eth_;
        auto const& stats = eth.stack.host.stats;
        if(stats.differsFrom(net_)) {
            stats.forEachChanged(
              net_,
              []([[maybe_unused]] std::string_view name,
                 std::string_view,
                 [[maybe_unused]] std::uint32_t value) { UC_LOG_D("net: {} = {}", name, value); });
            net_ = stats;
        }

        // Driver health is UC_LOG_C, not _D: every one of these is a bounded
        // wait that fired. The device keeps serving either way - which is
        // precisely what the bounds are for, and precisely why this is the
        // only way to notice.
        //
        // EXCEPT the accounting counters (drv.chunks and friends), which
        // move on every healthy pass and are excluded outright: the first
        // battery after they landed carried three critical log lines per
        // report interval, which is both noise in the one channel that must
        // stay quiet and real time on the instrumented image. They remain on
        // the admin port and the diagnostics page, where a counter that
        // always moves belongs.
        auto const health = eth.health();
        if(Kvasir::Net::countersDiffer(health, driver_)) {
            Kvasir::Net::forEachChangedCounter(
              health,
              driver_,
              [](auto const& field, [[maybe_unused]] std::uint32_t value) {
                  if(field.accounting) { return; }
                  UC_LOG_C("driver health: {} = {}", field.name, value);
              });
            driver_ = health;
        }

        // The board's as loud as the driver's: a DMA channel met a bus error.
        auto const board = boardHealth();
        if(Kvasir::Net::countersDiffer(board, board_)) {
            Kvasir::Net::forEachChangedCounter(
              board,
              board_,
              []([[maybe_unused]] std::string_view name, [[maybe_unused]] std::uint32_t value) {
                  UC_LOG_C("board health: {} = {}", name, value);
              });
            board_ = board;
        }
    }

private:
    Eth& eth_;
    // Follows the traits switch: an empty object when metrics are compiled out.
    Kvasir::Net::NetCountersT<Eth::Traits::metrics> net_{};
    typename Eth::Health                            driver_{};
    BoardHealth                                     board_{};
};

// The `metrics` admin command.
template<typename Eth>
class MetricsCommand {
public:
    explicit MetricsCommand(Eth& eth) : eth_{eth} {}

    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("metrics")) { return false; }
        write(eth_, out);
        return true;
    }

    static constexpr std::string_view usage() { return "metrics"; }

    // The table at its longest - every counter at ten digits. The admin server is sized for it
    // (Kvasir::Net::lineReplyBytes) and does not build with less: the table had outgrown a fixed buffer, and
    // arrived cut.
    static constexpr std::size_t maxReplyBytes
      = Kvasir::Net::metricTextBytes<Kvasir::Net::NetCountersT<Eth::Traits::metrics>>("net.")
      + Kvasir::Net::metricTextBytes<typename Eth::Health>("drv.")
      + Kvasir::Net::metricTextBytes<BoardHealth>("board.") + poolTextBytes;

private:
    Eth& eth_;
};

}   // namespace NetMetrics
