#pragma once
// The stack report `status` prints, of a process: nothing is painted and nothing measured.
#include <cstdint>

namespace HW {
struct StackReport {
    [[nodiscard]] static std::uint32_t used() { return 0; }

    [[nodiscard]] static std::uint32_t capacity() { return 0; }
};
}   // namespace HW
