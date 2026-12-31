#pragma once
// The checked stream of the transfer tests: one table of 2039 bytes, over and
// over, from a transfer's first byte. scripts/checked_stream.py has the same
// generator and checks what arrives byte for byte; why a prime-length table of
// xorshift32's top byte, and not a ramp: TcpSourceService.hpp's head comment
// and checked_stream.py's docstring.
//
// Two forms of the same stream: fillSourcePattern() writes the table once (the
// TCP source sends from it), SourceStream makes it a byte at a time with four
// bytes of state and no table (the USB tty's blast, where 2 KB of RAM for a
// test pattern is not worth it). The static_asserts below tie both to each
// other and to the first bytes checked_stream.py asserts.

#include <array>
#include <cstddef>
#include <cstdint>
#include <span>

inline constexpr std::size_t sourcePatternSize = 2039;

// xorshift32 (Marsaglia, "Xorshift RNGs", 2003: the triple 13, 17, 5) from
// 0x9E3779B9; a byte is the state's top one.
inline constexpr std::uint32_t sourcePatternSeed = 0x9E37'79B9U;

constexpr std::uint32_t sourcePatternStep(std::uint32_t state) {
    state ^= state << 13U;
    state ^= state >> 17U;
    state ^= state << 5U;
    return state;
}

constexpr void fillSourcePattern(std::span<std::byte> table) {
    std::uint32_t state = sourcePatternSeed;
    for(auto& entry : table) {
        state = sourcePatternStep(state);
        entry = static_cast<std::byte>(state >> 24U);
    }
}

// The stream from its first byte on, generated as it is sent: the table's
// generator, started again every sourcePatternSize bytes.
class SourceStream {
public:
    constexpr std::byte next() {
        if(position_ == sourcePatternSize) {
            state_    = sourcePatternSeed;
            position_ = 0;
        }
        state_ = sourcePatternStep(state_);
        ++position_;
        return static_cast<std::byte>(state_ >> 24U);
    }

private:
    std::uint32_t state_{sourcePatternSeed};
    std::size_t   position_{0};
};

// The table's first bytes, as scripts/checked_stream.py asserts them of its
// own generator: a change to one of the two alone does not build.
static_assert([] {
    std::array<std::byte, 4> head{};
    fillSourcePattern(head);
    return head == std::array{std::byte{0x51}, std::byte{0xE0}, std::byte{0x7B}, std::byte{0x01}};
}());

// SourceStream is the table, over and over: one whole period and the start of
// the next.
static_assert([] {
    std::array<std::byte, sourcePatternSize> table{};
    fillSourcePattern(table);
    SourceStream stream{};
    for(std::size_t i = 0; i < sourcePatternSize + 8; ++i) {
        if(stream.next() != table[i % sourcePatternSize]) { return false; }
    }
    return true;
}());
