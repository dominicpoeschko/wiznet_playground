// The wiring of the dual-core image (dual_*), on two threads: src/main.cpp - core 1's network loop, core 0's watch
// loop - and everything between the cores, src/DualCore.hpp, compiled as the firmware compiles them, in a time of their
// own (dual_core/Board.hpp: why each run is the same one, and what ThreadSanitizer sees of it).
//
//   dual_core_test                    every case, each run in a process of its own: with three seeds, which are three
//                                     interleavings, and with the first again, which is the same run again
//   dual_core_test --case NAME        one, here
//   dual_core_test --seed N           with this seed only (with or without --case)
//
// Built twice (host/dual/dual.cmake): dual_core_test with ASan and UBSan, dual_core_test_tsan with ThreadSanitizer.
//
// A case says what goes wrong and when: a core that stops, a pass that takes too long, an ADC without interrupts, a
// link gone silent, a reboot asked for. What is judged: what the other core does then, what the watchdog does and when,
// what the next boot is told, which core touched what - and that the network answered on core 1 all the while. On the
// far end of the link is a second stack (Peer), run by core 1 at the end of its passes.
#include <Platform.hpp>
#include <algorithm>
#include <array>
#include <chip/rp_common/BootromReboot.hpp>
#include <climits>
#include <cstdio>
#include <cstdlib>
#include <fcntl.h>
#include <linux/futex.h>
#include <memory>
#include <optional>
#include <semaphore.h>
#include <string>
#include <sys/socket.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <unistd.h>

using namespace std::chrono_literals;

// The hand-over between the cores (dual_core/Board.hpp).
#if __has_feature(thread_sanitizer)
static constexpr auto handOverStore = std::memory_order_relaxed;
static constexpr auto handOverLoad  = std::memory_order_relaxed;
#else
static constexpr auto handOverStore = std::memory_order_release;
static constexpr auto handOverLoad  = std::memory_order_acquire;
#endif

namespace {
using Time = Clock::time_point;

constexpr Time never     = Time::max();
constexpr Time poweredOn = Time{1s};

// ---- the cases ----------------------------------------------------------------------------------

struct Case {
    std::string_view name;
    Time             end;
    void (*judge)();
    std::chrono::microseconds pass{
      1ms};   // what a pass of core 1's loop costs beside its clock readings
    std::chrono::microseconds core0Late{
      0};   // core 0 spends this between starting core 1 and starting the ADC
    std::array<Time, 2>       stops{never, never};   // the core does nothing any more
    Time                      longPassAt{never};     // one pass of core 1 lasts longPass more
    std::chrono::microseconds longPass{0};
    Time                      adcStops{never};   // no interrupt for core 0 from here on
    Time                      peerSilent{never};
    std::string_view          command{};   // sent to the admin port
    Time                      commandAt{never};
};

Case scenario{};

// ---- the two cores ------------------------------------------------------------------------------

enum class End : std::uint8_t { time, watchdog, reboot };

struct Cores {
    std::array<std::atomic<Clock::rep>, 2> time{poweredOn.time_since_epoch().count(), 0};
    std::array<std::atomic<bool>, 2>       running{true, false};
    std::atomic<std::uint32_t>             holder{0};
    std::atomic<bool>                      over{false};
    std::atomic<Clock::rep>                watchdogRunsOut{never.time_since_epoch().count()};
    std::atomic<Clock::rep>                endedAt{0};
    std::atomic<End>                       end{End::time};
    std::atomic<std::uint64_t> steps{0};   // every step - which core, at what time - in one number
    sem_t stopped{};   // once per core, when all is over: orders the judge after both
};

Cores                      cores{};
thread_local std::uint32_t thisCore{2};   // 2: no core, the judge
thread_local std::uint64_t costs{0};      // this core's stream of costs, from the seed (enterCore)
std::uint64_t              seedOfRun{1};

Time timeOf(std::uint32_t core) {
    return Time{Clock::duration{cores.time[core].load(std::memory_order_relaxed)}};
}

void futex(int           operation,
           std::uint32_t value) {
    (void)::syscall(SYS_futex, &cores.holder, operation, value, nullptr, nullptr, 0);
}

[[noreturn]] void stopForGood() {
    (void)::sem_post(&cores.stopped);
    while(true) { (void)::pause(); }
}

void waitForTurn() {
    while(true) {
        auto const holder = cores.holder.load(handOverLoad);
        if(cores.over.load(std::memory_order_relaxed)) { stopForGood(); }
        if(holder == thisCore) { return; }
        futex(FUTEX_WAIT_PRIVATE, holder);
    }
}

// Everything ends here: both threads stop where they are, and the judge reads.
[[noreturn]] void endRun(End  how,
                         Time at) {
    cores.end.store(how, std::memory_order_relaxed);
    cores.endedAt.store(at.time_since_epoch().count(), std::memory_order_relaxed);
    cores.over.store(true, std::memory_order_relaxed);
    cores.holder.store(UINT_MAX, handOverStore);
    futex(FUTEX_WAKE_PRIVATE, INT_MAX);
    stopForGood();
}

// The core whose time is earlier goes on; this one waits if that is the other.
void yieldToEarlier() {
    auto const runs
      = [](std::uint32_t core) { return cores.running[core].load(std::memory_order_relaxed); };
    std::uint32_t const other    = 1U - thisCore;
    std::uint32_t       next     = thisCore;
    Time                earliest = runs(thisCore) ? timeOf(thisCore) : never;
    if(runs(other) && timeOf(other) < earliest) {
        next     = other;
        earliest = timeOf(other);
    }
    Time const reset{Clock::duration{cores.watchdogRunsOut.load(std::memory_order_relaxed)}};
    if(earliest >= std::min(reset, scenario.end)) {
        endRun(reset <= scenario.end ? End::watchdog : End::time, std::min(reset, scenario.end));
    }
    if(next == thisCore) { return; }
    cores.holder.store(next, handOverStore);
    futex(FUTEX_WAKE_PRIVATE, INT_MAX);
    waitForTurn();
}

void spend(Clock::duration cost) {
    auto const at = timeOf(thisCore) + cost;
    cores.time[thisCore].store(at.time_since_epoch().count(), std::memory_order_relaxed);
    auto const step = 2 * static_cast<std::uint64_t>(at.time_since_epoch().count()) + thisCore;
    cores.steps.store((cores.steps.load(std::memory_order_relaxed) ^ step) * 0x100000001B3ULL,
                      std::memory_order_relaxed);
    if(at >= scenario.stops[thisCore]) {
        cores.running[thisCore].store(false, std::memory_order_relaxed);
    }
    yieldToEarlier();
}

// ---- what each core did (written by that core alone; read by the judge) -------------------------

struct Seen {
    std::uint32_t adcStarts{0};
    std::uint32_t passes{0};
    std::uint32_t arms{0};
    std::uint32_t feeds{0};
    std::uint32_t reboots{0};
    Time          adcStarted{never};
    Time          lastFeed{};
    // between two feeds, at most
    std::chrono::microseconds longestUnfed{0};
};

std::array<Seen, 2> seen{};

// ---- the far end of the link --------------------------------------------------------------------

struct PeerConfig {
    struct Sizing : Kvasir::Net::BaseNetTraits {
        static constexpr Kvasir::Net::TcpSizing tcp{.connections = 2,
                                                    .rxBytes     = 4096,
                                                    .txBytes     = 2048};
    };

    using Traits = Kvasir::Net::ResolvedTraits<Sizing>;

    static constexpr Kvasir::Net::MacAddress     mac      = "02:00:00:00:00:01"_mac;
    static constexpr std::string_view            hostname = "peer";
    static constexpr Kvasir::Net::StaticIpConfig ipConfig{"192.0.2.1"_ip,
                                                          "192.0.2.2"_gateway,
                                                          "255.255.255.0"_subnet_mask};
};

using PeerLink = Kvasir::Linux::FdLink<Clock, PeerConfig>;

struct Peer {
    PeerLink link{
      Kvasir::Net::SecretKey{.k0 = 3, .k1 = 4}
    };
    PeerLink::UdpSocket socket{};
    PeerLink::TcpStream admin{};
    std::string         reply{};
    bool                asked{false};
    Time                nextEcho{};
    Time                firstEcho{never};
    Time                lastEcho{};
    std::uint32_t       echoes{0};

    explicit Peer(int descriptor) {
        link.attach(descriptor);
        socket = link.openUdp(4000);
    }

    // One datagram to the echo service every 100 ms, and the case's command to the admin port.
    void turn() {
        auto const now = Clock::now();
        link.poll();
        while(auto const received = socket.receive()) {
            ++echoes;
            firstEcho = std::min(firstEcho, now);
            lastEcho  = now;
        }
        if(now >= nextEcho) {
            nextEcho = now + 100ms;
            (void)socket.sendTo({.ip = "192.0.2.2"_ip, .port = 9000}, std::string_view{"ping"});
        }
        if(now >= scenario.commandAt && !asked) {
            if(!admin) { admin = link.connectTcp("192.0.2.2"_ip, 8083); }
            if(admin.established()) {
                asked = true;
                (void)admin.send(std::string{scenario.command} + "\n");
            }
        }
        std::array<std::byte, 512> buffer{};
        for(auto const octet : admin.receive(buffer)) { reply += std::to_integer<char>(octet); }
    }

    // Nothing answers any more; what the board sends goes nowhere.
    void silent() const {
        std::array<std::byte, 2048> frame{};
        while(::read(link.descriptor(), frame.data(), frame.size()) > 0) {}
    }
};

std::array<int, 2>    wire{-1, -1};   // the board's end, the peer's
std::unique_ptr<Peer> peer{};

// ---- the judge ----------------------------------------------------------------------------------

int failures = 0;

void check(bool             ok,
           std::string_view what,
           double           value = 0) {
    if(ok) { return; }
    ++failures;
    std::printf("  FAILED %.*s: %.*s (%g)\n",
                static_cast<int>(scenario.name.size()),
                scenario.name.data(),
                static_cast<int>(what.size()),
                what.data(),
                value);
}

double seconds(Clock::duration time) { return std::chrono::duration<double>{time}.count(); }

double seconds(Time at) { return seconds(at.time_since_epoch()); }

Time endedAt() { return Time{Clock::duration{cores.endedAt.load(std::memory_order_relaxed)}}; }

End howItEnded() { return cores.end.load(std::memory_order_relaxed); }

DualLog::Ring const& logOf(std::size_t core) { return DualLog::rings[core]; }

Kvasir::ResetKind resetBefore = Kvasir::ResetKind::powerOn;

std::optional<Kvasir::BootGuard::State> recordAtReboot{};

// What the boot after this run says of it: the boot guard over the records the run left.
Kvasir::BootGuard::Report nextBoot() {
    resetBefore = Kvasir::ResetKind::watchdogTimeout;
    Runtime::Guard::runtimeInit();
    return Runtime::Guard::report();
}

// Which core does what, in every case.
void judgeOwnership() {
    check(seen[0].adcStarts <= 1 && seen[1].adcStarts == 0, "the ADC is core 0's");
    check(seen[1].arms == 0 && seen[1].feeds == 0, "the watchdog is core 0's");
    check(seen[0].passes == 0, "the link's bus is core 1's", seen[0].passes);
    check(seen[0].reboots == 0, "a reboot on request comes from core 1");
}

// Nothing was amiss: no reset, no starvation, no word about core 1, the watchdog fed all the time, the network up.
void judgeHealthy() {
    check(howItEnded() == End::time, "no reset", seconds(endedAt()));
    check(!Health::takeLastStarvation(), "no check starved");
    check(logOf(0).count("core1 stalled") == 0, "no word about a stall");
    check(seen[0].arms == 1 && seen[0].longestUnfed <= 60ms && endedAt() - seen[0].lastFeed <= 60ms,
          "the watchdog fed every turn",
          seconds(seen[0].longestUnfed));
    check(endedAt() - peer->lastEcho < 500ms, "echoes to the end", seconds(peer->lastEcho));
}

// The watchdog reset the chip ten seconds after its last feed, between `from` and `to`.
void judgeWatchdogReset(Time from,
                        Time to) {
    check(howItEnded() == End::watchdog, "the watchdog resets the chip");
    check(endedAt() >= from && endedAt() <= to, "the reset's time", seconds(endedAt()));
    check(endedAt() - seen[0].lastFeed == netWatchdogTimeout,
          "ten seconds after the last feed",
          seconds(endedAt() - seen[0].lastFeed));
}

// Check `name` starved, `silent` at most a turn over its window; the next boot counts a failed run by it.
void judgeStarved(std::string_view          name,
                  std::chrono::milliseconds window) {
    auto const record = nextBoot();
    check(record.verdict == Kvasir::BootGuard::Verdict::failure
            && record.state.lastFailure
                 == static_cast<std::uint8_t>(Kvasir::BootGuard::Failure::starvation),
          "the next boot counts a starved check");
    auto const starvation = Health::takeLastStarvation();
    check(starvation.has_value(), "a starvation record");
    if(!starvation) { return; }
    check(Health::name(starvation->check) == name, "the check's name", starvation->check);
    std::chrono::milliseconds const silent{starvation->silentMs};
    check(silent > window && silent <= window + 60ms,
          "silent just over its window",
          static_cast<double>(silent.count()));
}

void judgeSteady() {
    judgeHealthy();
    auto const guard = Kvasir::BootGuard::state.load();
    check(guard && (guard->flags & Kvasir::BootGuard::healthyThisRun) != 0,
          "the boot guard calls the run healthy");
    check(Core1::running() && logOf(1).count("core1 up") == 1, "core 1 up once");

    // core 0's line: turns, their period, core 1's stack used and size, core 0's used and size
    auto const* const alive = logOf(0).find("core1 alive");
    check(alive != nullptr && alive->count >= 5, "core 0 says that core 1 is alive");
    if(alive != nullptr) {
        auto const& [turns, period, used1, size1, used0, size0, none1, none2] = alive->last;
        check(turns > 1000 && turns <= 2000, "turns of core 1 in two seconds", turns);
        check(period == 2.0, "the watch's period", period);
        check(size1 == static_cast<double>(Core1::stackSize()), "core 1's stack size", size1);
        check(used1 > 4096 && used1 <= static_cast<double>(Core1::stackHighWater()),
              "core 1's stack high-water mark",
              used1);
        check(size0 == static_cast<double>(HW::StackUsage::capacity()),
              "core 0's stack size",
              size0);
        check(used0 > 0 && used0 <= static_cast<double>(HW::StackUsage::used()),
              "core 0's stack high-water mark",
              used0);
    }
    // core 1's own report of its own stack, a slice at a time, and the averages that came across
    auto const* const stack = logOf(1).find("stack: ");
    check(stack != nullptr, "core 1's telemetry reports its stack");
    if(stack != nullptr) {
        check(stack->last[1] == static_cast<double>(Core1::stackSize()),
              "it is core 1's",
              stack->last[1]);
        check(stack->last[0] > 4096
                && stack->last[0] <= static_cast<double>(Core1::stackHighWater()),
              "its high-water mark",
              stack->last[0]);
    }
    auto const* const board = logOf(1).find("vbus: ");
    check(board != nullptr, "core 1's telemetry");
    if(board != nullptr) {
        check(board->last[1] > 19 && board->last[1] < 21,
              "the temperature core 0 measured",
              board->last[1]);
        check(board->last[2] > 4.9 && board->last[2] < 5.1,
              "the voltage core 0 measured",
              board->last[2]);
    }
    std::string const capacity = std::to_string(Core1::stackSize());
    check(peer->reply.contains("\nstack_capacity " + capacity + "\n"),
          "the admin port reports core 1's stack");
}

// Core 1 runs, and serves, before core 0 has started the ADC: no value, not a zero.
void judgeCore0Late() {
    judgeHealthy();
    check(peer->firstEcho < seen[0].adcStarted,
          "the network is up before the ADC",
          seconds(peer->firstEcho));
    auto const* const board = logOf(1).find("vbus: ");
    check(board != nullptr && board->first[1] == DualLog::noNumber
            && board->first[2] == DualLog::noNumber,
          "no value before the ADC has one",
          board != nullptr ? board->first[1] : 0);
    check(board != nullptr && board->last[1] != DualLog::noNumber, "a value afterwards");
}

void judgeLongPass() {
    judgeHealthy();
    check(Health::worstMs(1) > 1800 && Health::worstMs(1) <= 2000,
          "core 0 saw the pass that took 1.9 s",
          Health::worstMs(1));
}

void judgeStallCommand() {
    judgeHealthy();
    check(peer->reply.starts_with("stall 1000 ms"), "the command answered");
    check(Health::worstMs(1) >= 980 && Health::worstMs(1) < 1200,
          "core 0 saw the second it took",
          Health::worstMs(1));
}

void judgeTooLongPass() {
    judgeWatchdogReset(Time{32s}, Time{32s} + 100ms);
    judgeStarved("net.loop", 2s);
    check(logOf(0).count("core1 stalled") == 1 && logOf(0).count("core1 back") == 1,
          "core 0 says both, once");
    check(peer->lastEcho > Time{31s},
          "core 1 came back, and the reset came all the same",
          seconds(peer->lastEcho));
}

void judgeCore1Stops() {
    check(logOf(0).count("core1 stalled") == 1, "core 0 says it, once");
    judgeWatchdogReset(Time{32s}, Time{32s} + 100ms);
    judgeStarved("net.loop", 2s);
}

void judgeCore1NeverTurns() {
    check(DualCore::heartbeat.load() == 0, "no pass at all");
    judgeWatchdogReset(poweredOn + 22s, poweredOn + 22s + 100ms);
    judgeStarved("net.loop", 12s);
}

// Core 0 stops, or sleeps without an interrupt to wake it: the network goes on until the watchdog ends it.
void judgeCore0Stops() {
    judgeWatchdogReset(Time{30s} - 60ms, Time{30s} + 60ms);
    check(endedAt() - peer->lastEcho < 500ms,
          "core 1 served until the reset",
          seconds(peer->lastEcho));
    check(!Health::takeLastStarvation(), "nothing starved: nobody was left to judge");
    auto const record = nextBoot();
    check(record.verdict == Kvasir::BootGuard::Verdict::failure
            && record.state.lastFailure
                 == static_cast<std::uint8_t>(Kvasir::BootGuard::Failure::watchdog),
          "the next boot counts a watchdog reset without a record");
}

// Five minutes after the stack called the link silent: 30 s and three probes a second apart, from the first frame out
// after the last one in - up to 100 ms before the peer fell silent, an echo's period.
void judgeLinkSilent() {
    judgeWatchdogReset(Time{20s} + 343s - 100ms, Time{20s} + 344s);
    judgeStarved("net.link", 300s);
    check(logOf(0).count("core1 stalled") == 0, "core 1 went round all the while");
}

void judgeReboot() {
    check(howItEnded() == End::reboot && seen[1].reboots == 1, "core 1 reboots the chip");
    check(endedAt() >= scenario.commandAt + 400ms && endedAt() < scenario.commandAt + 500ms,
          "right after the reply's 400 ms",
          seconds(endedAt()));
    check(peer->reply.starts_with("rebooting"), "the command answered");
    check(recordAtReboot && (recordAtReboot->flags & Kvasir::BootGuard::plannedResetPending) != 0,
          "the guard's record whole, and marked, before the reset");
    auto const record = nextBoot();
    check(record.verdict == Kvasir::BootGuard::Verdict::planned && record.state.consecutive == 0,
          "the next boot knows that it was asked for",
          static_cast<double>(record.verdict));
}

// Core 0 has stopped and cannot answer: the reboot comes all the same, and the next boot counts a failed run.
void judgeRebootWithoutCore0() {
    check(howItEnded() == End::reboot && seen[1].reboots == 1, "core 1 reboots the chip");
    check(endedAt() < scenario.commandAt + 700ms, "without core 0", seconds(endedAt()));
    check(nextBoot().verdict == Kvasir::BootGuard::Verdict::failure, "a run that failed");
}

constexpr std::array cases{
  Case{.name      = "steady",
       .end       = Time{66s},
       .judge     = &judgeSteady,
       .command   = "status",
       .commandAt = Time{40s}},
  Case{.name = "core0-late", .end = Time{12s}, .judge = &judgeCore0Late, .core0Late = 3s},
  Case{.name       = "long-pass",
       .end        = Time{40s},
       .judge      = &judgeLongPass,
       .longPassAt = Time{20s},
       .longPass   = 1900ms},
  Case{.name      = "stall-command",
       .end       = Time{30s},
       .judge     = &judgeStallCommand,
       .command   = "stall 1000",
       .commandAt = Time{20s}},
  // two periods of core 0's watch and more: core 0 sees the stall and its end
  Case{.name       = "too-long-pass",
       .end        = Time{60s},
       .judge      = &judgeTooLongPass,
       .longPassAt = Time{20s},
       .longPass   = 4500ms},
  Case{.name  = "core1-stops",
       .end   = Time{60s},
       .judge = &judgeCore1Stops,
       .stops = {never, Time{20s}}},
  Case{.name  = "core1-never-turns",
       .end   = Time{60s},
       .judge = &judgeCore1NeverTurns,
       .stops = {never, poweredOn}},
  Case{.name  = "core0-stops",
       .end   = Time{60s},
       .judge = &judgeCore0Stops,
       .stops = {Time{20s}, never}},
  Case{.name = "adc-stops", .end = Time{60s}, .judge = &judgeCore0Stops, .adcStops = Time{20s}},
  Case{.name       = "link-silent",
       .end        = Time{500s},
       .judge      = &judgeLinkSilent,
       .pass       = 10ms,
       .peerSilent = Time{20s}},
  Case{.name      = "reboot",
       .end       = Time{60s},
       .judge     = &judgeReboot,
       .command   = "reboot",
       .commandAt = Time{40s}},
  // the reboot falls into the second in which core 0 marks the run healthy
  Case{.name      = "reboot-when-healthy",
       .end       = Time{60s},
       .judge     = &judgeReboot,
       .command   = "reboot",
       .commandAt = poweredOn + 30s - 410ms},
  Case{.name      = "reboot-without-core0",
       .end       = Time{60s},
       .judge     = &judgeRebootWithoutCore0,
       .stops     = {Time{20s}, never},
       .command   = "reboot",
       .commandAt = Time{21s}},
};

// One case in this process: it ends the process.
[[noreturn]] void run(Case const&   which,
                      std::uint64_t seed) {
    scenario  = which;
    seedOfRun = seed;
    // A core that waits without looking at its clock never hands over: this ends such a run, it judges none.
    (void)::alarm(600);
    if(::socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_NONBLOCK | SOCK_CLOEXEC, 0, wire.data()) != 0
       || ::sem_init(&cores.stopped, 0, 0) != 0)
    {
        std::perror("dual_core_test");
        std::_Exit(2);
    }
    peer = std::make_unique<Peer>(wire[1]);
    startCores();
}

int stepsTo = -1;   // where a run started by runAll() says its Cores::steps

// One run in a process of its own - the application's objects are made once per program: its steps if it passed.
std::optional<std::uint64_t> runApart(Case const&   which,
                                      std::uint64_t seed) {
    std::array<int, 2> pipe{-1, -1};
    if(::pipe2(pipe.data(), O_CLOEXEC | O_NONBLOCK) != 0) { return std::nullopt; }
    std::fflush(stdout);
    auto const child = ::fork();
    if(child == 0) {
        stepsTo = pipe[1];
        run(which, seed);
    }
    int           status = -1;
    std::uint64_t steps  = 0;
    bool const    passed = child > 0 && ::waitpid(child, &status, 0) == child && WIFEXITED(status)
                        && WEXITSTATUS(status) == 0
                        && ::read(pipe[0], &steps, sizeof(steps)) == ssize_t{sizeof(steps)};
    (void)::close(pipe[0]);
    (void)::close(pipe[1]);
    if(passed) { return steps; }
    std::printf("FAILED %.*s, seed %llu\n",
                static_cast<int>(which.name.size()),
                which.name.data(),
                static_cast<unsigned long long>(seed));
    return std::nullopt;
}

// Every case, with the seed given or with three. With three: each is another run, and the first one again the same.
int runAll(std::optional<std::uint64_t> seed) {
    int        failed = 0;
    auto const expect = [&](bool ok, Case const& which, char const* what) {
        if(ok) { return; }
        ++failed;
        std::printf("FAILED %.*s: %s\n",
                    static_cast<int>(which.name.size()),
                    which.name.data(),
                    what);
    };
    for(auto const& which : cases) {
        if(seed) {
            failed += runApart(which, *seed) ? 0 : 1;
            continue;
        }
        std::array<std::optional<std::uint64_t>, 4> const steps{runApart(which, 1),
                                                                runApart(which, 2),
                                                                runApart(which, 3),
                                                                runApart(which, 1)};
        auto const                                        broken
          = std::ranges::count_if(steps, [](auto const& each) { return !each.has_value(); });
        failed += static_cast<int>(broken);
        if(broken != 0) { continue; }
        expect(steps[0] != steps[1] && steps[0] != steps[2] && steps[1] != steps[2],
               which,
               "another seed is another interleaving");
        expect(steps[0] == steps[3], which, "the same seed is the same run");
    }
    std::printf("dual_core_test: %zu cases, %d failed\n", cases.size(), failed);
    return failed == 0 ? 0 : 1;
}
}   // namespace

// ---- Board.hpp ----------------------------------------------------------------------------------

Time Clock::now() {
    if(thisCore > 1) { return std::max(timeOf(0), timeOf(1)); }
    // xorshift64: one to four microseconds a reading
    costs ^= costs << 13U;
    costs ^= costs >> 7U;
    costs ^= costs << 17U;
    spend(Clock::duration{1 + static_cast<Clock::rep>(costs % 4)});
    return timeOf(thisCore);
}

namespace Board {
std::uint32_t core() { return thisCore; }

void enterCore(std::uint32_t core) {
    thisCore                = core;
    DualLog::ringOfThisCore = core;
    // a stream of its own per core and seed, and never zero, which xorshift would stay at
    costs = std::max(2 * seedOfRun + core, std::uint64_t{1}) * 0x9E3779B97F4A7C15ULL;
    waitForTurn();
}

void beforeCore1() {
    cores.time[1].store(cores.time[0].load(std::memory_order_relaxed), std::memory_order_relaxed);
    cores.running[1].store(true, std::memory_order_relaxed);
}

Kvasir::ResetKind resetKind() { return resetBefore; }

void adcStarted() {
    ++seen[thisCore].adcStarts;
    seen[thisCore].adcStarted = timeOf(thisCore);
}

bool waitForInterrupt() {
    auto const now = timeOf(thisCore);
    if(now >= scenario.adcStops || seen[0].adcStarts == 0) {
        // nothing will wake it
        cores.running[thisCore].store(false, std::memory_order_relaxed);
    }
    spend(adcPeriod
          - now.time_since_epoch() % std::chrono::duration_cast<Clock::duration>(adcPeriod));
    return true;
}

void watchdogArm(std::chrono::nanoseconds timeout) {
    ++seen[thisCore].arms;
    seen[thisCore].lastFeed = timeOf(thisCore);
    watchdogFeed(timeout);
}

void watchdogFeed(std::chrono::nanoseconds timeout) {
    auto&      mine = seen[thisCore];
    auto const now  = timeOf(thisCore);
    ++mine.feeds;
    mine.longestUnfed = std::max(mine.longestUnfed, now - mine.lastFeed);
    mine.lastFeed     = now;
    cores.watchdogRunsOut.store(
      (now + std::chrono::duration_cast<Clock::duration>(timeout)).time_since_epoch().count(),
      std::memory_order_relaxed);
}

// Health::holdOff(), the first thing core 0's main does after its stack paint.
void watchdogDisarm() {
    cores.watchdogRunsOut.store(never.time_since_epoch().count(), std::memory_order_relaxed);
    if(scenario.core0Late != 0us) { spend(scenario.core0Late); }
}

void passOver() {
    ++seen[thisCore].passes;
    if(timeOf(thisCore) >= scenario.peerSilent) {
        peer->silent();
    } else {
        peer->turn();
    }
    if(timeOf(thisCore) >= scenario.longPassAt) {
        scenario.longPassAt = never;
        spend(scenario.longPass);
    }
    spend(scenario.pass);
}

void superviseCores() {
    for(int core = 0; core < 2; ++core) {
        while(::sem_wait(&cores.stopped) != 0) {}
    }
    judgeOwnership();
    scenario.judge();
    std::printf("%s %.*s: ended at %.3f s (%s), %u passes, %u echoes, %u feeds\n",
                failures == 0 ? "ok    " : "FAILED",
                static_cast<int>(scenario.name.size()),
                scenario.name.data(),
                seconds(endedAt()),
                howItEnded() == End::time       ? "the case's end"
                : howItEnded() == End::watchdog ? "watchdog"
                                                : "reboot",
                seen[1].passes,
                peer->echoes,
                seen[0].feeds);
    std::fflush(stdout);
    auto const steps = cores.steps.load(std::memory_order_relaxed);
    if(stepsTo >= 0) { (void)::write(stepsTo, &steps, sizeof(steps)); }
    std::_Exit(failures == 0 ? 0 : 1);
}
}   // namespace Board

// ---- the application's --------------------------------------------------------------------------

Kvasir::Net::SecretKey HW::harvestEntropy() { return {.k0 = 1, .k1 = 2}; }

void platformAttach(Eth& eth) {
    eth.attach(wire[0]);
    boardLink = &eth;
}

// The announcement to a log printer takes a while, core 0 turning meanwhile; then the reset stops both cores where they
// are, and what the next boot reads is the guard's record as it is now: core 0 has to be done with it. (Read here, on
// core 1, so that ThreadSanitizer says when it is not.)
void Kvasir::Bootrom::reboot() {
    ++seen[thisCore].reboots;
    spend(50ms);
    recordAtReboot = BootGuard::state.load();
    endRun(End::reboot, timeOf(thisCore));
}

int main(int   argc,
         char* argv[]) {
    std::optional<std::uint64_t> seed{};
    Case const*                  which = nullptr;
    for(int index = 1; index < argc; index += 2) {
        std::string_view const option{argv[index]};
        std::string_view const value{index + 1 < argc ? argv[index + 1] : ""};
        if(option == "--seed" && !value.empty()) {
            seed = std::max(1ULL, std::strtoull(argv[index + 1], nullptr, 10));
        } else if(option == "--case") {
            which = std::ranges::find(cases, value, &Case::name);
            if(which == cases.end()) { which = nullptr; }
        }
        if((option != "--seed" && option != "--case") || value.empty()
           || (option == "--case" && which == nullptr))
        {
            std::fputs("usage: dual_core_test [--case NAME] [--seed N]; the cases:", stderr);
            for(auto const& each : cases) {
                std::fprintf(stderr, " %.*s", static_cast<int>(each.name.size()), each.name.data());
            }
            std::fputs("\n", stderr);
            return 2;
        }
    }
    if(which != nullptr) { run(*which, seed.value_or(1)); }
    return runAll(seed);
}
