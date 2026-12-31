// `irqload` (src/services/IrqLoad.hpp, IrqLoadCommand.hpp) on a made-up clock: what it accepts, what the interrupt
// leaves the loop, that a job ends by itself, and what the command says about it. The interrupt's body is the
// board's; the timer under it is made up: it fires inside the loop's pass where it is due, as an interrupt does.
#include "services/IrqLoad.hpp"
#include "services/IrqLoadCommand.hpp"

#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <kvasir/Net/LineCommandServer.hpp>
#include <kvasir/Net/TextWriter.hpp>
#include <optional>
#include <string>
#include <string_view>

namespace {

using namespace std::chrono_literals;
using IrqLoad::Duration;

int failures = 0;

void check(bool             ok,
           std::string_view what,
           std::string_view detail = {}) {
    if(!ok) {
        ++failures;
        std::printf("FAIL %.*s%s%.*s\n",
                    static_cast<int>(what.size()),
                    what.data(),
                    detail.empty() ? "" : ": ",
                    static_cast<int>(detail.size()),
                    detail.data());
    }
}

// The timer and the clock. `dead`: an interrupt that never comes; `evictionTakes`: what an eviction costs.
struct FakeTimer {
    static inline Duration                clock{};
    static inline std::optional<Duration> armed{};
    static inline bool                    dead{false};
    static inline Duration                evictionTakes{40};
    static inline bool                    evicts{true};

    // Reading the clock takes a microsecond, so that a spin on it ends.
    [[nodiscard]] static Duration now() { return clock += 1us; }

    static void arm(Duration at) { armed = at; }

    static bool evict() {
        clock += evictionTakes;
        return evicts;
    }
};

struct FakeLever {
    using Duration  = IrqLoad::Duration;
    using Interrupt = IrqLoad::Interrupt<FakeTimer>;

    static constexpr unsigned cores      = 2;
    static constexpr unsigned loopCore   = 1;
    static constexpr unsigned priorities = 16;
    static constexpr bool     evictsXip  = true;

    static constexpr Duration longestHold(unsigned priority) {
        return priority == 0 ? Duration{50ms} : IrqLoad::longestHold;
    }

    static Duration now() { return FakeTimer::now(); }

    static void clear() { Interrupt::clear(); }

    static void start(IrqLoad::Job const& job) { Interrupt::start(job); }

    static void stop() { Interrupt::stop(); }

    static std::uint32_t fired(unsigned /* core */) { return Interrupt::fired(); }

    static Duration held(unsigned /* core */) { return Interrupt::held(); }

    static Duration worstInterrupt(unsigned /* core */) { return Interrupt::worst(); }

    static std::uint32_t evicted(unsigned /* core */) { return Interrupt::evicted(); }

    static IrqLoad::CacheCounters cacheCounters() { return {.hits = 900, .accesses = 1000}; }
};

struct WithoutCache : FakeLever {
    static constexpr unsigned cores     = 1;
    static constexpr unsigned loopCore  = 0;
    static constexpr bool     evictsXip = false;
};

using Command = IrqLoadCommand<FakeLever>;

std::string ask(Command&         command,
                std::string_view line) {
    Kvasir::Net::TextWriter<3072, 14> out;
    check(command.command(Kvasir::Net::CommandLine{line}, out),
          "the command answers its line",
          line);
    return std::string{out.view()};
}

// A report's value, "" when it has no such line.
std::string value(std::string const& report,
                  std::string_view   name) {
    auto const key = std::string{name} + " ";
    auto       at  = report.starts_with(key) ? 0 : report.find("\n" + key);
    if(at == std::string::npos) { return {}; }
    at = report.find(' ', at) + 1;
    return report.substr(at, report.find('\n', at) - at);
}

Duration duration(std::string const& report,
                  std::string_view   name) {
    auto const text   = value(report, name);
    auto const digits = text.find_first_not_of("0123456789");
    check(digits != 0 && digits != std::string::npos && text.substr(digits) == "us",
          "a duration in us",
          name);
    std::int64_t count = 0;
    for(char const c : text.substr(0, digits)) { count = count * 10 + (c - '0'); }
    return Duration{count};
}

// `work` of the loop's own time, the interrupts that fall due meanwhile taken inside it.
void run(Duration work) {
    while(true) {
        if(FakeTimer::dead || !FakeTimer::armed || *FakeTimer::armed > FakeTimer::clock + work) {
            FakeTimer::clock += work;
            return;
        }
        auto const before = std::max(0us, *FakeTimer::armed - FakeTimer::clock);
        FakeTimer::clock += before;
        work -= before;
        FakeTimer::armed.reset();
        FakeLever::Interrupt::fire();
    }
}

struct Tick {};

// Passes of the loop, each `pass` long, for `length` of the clock; the longest time between two of them.
Duration loop(Command& command,
              Duration pass,
              Duration length) {
    auto const until = FakeTimer::clock + length;
    Duration   worst{};
    while(FakeTimer::clock < until) {
        auto const before = FakeTimer::clock;
        run(pass);
        command.service(Tick{});
        worst = std::max(worst, FakeTimer::clock - before);
    }
    return worst;
}

void durations() {
    using IrqLoad::parseDuration;
    check(parseDuration("250us") == 250us, "250us");
    check(parseDuration("20ms") == 20ms, "20ms");
    check(parseDuration("3s") == 3s, "3s");
    check(parseDuration("9999999s") == 9999999s, "seven digits");
    for(std::string_view const text :
        {"", "5", "ms", "5 ms", "5m", "-5ms", "5msx", "10000000us", "0x5us"})
    {
        check(!parseDuration(text), "no duration", text);
    }
}

template<typename Lever = FakeLever>
auto parsed(std::string_view line) {
    return IrqLoad::parse<Lever>(Kvasir::Net::CommandLine{line});
}

template<typename Lever = FakeLever>
bool accepted(std::string_view line) {
    return parsed<Lever>(line).has_value();
}

void requests() {
    for(std::string_view const line : {"irqload watch 5s",
                                       "irqload watch 100ms",
                                       "irqload hold 2ms 10ms 5s",
                                       "irqload hold 1s 1112ms 60s 15 0",
                                       "irqload hold 10us 100us 1s 1 1",
                                       "irqload hold 50ms 100ms 1s 0",
                                       "irqload xip 100us 1s",
                                       "irqload xip 1ms 60s 15 0"})
    {
        check(accepted(line), "accepted", line);
    }
    for(std::string_view const line :
        {"irqload spin 1ms 10ms 1s",       // no such kind
         "irqload watch",                  // no end
         "irqload watch 60001ms",          // past the longest
         "irqload watch 99ms",             // under the shortest
         "irqload watch 5s 2",             // a word too many
         "irqload hold 2 10ms 1s",         // no unit
         "irqload hold 1001ms 10s 1s",     // too long a hold
         "irqload hold 9us 1ms 1s",        // too short a one
         "irqload hold 1ms 99us 1s",       // too short a period
         "irqload hold 1ms 11s 20s",       // too long a one
         "irqload hold 1s 1111ms 60s",     // a tenth of the time is the loop's
         "irqload hold 60us 100us 1s",     // and 50us at least
         "irqload hold 1ms 10ms 1s 16",    // no such priority
         "irqload hold 1ms 10ms 1s 1 2",   // no such core
         "irqload hold 51ms 100ms 1s 0",   // the clock's interrupt waits
         "irqload hold 1ms 10ms 1s 1 1 x",
         "irqload xip 99us 1s",
         "irqload xip 1ms 61s"})
    {
        check(!accepted(line), "refused", line);
    }
    check(!accepted<WithoutCache>("irqload xip 1ms 1s"), "no cache, no eviction");
    auto const plain = parsed("irqload hold 1ms 10ms 1s");
    check(plain && plain->core == FakeLever::loopCore
            && plain->priority == IrqLoad::defaultPriority,
          "the loop's core and the default priority when none is named");
}

// Whatever an interrupt takes, the code below it gets a tenth of the time and 50us at least.
void schedule() {
    for(Duration const elapsed : {1us, 40us, 450us, 451us, 900us, 20000us, 1000000us, 3000000us}) {
        for(Duration const period : {100us, 1000us, 1112000us}) {
            Duration const due{1000};
            auto const     ended = due + elapsed;
            auto const     next  = IrqLoad::nextFire(due, due, ended, period);
            check(next >= due + period, "a period after it was due at the earliest");
            check(next - ended >= 50us, "50us at least");
            check((next - ended) * 9 >= elapsed, "a tenth of the time");
        }
    }
    check(IrqLoad::nextFire(1000us, 1030us, 1530us, 2000us) == 3000us,
          "a late interrupt does not move the next");
}

// A job runs, is measured and ends; `pass` is the loop's own time between two interrupts.
void job(std::string_view line,
         Duration         pass,
         Duration         hold,
         Duration         period,
         Duration         length) {
    Command command;
    check(ask(command, line).starts_with("irqload started"), "started", line);
    check(ask(command, line) == "irqload refused: one is running\n",
          "a second job while one runs",
          line);
    auto const worst = loop(command, pass, length + 200ms + hold);
    auto const said  = ask(command, "irqload");
    check(value(said, "irqload") == "done", "it ended by itself", line);
    check(!FakeTimer::armed || *FakeTimer::armed <= FakeTimer::clock,
          "no interrupt is left armed",
          line);
    auto const fired = FakeLever::Interrupt::fired();
    auto const due   = static_cast<std::uint32_t>((length + period - 1us) / period);
    check(fired <= due && fired * 100 >= due * 97,
          "as many interrupts as periods",
          std::to_string(fired));
    check(value(said, "fired") == std::to_string(fired), "the report's count", line);
    check(duration(said, "worst_interrupt") >= hold
            && duration(said, "worst_interrupt") <= hold + 3us,
          "the longest interrupt",
          value(said, "worst_interrupt"));
    check(duration(said, "held") >= hold * fired,
          "all of the interrupts' time",
          value(said, "held"));
    // the measurement against the simulation's own: a pass, its interrupts and the few reads of the clock
    auto const turn = duration(said, "worst_turn");
    check(turn + 5us >= worst && turn <= worst + 5us, "the worst turn", value(said, "worst_turn"));
    check(duration(said, "worst_turn_held") >= hold && duration(said, "worst_turn_held") < turn,
          "the interrupts' part of it",
          value(said, "worst_turn_held"));
    check(value(said, "xip_accesses") == "1000" && value(said, "xip_misses") == "100",
          "the cache's counters");
    bool const evicting = line.starts_with("irqload xip") && FakeTimer::evicts;
    check(value(said, "evicted") == std::to_string(evicting ? fired : 0),
          "the evictions that worked",
          value(said, "evicted"));
    // nothing fires after it
    loop(command, pass, 2 * period);
    check(FakeLever::Interrupt::fired() == fired, "no interrupt after the end", line);
}

void ends() {
    // the interrupt never comes: the loop ends the job
    FakeTimer::dead = true;
    Command command;
    (void)ask(command, "irqload hold 1ms 10ms 1s");
    loop(command, 200us, 900ms);
    check(value(ask(command, "irqload"), "irqload") == "running", "running before its end");
    loop(command, 200us, 200ms);
    check(value(ask(command, "irqload"), "irqload") == "done", "over without its interrupt");
    check(value(ask(command, "irqload"), "fired") == "0", "and says that none came");
    FakeTimer::dead = false;
    FakeTimer::armed.reset();

    // the loop never comes: the interrupt ends by itself
    IrqLoad::Job job{};
    job.kind     = IrqLoad::Kind::hold;
    job.hold     = 1ms;
    job.period   = 2ms;
    job.duration = 100ms;
    FakeLever::clear();
    FakeLever::start(job);
    // the loop's time up to half a millisecond after the last of them (each takes 1 ms of its own)
    run(IrqLoad::startDelay + 49500us);
    check(!FakeTimer::armed, "the interrupt armed no other past the end");
    run(10s);
    check(FakeLever::Interrupt::fired() == 50,
          "50 of them",
          std::to_string(FakeLever::Interrupt::fired()));

    // an interrupt held up past the end, by a masked one above it, does nothing
    FakeLever::clear();
    FakeLever::start(job);
    FakeTimer::clock += 1s;
    FakeLever::Interrupt::fire();
    check(FakeLever::Interrupt::fired() == 0, "an interrupt past the end does nothing");
    FakeTimer::armed.reset();

    // stopped
    Command stopped;
    (void)ask(stopped, "irqload hold 1ms 10ms 60s");
    loop(stopped, 200us, 1s);
    auto const fired = FakeLever::Interrupt::fired();
    check(fired > 90, "it ran");
    check(ask(stopped, "irqload stop") == "irqload stopped\n", "stop answers");
    loop(stopped, 200us, 1s);
    check(FakeLever::Interrupt::fired() == fired, "stopped: no interrupt after it");
    check(ask(stopped, "irqload watch 1s").starts_with("irqload started"), "and another may start");
    FakeTimer::armed.reset();
}

// A pass that is long by itself, late in a job: the interrupts' part of it is its own, not the whole job's.
void longPass() {
    Command command;
    (void)ask(command, "irqload hold 1ms 20ms 1s");
    loop(command, 200us, 500ms);
    run(15ms);
    command.service(Tick{});
    loop(command, 200us, 700ms);
    auto const said = ask(command, "irqload");
    auto const turn = duration(said, "worst_turn");
    auto const held = duration(said, "worst_turn_held");
    check(turn >= 15ms && turn <= 17ms, "the long pass is the worst", value(said, "worst_turn"));
    check(held <= 1010us && duration(said, "held") >= 45ms,
          "the interrupts' part of one turn",
          value(said, "worst_turn_held"));
}

void watch() {
    Command command;
    check(value(ask(command, "irqload"), "irqload") == "idle", "idle before the first job");
    (void)ask(command, "irqload watch 1s");
    loop(command, 300us, 1100ms);
    auto const said = ask(command, "irqload");
    check(value(said, "irqload") == "done" && value(said, "fired") == "0", "a watch fires nothing");
    auto const turn = duration(said, "worst_turn");
    check(turn >= 300us && turn < 310us, "the loop's own turn", value(said, "worst_turn"));
    auto const turns = value(said, "turns");
    // passes of 300 us, a few reads of the clock in each: a second of them, none from before the start
    check(turns.size() == 4 && turns >= "3200" && turns <= "3334", "a second's turns", turns);
    Kvasir::Net::TextWriter<64> out;
    check(!command.command(Kvasir::Net::CommandLine{"stall 5"}, out) && out.empty(),
          "no other line is its own");
}

}   // namespace

int main() {
    durations();
    requests();
    schedule();
    watch();
    longPass();
    job("irqload hold 2ms 10ms 5s", 300us, 2ms, 10ms, 5s);
    job("irqload hold 100us 500us 2s 15", 1700us, 100us, 500us, 2s);
    job("irqload hold 1s 1112ms 20s", 5ms, 1s, 1112ms, 20s);
    FakeTimer::evictionTakes = 40us;
    job("irqload xip 1ms 2s 15 0", 250us, 40us, 1ms, 2s);
    FakeTimer::evicts = false;   // the cache keeps what it holds: the report says so
    job("irqload xip 1ms 2s 15 0", 250us, 40us, 1ms, 2s);
    ends();
    if(failures != 0) { std::printf("irq_load_test: %d failed\n", failures); }
    if(failures == 0) { std::puts("irq_load_test: ok"); }
    return failures == 0 ? 0 : 1;
}
