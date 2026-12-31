#pragma once
// The stack report of a process: nothing is painted and nothing measured. The admin commands print it all the same. The
// dual-core programs paint and measure core 1's stack as the board does: theirs is in dual/Platform.hpp.
#ifdef USE_DUAL_CORE
    #include <Platform.hpp>
#else
    #include <cstdint>

namespace HW {
struct StackReport {
    [[nodiscard]] static std::uint32_t used() { return 0; }

    [[nodiscard]] static std::uint32_t capacity() { return 0; }
};
}   // namespace HW
#endif
