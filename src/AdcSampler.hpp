#pragma once
// The ADC's averages, written by the core that owns the ADC and read by any (ApplicationConfig.hpp names the ADC;
// host/dual runs it on two threads).
#include <array>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <optional>
#include <span>

// Continuously averages the round-robin ADC channels filled by DMA.
// Reads are safe from the main loop via acquire/release atomics - and from the other
// core, which is how the dual-core build's telemetry gets its numbers: the ADC and its
// DMA interrupt are core 0's, the reader is core 1. `started_` is what makes a read
// before the constructor has run (core 1 starts before main() on core 0) answer "no
// value" rather than the zero the array holds until then.
template<typename Adc_>
struct AdcSampler {
    static constexpr std::uint8_t kMaxChannels = 9;

    inline static std::array<std::atomic<std::int32_t>, kMaxChannels> latest_{};
    inline static std::atomic<bool>                                   started_{false};

    AdcSampler() {
        for(auto& v : latest_) { v.store(-1, std::memory_order_relaxed); }
        Adc_::start([](std::span<std::uint16_t> samples, std::size_t firstSlot) {
            adcCallback(samples, firstSlot);
        });
        started_.store(true, std::memory_order_release);
    }

    static std::optional<std::uint16_t> read(std::uint8_t channel) {
        if(!started_.load(std::memory_order_acquire)) { return std::nullopt; }
        if(channel >= kMaxChannels) { return std::nullopt; }
        std::int32_t v = latest_[channel].load(std::memory_order_acquire);
        if(v < 0) { return std::nullopt; }
        return static_cast<std::uint16_t>(v);
    }

private:
    // The driver hands over only buffers whose channel attribution the hardware confirmed,
    // with the channel-table slot of the first sample: no count of our own to drift.
    static void adcCallback(std::span<std::uint16_t> samples,
                            std::size_t              firstSlot) {
        // Accumulate per-channel sums over this DMA buffer.
        std::array<std::uint32_t, kMaxChannels> sums{};
        std::array<std::uint32_t, kMaxChannels> counts{};

        for(std::size_t i = 0; i < samples.size(); ++i) {
            std::uint8_t const ch = Adc_::channelAt(firstSlot, i);
            if(ch < kMaxChannels) {
                sums[ch] += samples[i];
                ++counts[ch];
            }
        }

        for(std::uint8_t ch = 0; ch < kMaxChannels; ++ch) {
            if(counts[ch] > 0) {
                latest_[ch].store(static_cast<std::int32_t>(sums[ch] / counts[ch]),
                                  std::memory_order_release);
            }
        }
    }
};
