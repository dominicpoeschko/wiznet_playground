#pragma once
// Which application-side API the demo services use.
//
// The stack offers two ways to move bytes and they are genuinely different
// code paths, not a style choice: the copying one goes through a
// caller-supplied buffer, the zero-copy one borrows the queue's own storage
// (TCP) or hands the pool packet the frame arrived in straight back out (UDP).
// A bug can easily live in one and not the other - the borrowing views have
// their own commit bookkeeping, and the UDP packet path has its own ownership
// rules.
//
// Every service takes the mode as an argument to its service pass rather than
// holding one, so switching it at runtime ("api copy" / "api nocopy" on the
// admin port) is safe: each pass reads it once and the two paths share no
// state. That is what lets the test suite run the whole thing twice against
// one firmware image instead of two builds and a reflash between them.

#include <cstdint>
#include <string_view>

enum class ApiMode : std::uint8_t { zerocopy, copy };

[[nodiscard]] constexpr std::string_view toString(ApiMode mode) {
    return mode == ApiMode::copy ? std::string_view{"copy"} : std::string_view{"nocopy"};
}
