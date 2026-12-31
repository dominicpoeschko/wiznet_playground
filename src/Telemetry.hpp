#pragma once
// The half-second report: board sensors, stack high-water mark, main-loop
// rate, and everything in the network stack and the driver that MOVED.
//
// Two rules this file exists to keep. It re-bases its timer instead of
// accumulating, because `next += 500ms` means that after any stall longer than
// the period (a soak flood, an SPI retry storm, a role switch) it fires on
// consecutive iterations until it catches up - each doing two ADC reads and a
// full counter diff, extending the very stall it is reacting to. And it prints
// the stack figure only when it MOVES: a number printed every half second is
// wallpaper, while one that appears exactly when the deepest call path so far
// got deeper is a measurement.

#include "StackReport.hpp"
#include "services/NetMetrics.hpp"

#include <Platform.hpp>
#include <chrono>
#include <cstdint>
#include <optional>
#include <uc_log/uc_log.hpp>

template<typename Eth, typename Clock, typename Sampler>
class Telemetry {
public:
    struct Config {
        std::uint8_t              temperatureChannel{};
        std::uint8_t              vsysChannel{};
        bool                      hasVsys{false};
        std::chrono::milliseconds interval{std::chrono::milliseconds{500}};
    };

    Telemetry(Eth&     eth,
              Sampler& sampler,
              Config   config)
      : eth_{eth}
      , sampler_{sampler}
      , config_{config} {}

    // Once per main-loop iteration: the loop rate is the cheapest early
    // warning there is. ~4900 per 500 ms idle (release_log, 2026-11-04); pinned near 499 with no traffic
    // means one millisecond is being burnt per iteration, which has always
    // meant a wedged SPI command queue.
    void countLoop() { ++loops_; }

    // Temperature and loop rate are worth logging with the link down too.
    static constexpr auto pump = Kvasir::Net::Pump::always;

    // Tick, not now: see Tick.hpp.
    template<typename TickT>
    void service(TickT const& tick) {
        auto const now = tick.now;
        if(now < next_) { return; }
        next_ = now + config_.interval;

        auto const                   temperatureRaw = sampler_.read(config_.temperatureChannel);
        std::optional<std::uint16_t> vsysRaw{};
        if(config_.hasVsys) { vsysRaw = sampler_.read(config_.vsysChannel); }

        [[maybe_unused]] auto const temperature
          = temperatureRaw ? std::optional{toCelsius(*temperatureRaw)} : std::nullopt;
        [[maybe_unused]] auto const vsys
          = vsysRaw ? std::optional{toVsysVolts(*vsysRaw)} : std::nullopt;
        [[maybe_unused]] bool const vbus = readVbus();

        // A slice per tick, not the whole stack: used() read 344 KiB here, a
        // ~2 ms stall of the network loop every tick (PaintSweep).
        if(auto const used = stackSweep_.step(stackSweepWords); used > stackSeen_) {
            stackSeen_ = used;
            UC_LOG_D("stack: {} of {} bytes ever used ({}%)",
                     used,
                     HW::StackReport::capacity(),
                     HW::StackUsage::percentOf(used, HW::StackReport::capacity()));
        }

        UC_LOG_D("vbus: {:<5}, ucTemp: {:.1f} C, vsys: {:.2f} V, loops/500ms: {}",
                 vbus,
                 temperature,
                 vsys,
                 loops_);
        loops_ = 0;

        counters_.service(tick);
    }

private:
    // 12-bit ADC referenced to 3.3 V; GPIO29 sees VSYS through a 1/3 divider.
    static constexpr float adcToVolts  = 3.3F / 4096.0F;
    static constexpr float vsysDivisor = 3.0F;

    // RP2350 datasheet transfer function: Vbe at 27 C = 0.706 V, slope
    // -1.721 mV/C.
    static float toCelsius(std::uint16_t raw) {
        float const volts = static_cast<float>(raw) * adcToVolts;
        return 27.0F - (volts - 0.706F) / 0.001721F;
    }

    static float toVsysVolts(std::uint16_t raw) {
        return static_cast<float>(raw) * adcToVolts * vsysDivisor;
    }

    Eth&                            eth_;
    Sampler&                        sampler_;
    Config                          config_;
    NetMetrics::ChangeReporter<Eth> counters_{eth_};
    typename Clock::time_point      next_{};
    std::size_t                     stackSeen_{0};
    // 2048 words (8 KiB) per 500 ms tick, ~50 us: a sweep of the single-core
    // image's 344 KiB completes in ~21 s, core 1's 48 KiB in 3 s.
    static constexpr std::size_t stackSweepWords = 2048;
    HW::PaintSweep               stackSweep_{HW::StackReport::sweep()};
    // Only ever read by UC_LOG_D, which compiles away when logging is off.
    [[maybe_unused]] std::uint32_t loops_{0};
};
