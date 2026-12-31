#pragma once
// What `irqload` (services/IrqLoadCommand.hpp) may ask for and what its interrupt does: the bounds, the reading of a
// request, the schedule and the interrupt's body, without a clock or a chip of their own. The levers give them those:
// src/rp2350/IrqLoadLever.hpp (a timer alarm), host/IrqLoadLever.hpp (a signal). Tested in
// host/tests/irq_load_test.cpp.
//
// The bounds, and what keeps them:
//   - one interrupt takes at most longestHold; at the priority of the clock's own interrupt the lever says less
//     (Lever::longestHold);
//   - behind each interrupt the code below it gets at least a ninth of what the interrupt took, and never less than
//     shortestGap: whatever a hold or an eviction costs, a tenth of the time is the loop's (gapAfter, nextFire);
//   - a job lasts at most longestDuration and ends by itself: its interrupt does not arm again past the end, and the
//     loop disarms it there as well.
// So the health-gated watchdog (10 s, NetHealth.hpp) stays fed under every job that is accepted: between two passes
// of the loop lie at most one hold and ten times the pass's own time. A watchdog reset under a load is a finding.

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <expected>
#include <kvasir/Net/LineCommandServer.hpp>
#include <kvasir/Util/attributes.hpp>
#include <optional>
#include <ratio>
#include <string_view>

namespace IrqLoad {

using Duration = std::chrono::microseconds;

inline constexpr Duration shortestHold{10};
inline constexpr Duration longestHold{std::chrono::seconds{1}};
inline constexpr Duration shortestPeriod{100};
inline constexpr Duration longestPeriod{std::chrono::seconds{10}};
inline constexpr Duration shortestGap{50};
inline constexpr Duration shortestDuration{std::chrono::milliseconds{100}};
inline constexpr Duration longestDuration{std::chrono::seconds{60}};
// From the request to the first interrupt: the reply leaves first.
inline constexpr Duration startDelay{std::chrono::milliseconds{50}};
// The priority a request that names none gets: above the DMA completions the bus masters wait for (level 3, DMA.hpp's
// default), below the PIO master's configured level and the clock's.
inline constexpr unsigned defaultPriority = 2;

enum class Kind : std::uint8_t {
    watch,   // no interrupt: the loop's turns are measured, nothing else
    hold,    // the interrupt spins for Job::hold
    xip      // the interrupt invalidates the whole XIP cache
};

[[nodiscard]] constexpr std::string_view toString(Kind kind) {
    switch(kind) {
    case Kind::watch: return "watch";
    case Kind::hold:  return "hold";
    case Kind::xip:   return "xip";
    }
    return "?";
}

struct Job {
    Kind     kind{Kind::watch};
    Duration hold{};
    Duration period{};
    Duration duration{};
    unsigned priority{defaultPriority};
    unsigned core{};
};

// The XIP cache's counters over a job: what the evictions cost it.
struct CacheCounters {
    std::uint32_t hits{};
    std::uint32_t accesses{};
};

// How long the code below the interrupt gets after one that took `elapsed`: a tenth of the whole.
[[nodiscard]] constexpr Duration gapAfter(Duration elapsed) {
    return std::max(shortestGap, Duration{(elapsed.count() + 8) / 9});
}

// When the interrupt that was due at `due`, began at `began` and ended at `ended` fires next: a period after it was
// due, later where that leaves no gap. The times are of one clock, as durations since its epoch.
[[nodiscard]] constexpr Duration nextFire(Duration due,
                                          Duration began,
                                          Duration ended,
                                          Duration period) {
    return std::max(due + period, ended + gapAfter(ended - began));
}

// "250us", "20ms", "3s": a number and its unit. A bare number is no duration.
[[nodiscard]] constexpr std::optional<Duration> parseDuration(std::string_view text) {
    std::uint32_t value  = 0;
    std::size_t   digits = 0;
    while(digits < text.size() && text[digits] >= '0' && text[digits] <= '9') {
        // seven digits: 9.99 s in microseconds, and no product below overflows
        if(digits == 7) { return std::nullopt; }
        value = value * 10 + static_cast<std::uint32_t>(text[digits] - '0');
        ++digits;
    }
    auto const unit = text.substr(digits);
    if(digits == 0) { return std::nullopt; }
    if(unit == "us") { return std::chrono::microseconds{value}; }
    if(unit == "ms") { return std::chrono::milliseconds{value}; }
    if(unit == "s") { return std::chrono::seconds{value}; }
    return std::nullopt;
}

[[nodiscard]] constexpr std::optional<unsigned> parseNumber(std::string_view text) {
    if(text.empty() || text.size() > 3) { return std::nullopt; }
    unsigned value = 0;
    for(char const c : text) {
        if(c < '0' || c > '9') { return std::nullopt; }
        value = value * 10 + static_cast<unsigned>(c - '0');
    }
    return value;
}

[[nodiscard]] constexpr std::optional<Duration> parseDurationWithin(std::string_view text,
                                                                    Duration         least,
                                                                    Duration         most) {
    auto const value = parseDuration(text);
    return value && *value >= least && *value <= most ? value : std::nullopt;
}

inline constexpr std::string_view usage
  = "irqload [watch <for> | hold <length> <period> <for> [priority [core]] "
    "| xip <period> <for> [priority [core]] | stop]";

// The job a line asks for, or what is wrong with it. `Lever` says what there is: cores, the loop's loopCore,
// priorities, evictsXip, longestHold(priority).
template<typename Lever>
[[nodiscard]] constexpr std::expected<Job,
                                      std::string_view>
parse(Kvasir::Net::CommandLine const& line) {
    Job         job{};
    auto const  kind = line.word(1);
    std::size_t next = 2;
    if(kind == "hold") {
        job.kind        = Kind::hold;
        auto const hold = parseDurationWithin(line.word(next++), shortestHold, longestHold);
        if(!hold) { return std::unexpected{std::string_view{"the length is 10us..1s"}}; }
        job.hold = *hold;
    } else if(kind == "xip") {
        if(!Lever::evictsXip) { return std::unexpected{std::string_view{"no XIP cache here"}}; }
        job.kind = Kind::xip;
    } else if(kind != "watch") {
        return std::unexpected{usage};
    }
    if(job.kind != Kind::watch) {
        auto const period = parseDurationWithin(line.word(next++), shortestPeriod, longestPeriod);
        if(!period) { return std::unexpected{std::string_view{"the period is 100us..10s"}}; }
        job.period = *period;
        if(job.kind == Kind::hold && job.period < job.hold + gapAfter(job.hold)) {
            return std::unexpected{std::string_view{
              "the period leaves the loop too little: a ninth of the length more, 50us at least"}};
        }
    }
    auto const duration = parseDurationWithin(line.word(next++), shortestDuration, longestDuration);
    if(!duration) { return std::unexpected{std::string_view{"it lasts 100ms..60s"}}; }
    job.duration = *duration;
    if(job.kind != Kind::watch) {
        if(auto const word = line.word(next++); !word.empty()) {
            auto const priority = parseNumber(word);
            if(!priority || *priority >= Lever::priorities) {
                return std::unexpected{std::string_view{"no such priority"}};
            }
            job.priority = *priority;
        }
        if(job.hold > Lever::longestHold(job.priority)) {
            return std::unexpected{std::string_view{
              "too long at this priority: the clock's own interrupt waits (50ms)"}};
        }
        if(auto const word = line.word(next++); !word.empty()) {
            auto const core = parseNumber(word);
            if(!core || *core >= Lever::cores) {
                return std::unexpected{std::string_view{"no such core"}};
            }
            job.core = *core;
        } else {
            job.core = Lever::loopCore;
        }
    }
    if(!line.word(next).empty()) { return std::unexpected{usage}; }
    return job;
}

// One core's interrupt. `Hw` is what fires it:
//
//   static Duration now();          a clock that no hold stops, since its epoch
//   static void     arm(Duration);  fire once, at that time (at once when it is past)
//   static bool     evict();        drop every line of the XIP cache; whether a line that was in it is gone
template<typename Hw>
class Interrupt {
public:
    // Before a job: the numbers of the one before.
    static void clear() {
        fired_.store(0, std::memory_order_relaxed);
        held_.store({}, std::memory_order_relaxed);
        worst_.store({}, std::memory_order_relaxed);
        evicted_.store(0, std::memory_order_relaxed);
    }

    // With the interrupt disarmed.
    static void start(Job const& job) {
        job_ = job;
        due_ = Hw::now() + startDelay;
        end_ = due_ + job.duration;
        active_.store(true, std::memory_order_release);
        Hw::arm(due_);
    }

    // From any core: an interrupt that comes after this returns at once and arms no other.
    static void stop() { active_.store(false, std::memory_order_release); }

    [[nodiscard]] static std::uint32_t fired() { return fired_.load(std::memory_order_relaxed); }

    // All the time the interrupt took, and the longest one.
    [[nodiscard]] static Duration held() { return held_.load(std::memory_order_relaxed); }

    [[nodiscard]] static Duration worst() { return worst_.load(std::memory_order_relaxed); }

    // The evictions after which the cache no longer held what it held before: all of them, or `xip` was no load.
    [[nodiscard]] static std::uint32_t evicted() {
        return evicted_.load(std::memory_order_relaxed);
    }

    // The interrupt's body. From SRAM with the image's HOT_FUNCS ram (clang): a hold then fetches nothing from flash
    // and an eviction does not evict its own code.
    [[KVASIR_HOT_FUNC,
      gnu::noinline]] static void
    fire() {
        if(!active_.load(std::memory_order_acquire)) { return; }
        auto const began = Hw::now();
        if(began >= end_) {
            stop();
            return;
        }
        if(job_.kind == Kind::hold) {
            auto const until = began + job_.hold;
            while(Hw::now() < until) {}
        } else if(Hw::evict()) {
            evicted_.store(evicted() + 1, std::memory_order_relaxed);
        }
        auto const ended   = Hw::now();
        auto const elapsed = std::chrono::duration_cast<Shared>(ended - began);
        fired_.store(fired() + 1, std::memory_order_relaxed);
        held_.store(held_.load(std::memory_order_relaxed) + elapsed, std::memory_order_relaxed);
        if(elapsed > worst_.load(std::memory_order_relaxed)) {
            worst_.store(elapsed, std::memory_order_relaxed);
        }
        due_ = nextFire(due_, began, ended, job_.period);
        if(due_ < end_) {
            Hw::arm(due_);
        } else {
            stop();
        }
    }

private:
    // What the loop, on this core or the other, reads of the interrupt: one word each.
    using Shared = std::chrono::duration<std::uint32_t, std::micro>;
    static_assert(std::atomic<Shared>::is_always_lock_free);
    static_assert(longestDuration + longestHold < Shared::max());

    static inline Job                        job_{};
    static inline Duration                   due_{};
    static inline Duration                   end_{};
    static inline std::atomic<bool>          active_{false};
    static inline std::atomic<std::uint32_t> fired_{0};
    static inline std::atomic<Shared>        held_{Shared{}};
    static inline std::atomic<Shared>        worst_{Shared{}};
    static inline std::atomic<std::uint32_t> evicted_{0};
};

}   // namespace IrqLoad
