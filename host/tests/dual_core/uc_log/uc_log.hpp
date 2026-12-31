#pragma once
// uc_log of the dual-core test: every line is kept by the core that logged it, as the RTT log keeps one ring per core
// (src/kvasir_config.hpp) - the format string, how often it came, and the numbers of its first and its last arguments.
// A ring has one writer, so nothing here is shared: the test reads them when both cores have stopped.
#include <algorithm>
#include <array>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <limits>
#include <optional>
#include <string_view>
#include <type_traits>

namespace DualLog {
inline constexpr std::size_t maxValues = 8;
// What an argument that is no number, or an optional without one, is kept as.
inline constexpr double noNumber = std::numeric_limits<double>::infinity();

using Values = std::array<double, maxValues>;

struct Line {
    char const*   format{nullptr};
    std::uint32_t count{0};
    Values        first{};
    Values        last{};
};

struct Ring {
    std::array<Line, 256> lines{};

    [[nodiscard]] Line const* find(std::string_view prefix) const {
        auto const* const at = std::ranges::find_if(lines, [&](Line const& line) {
            return line.format != nullptr && std::string_view{line.format}.starts_with(prefix);
        });
        return at == lines.end() ? nullptr : at;
    }

    [[nodiscard]] std::uint32_t count(std::string_view prefix) const {
        auto const* const line = find(prefix);
        return line == nullptr ? 0 : line->count;
    }
};

inline std::array<Ring, 2>        rings{};
inline thread_local std::uint32_t ringOfThisCore{0};

template<typename T>
double number(T const& value) {
    if constexpr(std::is_arithmetic_v<T>) {
        return static_cast<double>(value);
    } else if constexpr(requires { value.count(); }) {
        return std::chrono::duration<double>{value}.count();
    } else if constexpr(requires { value.has_value(); }) {
        return value ? number(*value) : noNumber;
    } else {
        return noNumber;
    }
}

template<typename... Args>
void keep(char const* format,
          Args const&... args) {
    static_assert(sizeof...(Args) <= 16);
    std::array<double, 16> const all{number(args)...};
    Values                       values{};
    std::ranges::copy_n(all.begin(), maxValues, values.begin());
    for(auto& line : rings[ringOfThisCore].lines) {
        if(line.format == nullptr) {
            line.format = format;
            line.first  = values;
        } else if(line.format != format) {
            continue;
        }
        ++line.count;
        line.last = values;
        return;
    }
}
}   // namespace DualLog

#define UC_LOG_T(...) ::DualLog::keep(__VA_ARGS__)
#define UC_LOG_D(...) ::DualLog::keep(__VA_ARGS__)
#define UC_LOG_I(...) ::DualLog::keep(__VA_ARGS__)
#define UC_LOG_W(...) ::DualLog::keep(__VA_ARGS__)
#define UC_LOG_E(...) ::DualLog::keep(__VA_ARGS__)
#define UC_LOG_C(...) ::DualLog::keep(__VA_ARGS__)
