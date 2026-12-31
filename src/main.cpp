#include "NetMain.hpp"

#ifdef USE_DUAL_CORE

// Core 1: the network, and nothing else. By the time this runs core 1's own
// Startup list (SPI, its DMA line, its fault handler) has completed; core 0 is
// still inside its Startup, so the ADC is not sampling yet and the entropy
// harvest below is the first thing on this core that touches a peripheral
// core 0 never does.
void core1Main() {
    UC_LOG_I("core1 up: cpuid={} stack {} B", Kvasir::Sio::cpuId(), Core1::stackSize());
    RemoteSampler sampler{};
    netMain(sampler);
}

// Core 0: the board, and an eye on core 1. The preamble is the same as the
// single-core build's; what follows is a watch loop, not a service loop.
int main() {
    HW::StackUsage::paint();
    // A watchdog reset leaves the RP2350's watchdog running: stopped until the supervisor's first turn arms it.
    Health::holdOff();

    // the boot line (version, reset cause, what the run before ended in) came from Boot::Report before main
    UC_LOG_D("Reset cause: {}, sources: {}", Kvasir::PM::resetCause(), Kvasir::PM::resetSources());
    Health::logReport();   // a check the run before starved, by name

    // The ADC lives here: its DMA channel and interrupt line are core 0's.
    // Core 1's telemetry reads the averages through the atomics.
    Sampler sampler{};

    UC_LOG_I("core0: core1 running={}, core1 stack {} B", Core1::running(), Core1::stackSize());

    // Every two seconds the heartbeat must have moved. It stops when core 1
    // faults (its own handler logs that on channel 3), when the loop wedges,
    // or when a debugger halts core 1 alone; all three are one line here
    // rather than a silent device. No relaunch: the network body keeps its
    // Node in a function-local static that a re-entered core1Main would meet
    // half-dead. What brings core 1 back is the watchdog: its beats stop with
    // it, the net.loop check starves and the chip resets (NetHealthChecks.hpp).
    constexpr auto watchPeriod = std::chrono::seconds{2};
    constexpr auto alivePeriod = std::chrono::seconds{10};

    auto          lastWatch = Clock::now();
    auto          lastAlive = lastWatch;
    std::uint32_t lastBeat  = DualCore::heartbeat.load(std::memory_order_relaxed);
    bool          stalled   = false;

    while(true) {
        auto const now = Clock::now();
        if(now - lastWatch >= watchPeriod) {
            lastWatch       = now;
            auto const beat = DualCore::heartbeat.load(std::memory_order_acquire);
            if(beat == lastBeat) {
                if(!stalled) { UC_LOG_E("core1 stalled: no service-loop turn in {}", watchPeriod); }
                stalled = true;
            } else {
                if(stalled) { UC_LOG_I("core1 back: {} turns since the stall", beat - lastBeat); }
                stalled = false;
                if(now - lastAlive >= alivePeriod) {
                    lastAlive = now;
                    UC_LOG_D(
                      "core1 alive: {} turns/{}, stack high-water {} of {} B; core0 stack {} of {} "
                      "B",
                      beat - lastBeat,
                      watchPeriod,
                      Core1::stackHighWater(),
                      Core1::stackSize(),
                      HW::StackUsage::used(),
                      HW::StackUsage::capacity());
                }
            }
            lastBeat = beat;
        }
        // No turnEthBus() here: the SPI master is core 1's (netMain turns it).
        Runtime::StackProtector::turn();
        // the boot guard: a run this long is healthy; and a reboot on request, asked for on core 1
        DualCore::PlannedReset::turn<Runtime::Guard>();
        Startup::runChipEntries<Kvasir::Hook::MainLoop>();   // RP: the degraded boot's switch-up
        // The watchdog, fed while core 1's checks beat (NetHealth.hpp). This loop sleeps between interrupts, the
        // ADC's DMA completion every ~20 ms: a turn every ~20 ms, the supervisor judging every period it sees.
        healthTurn();
    #ifdef WIZNET_IRQ_LOAD
        // a load asked for on this core
        HW::IrqLoadLever::core0Turn();
    #endif
        // Sleep until the next interrupt (the ADC's DMA completion, every
        // ~20 ms) rather than spin: both cores fetch from the same flash
        // through one XIP cache and share the bus, and a core that busy-polls
        // a timer takes cycles from the one doing the work. Measured on the
        // W5500 board (2026-09-04, net_test -t -m all --api both): with core 0
        // spinning, UDP download was 19.7/21.3 Mbit/s (nocopy/copy) against
        // 26.4/28.0 single-core; with this wfi it is 21.6/22.8, and every TCP
        // figure matches or beats the single-core image (echo 8.65 vs 8.76,
        // upload 21.4 vs 19.0, download 14.3 vs 14.0). The remaining UDP
        // download gap is an open question in docs/TODO.md.
        Kvasir::Core::wfi();
    }
}

#else

int main() {
    // FIRST, before anything builds a deep frame: whatever is already on the
    // stack when this runs cannot be told apart from stack used later, so
    // every line above it costs measurement accuracy.
    HW::StackUsage::paint();
    // A watchdog reset leaves the RP2350's watchdog running: stopped until the supervisor's first turn (netMain's
    // loop) arms it (NetHealth.hpp).
    Health::holdOff();

    // the boot line came from Boot::Report before main; this line adds the sources (device_health.py parses it)
    // Cause AND every bit behind it: the cause is a summary, and the sticky
    // POWMAN bits it summarises can outlive the reset that set them. See
    // PM::resetSources().
    UC_LOG_D("Reset cause: {}, sources: {}", Kvasir::PM::resetCause(), Kvasir::PM::resetSources());
    Health::logReport();   // a check the run before starved, by name

    #ifdef USE_LAN8650
    // Before the driver takes the bus: which of the six wires are connected.
    // See T1sWiringProbe.hpp - `RESETC never appeared` cannot tell a missing
    // clock from an unpowered part, and this can.
    HW::T1sWiringProbe<Clock>::run();
    #endif

    Sampler sampler{};
    netMain(sampler);
}

#endif

template struct Kvasir::Startup::Start<Startup>;
