#pragma once
// Who may use the admin port (8083, main.cpp): the prefixes admitted besides link-local and the token a client sends
// first - both from the build, never from this source. CMakeLists.txt defines WIZNET_ADMIN_ALLOW (comma separated,
// "10.42.0.0/24,fd00::/8") and WIZNET_ADMIN_TOKEN (empty: none) on every image, from the cache variables of the same
// names; kvasir_devices docs/Net/LineCommandServer.md "Who may ask" is what the server does with them.

#include <array>
#include <cstddef>
#include <kvasir/Net/IpAddr.hpp>
#include <string_view>

namespace AdminAccess {

// Spelled with their lengths: either may be "" (a build configured without one).
inline constexpr std::string_view allowText{WIZNET_ADMIN_ALLOW, sizeof(WIZNET_ADMIN_ALLOW) - 1};
inline constexpr std::string_view token{WIZNET_ADMIN_TOKEN, sizeof(WIZNET_ADMIN_TOKEN) - 1};

namespace Detail {
    // The comma-separated entries of allowText, one by one.
    template<typename F>
    consteval void forEachEntry(F&& visit) {
        std::string_view rest = allowText;
        while(!rest.empty()) {
            auto const comma = rest.find(',');
            visit(rest.substr(0, comma));
            if(comma == std::string_view::npos) { break; }
            rest.remove_prefix(comma + 1);
        }
    }

    consteval std::size_t entries() {
        std::size_t n = 0;
        forEachEntry([&](std::string_view) { ++n; });
        return n;
    }

    consteval bool allParse() {
        bool ok = true;
        forEachEntry([&](std::string_view entry) {
            ok = ok && Kvasir::Net::IpPrefix::fromText(entry).has_value();
        });
        return ok;
    }
}   // namespace Detail

static_assert(
  Detail::allParse(),
  "WIZNET_ADMIN_ALLOW: an entry is no prefix - comma separated, each like 198.51.100.0/24 or "
  "2001:db8::/32 (CMakeLists.txt)");
// The server's line buffer is 128 bytes (LineCommandServer InSize); a longer token could never be presented.
static_assert(token.size() <= 128,
              "WIZNET_ADMIN_TOKEN: longer than the admin port's 128-byte line");

// The admitted prefixes, parsed at compile time; static storage, so the server's view of them never dangles.
inline constexpr auto allowed = []() consteval {
    std::array<Kvasir::Net::IpPrefix, Detail::entries()> out{};
    std::size_t                                          i = 0;
    Detail::forEachEntry(
      [&](std::string_view entry) { out[i++] = *Kvasir::Net::IpPrefix::fromText(entry); });
    return out;
}();

}   // namespace AdminAccess
