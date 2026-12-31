#pragma once
// Stack high-water measurement by painting.
//
// WHY. This image reserves 246 KiB of a 520 KiB part for stack and nothing had
// ever measured how much of that is actually touched. The existing
// `Kvasir::StackProtector` is a 32-byte sentinel at the very bottom: it answers
// "did the stack run all the way off the end", which is binary and far too
// late. Between "fine" and "dead" there was no number at all, and the reserve
// was therefore neither justified nor challengeable - the one thing standing
// between this project and ~240 KiB of RAM it might not need.
//
// It also settles an accounting confusion worth writing down, because both
// numbers look authoritative and neither is what you want:
//
//   arm-none-eabi-size    bss 489400   = .stack (252400) + .bss (237000)
//   the linker's report   ram  263 KB  = .data + .bss + .noInit, NO .stack
//
// So `size` hides the stack inside bss, and the linker report omits it
// entirely - which is why the same image looked like "94 % full" one way and
// "50 % full" the other. Section sizes are the honest view: .stack 252400 +
// .bss 237000 + .noInit 32768 + .data 76 = ~510 KiB of 520 KiB committed.
// Nearly all of the apparent headroom is this reserve.
//
// HOW. Fill the unused stack with a marker at startup, then look for the
// deepest word that is no longer the marker. Cost is one pass at boot and a
// scan whenever someone asks; nothing on the hot path.
//
// LIMIT worth knowing: a genuinely used word that happens to hold exactly the
// marker value is skipped, so this can only ever UNDER-report. The marker is
// chosen to be an unlikely pointer, length or ASCII run for that reason. Treat
// the number as a floor, not a guarantee, and keep the reserve above it.

#include <cstddef>
#include <cstdint>
#include <kvasir/Port/LinkerSymbols.hpp>   // _LINKER_stack_start_ (low, the stack grows DOWN to it) / _LINKER_stack_end_ (initial SP)

namespace HW {

// The high-water mark of a painted stack, read a slice at a time: each step() reads at most `words` more and
// returns what the last COMPLETED sweep found (0 until the first one completes).
//
// WHY. Telemetry asked used() every 500 ms on the network loop's own core, and used() reads the whole untouched
// region to find the deepest touched word - 344 KiB on the single-core image, a ~2 ms stall per tick (0.4 % of
// every PC profile; 2026-11-04), during which nothing reads the W5500's receive ring. A slice of 2048 words is
// ~50 us.
//
// A sweep can only lag the truth, never exceed it, and never goes down: it reads up from the bottom and stops at
// the first word that is not the marker, and a painted word never becomes the marker again, so the next sweep stops
// there or deeper.
class PaintSweep {
public:
    PaintSweep(std::uint32_t const* begin,
               std::uint32_t const* end,
               std::uint32_t        marker)
      : begin_{begin}
      , end_{end}
      , cursor_{begin}
      , marker_{marker} {}

    std::size_t step(std::size_t words) {
        auto const        left = static_cast<std::size_t>(end_ - cursor_);
        auto const* const stop = cursor_ + (words < left ? words : left);
        while(cursor_ < stop && *cursor_ == marker_) { ++cursor_; }
        if(cursor_ < stop
           || cursor_ == end_) {   // the deepest touched word, or the top: this sweep is done
            found_  = static_cast<std::size_t>(end_ - cursor_) * sizeof(std::uint32_t);
            cursor_ = begin_;
        }
        return found_;
    }

private:
    std::uint32_t const* begin_;
    std::uint32_t const* end_;
    std::uint32_t const* cursor_;
    std::uint32_t        marker_;
    std::size_t          found_{0};
};

struct StackUsage {
    // Not a plausible pointer into this part's address space, not a small
    // length, not printable ASCII.
    static constexpr std::uint32_t marker = 0x5741'544DU;

    // `.stackProtector` lives at the bottom of the region and owns its own
    // sentinel; painting over it would break the overflow check.
    static constexpr std::size_t protectorBytes = 32;

    // Never paint right up to the live frame: paint() itself, and whatever
    // called it, are using stack that must survive.
    static constexpr std::size_t margin = 512;

    static std::uintptr_t low() {
        return reinterpret_cast<std::uintptr_t>(&_LINKER_stack_start_) + protectorBytes;
    }

    static std::uintptr_t high() { return reinterpret_cast<std::uintptr_t>(&_LINKER_stack_end_); }

    static std::size_t capacity() { return static_cast<std::size_t>(high() - low()); }

    // Call once, as early as possible - anything already on the stack when
    // this runs is indistinguishable from stack that was used later.
    [[gnu::noinline]] static void paint() {
        std::uint32_t here  = 0;
        auto const    sp    = reinterpret_cast<std::uintptr_t>(&here);
        auto const    from  = (low() + 3U) & ~std::uintptr_t{3};
        auto const    limit = sp > margin ? (sp - margin) & ~std::uintptr_t{3} : from;
        if(limit <= from) { return; }
        for(auto* p = reinterpret_cast<std::uint32_t*>(from);
            p < reinterpret_cast<std::uint32_t*>(limit);
            ++p)
        {
            *p = marker;
        }
    }

    // Bytes between the deepest point the stack ever reached and its top. Reads the whole painted region - ~88 k
    // words, ~2 ms at 250 MHz here - so it is for answers someone asked for (the admin port), not for a loop: a
    // periodic report takes sweep().
    static std::size_t used() {
        auto const*       p   = first();
        auto const* const end = top();
        while(p < end && *p == marker) { ++p; }
        return static_cast<std::size_t>(reinterpret_cast<std::uintptr_t>(end)
                                        - reinterpret_cast<std::uintptr_t>(p));
    }

    // Percent of the reservation ever touched, for a one-line log.
    static std::uint32_t usedPercent() { return percentOf(used(), capacity()); }

    static std::uint32_t percentOf(std::size_t used,
                                   std::size_t capacity) {
        if(capacity == 0) { return 0; }
        return static_cast<std::uint32_t>((static_cast<std::uint64_t>(used) * 100U) / capacity);
    }

    // The same number a slice at a time, for a periodic report (PaintSweep above).
    static PaintSweep sweep() { return PaintSweep{first(), top(), marker}; }

private:
    static std::uint32_t const* first() {
        return reinterpret_cast<std::uint32_t const*>((low() + 3U) & ~std::uintptr_t{3});
    }

    static std::uint32_t const* top() { return reinterpret_cast<std::uint32_t const*>(high()); }
};

}   // namespace HW
