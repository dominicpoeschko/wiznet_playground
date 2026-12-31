#pragma once
// The radio's two networks - the one it joins as a station and the one it serves as an access point - stored in the
// flash and given at run time, never by the source or the build (CLAUDE.md: "Secrets never live in a config struct or
// a build flag"). They were cache variables passed as -D defines once, and so sat in build.ninja, in
// compile_commands.json and in every radio image's flash.
//
//   wifi                                     what is stored, never what it is (`station 1`, `store stored`, ...)
//   wifi sta <ssid hex> [<passphrase hex>]   the station's network; no passphrase: an open network
//   wifi ap <ssid hex> <passphrase hex>      the access point's; one without a passphrase is refused
//   wifi forget sta|ap                       clears one, from the next boot on
//
// Hex, two digits an octet: an SSID is up to 32 arbitrary octets, spaces included, and a command line is split at
// spaces. scripts/wifi_settings.py sends these from a credentials file, and writes the same cell as an Intel hex for a
// board that has no network yet (it has none until something is stored). Neither a reply nor a log line repeats a
// value: they say that something is stored, never what.
//
// WHEN THEY ARE USED. At boot, configure() hands what the store holds to the driver; the boot role starts from it.
// Without a station network the radio does not join and says so once; ProvisionFallback raises the stored access point
// after its grace, whose admin port takes `wifi sta`. A `wifi sta` that arrives while the station has not joined is
// joined at once - the radio that waited for credentials goes on by itself; while it is joined (or serving as the
// access point) it is kept for the next join (`mode sta`, a lost link, a reboot), since joining now would drop the
// connection the reply is on. On the fallback's access point that next join comes by itself, once nobody has been
// heard on it for a while (ProvisionFallback::apUnused).
//
// THE STORE. A Kvasir::Flash::CellStore (Kvasir_SDK Runtime/CellStore.hpp) in two sectors of their own: a store that
// a power cut interrupts leaves the cell before it. A store that fails (the flash refused a program, XIP timing not
// trusted at this clock, ...) keeps the values in use until a reset and is tried again by itself, after a pause that
// doubles from retryFirst up to retryLongest (Kvasir::Backoff, as CellEeprom's RetryingStore does): an error recovers
// by itself, and a flash that keeps refusing is not erased (interrupts masked) every few seconds for good.
//
// THE CELL. What a cell holds and where it is - two sectors at flash byte 0x1FB000 - are kvasir_devices' definition,
// Kvasir::CYW43::StoredNetworks (Cyw43StoredNetworks.hpp says why there): another firmware that takes them from there
// finds the networks this one stored, and the other way round.

#include <algorithm>
#include <array>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <kvasir/Net/LineCommandServer.hpp>
#include <kvasir/Net/drivers/Cyw43/Cyw43StoredNetworks.hpp>
#include <kvasir/Util/Backoff.hpp>
#include <optional>
#include <span>
#include <string_view>
#include <uc_log/uc_log.hpp>

namespace WifiSettings {

// One role's network as the cell holds it, and the cell: the station's and the access point's, 196 bytes without
// padding (CellStore hashes and compares T's bytes).
using Network = Kvasir::CYW43::StoredNetwork;
using Stored  = Kvasir::CYW43::StoredNetworks;

inline constexpr std::uint32_t flashOffset  = Stored::flashOffset;
inline constexpr std::uint32_t flashSectors = Stored::flashSectors;

enum class Refusal : std::uint8_t {
    notHex,
    ssidEmpty,
    ssidTooLong,
    passphraseTooLong,
    passphraseTooShort,
    accessPointWithoutPassphrase,
};

constexpr std::string_view describe(Refusal r) {
    switch(r) {
    case Refusal::notHex:             return "not hex (two digits an octet)";
    case Refusal::ssidEmpty:          return "SSID is empty";
    case Refusal::ssidTooLong:        return "SSID exceeds 32 octets";
    case Refusal::passphraseTooLong:  return "passphrase exceeds 64 characters";
    case Refusal::passphraseTooShort: return "passphrase is under 8 characters";
    case Refusal::accessPointWithoutPassphrase:
        return "an access point needs a passphrase: an open one is not served";
    }
    return "unknown";
}

// A station may join an open network (no passphrase); a passphrase it is given is a WPA2 one, 8 to 64 characters.
[[nodiscard]] constexpr std::optional<Refusal> checkStation(std::string_view ssid,
                                                            std::string_view passphrase) {
    if(ssid.empty()) { return Refusal::ssidEmpty; }
    if(ssid.size() > Network{}.ssid.size()) { return Refusal::ssidTooLong; }
    if(passphrase.size() > Network{}.passphrase.size()) { return Refusal::passphraseTooLong; }
    if(!passphrase.empty() && passphrase.size() < 8) { return Refusal::passphraseTooShort; }
    return std::nullopt;
}

// The access point this device serves is never open: anybody in range would be on the network its admin port is on.
[[nodiscard]] constexpr std::optional<Refusal> checkAccessPoint(std::string_view ssid,
                                                                std::string_view passphrase) {
    if(passphrase.empty() && !ssid.empty() && ssid.size() <= Network{}.ssid.size()) {
        return Refusal::accessPointWithoutPassphrase;
    }
    return checkStation(ssid, passphrase);
}

// `hex` into `out`: the octets' count, nullopt for an odd length, a character that is not a hex digit or more octets
// than `out` holds.
[[nodiscard]] constexpr std::optional<std::size_t> decodeHex(std::string_view hex,
                                                             std::span<char>  out) {
    constexpr auto digit = [](char c) -> int {
        if(c >= '0' && c <= '9') { return c - '0'; }
        if(c >= 'a' && c <= 'f') { return c - 'a' + 10; }
        if(c >= 'A' && c <= 'F') { return c - 'A' + 10; }
        return -1;
    };
    if(hex.size() % 2 != 0 || hex.size() / 2 > out.size()) { return std::nullopt; }
    for(std::size_t i = 0; i != hex.size() / 2; ++i) {
        int const hi = digit(hex[2 * i]);
        int const lo = digit(hex[(2 * i) + 1]);
        if(hi < 0 || lo < 0) { return std::nullopt; }
        out[i] = static_cast<char>((hi * 16) + lo);
    }
    return hex.size() / 2;
}

// Where the store stands, for `wifi` and the tests.
enum class StoreState : std::uint8_t {
    empty,    // no valid cell: nothing was ever stored (or every cell is damaged)
    stored,   // what is in use is what the flash holds
    pending,   // the last change is in use but not in the flash yet: tried again after a doubling pause
};

constexpr std::string_view describe(StoreState s) {
    switch(s) {
    case StoreState::empty:   return "empty";
    case StoreState::stored:  return "stored";
    case StoreState::pending: return "pending";
    }
    return "unknown";
}

// `Cells`: a store of Stored with CellStore's load(T&) and store(T) (and its CellError); `Eth`: the radio's driver
// (Cyw43Raw), or a test's stand-in with the same members.
template<typename Eth, typename Cells>
class Service {
public:
    using Clock             = typename Eth::Clock;
    using time_point        = typename Clock::time_point;
    using AccessPointConfig = typename Eth::AccessPointConfig;

    // A failed store is tried again after retryFirst, then after a pause that doubles up to retryLongest: a flash
    // write masks interrupts for a sector erase (tens of ms), so not on every pass, and a flash that keeps refusing
    // is not worn out by a fixed short period. The first success starts over.
    struct RetryPauses {
        static constexpr std::chrono::seconds first{10};
        static constexpr std::chrono::minutes longest{10};
    };

    static constexpr auto retryFirst   = RetryPauses::first;
    static constexpr auto retryLongest = RetryPauses::longest;

    // Pumped while the link is down too: a radio without credentials is never up, and a failed store is retried
    // whatever the link does.
    static constexpr auto pump = Kvasir::Net::Pump::always;

    // `accessPoint`: the access point's addresses and channel, the application's; its SSID and passphrase are the
    // store's.
    Service(Eth&                     eth,
            AccessPointConfig const& accessPoint)
      : eth_{eth}
      , accessPoint_{accessPoint} {}

    // At boot, before the boot role starts: the stored networks into the driver. Out of line and cold: it runs once,
    // and netMain (KVASIR_HOT_FUNC) would otherwise carry a copy of it in SRAM.
    [[gnu::noinline,
      gnu::cold]] void
    configure() {
        Stored loaded{};
        if(Cells::load(loaded)) {
            state_ = StoreState::stored;
            // A cell holds what this code or scripts/wifi_settings.py checked, and is checked again: a role that
            // fails is left out (and counted), the other one is used.
            if(loaded.station.present()
               && checkStation(loaded.station.ssidView(), loaded.station.passphraseView()))
            {
                ++refusedCells_;
                loaded.station = Network{};
            }
            if(loaded.accessPoint.present()
               && checkAccessPoint(loaded.accessPoint.ssidView(),
                                   loaded.accessPoint.passphraseView()))
            {
                ++refusedCells_;
                loaded.accessPoint = Network{};
            }
            stored_ = loaded;
        }
        if(stored_.station.present()) {
            if(auto const r = eth_.configureStation(stationConfig()); !r) {
                UC_LOG_E("wifi: the stored station network was refused - {}",
                         Eth::describe(r.error()));
            }
        } else {
            UC_LOG_W(
              "wifi: no station network stored - the radio waits for `wifi sta` (admin port, "
              "scripts/wifi_settings.py)");
        }
        if(stored_.accessPoint.present()) {
            if(auto const r = eth_.configureAp(accessPointConfig()); !r) {
                UC_LOG_E("wifi: the stored access point network was refused - {}",
                         Eth::describe(r.error()));
            }
        } else {
            UC_LOG_W(
              "wifi: no access point network stored - `wifi ap` gives one (with a passphrase)");
        }
        if(refusedCells_ != 0) {
            UC_LOG_E("wifi: {} stored network(s) failed the checks and are not used",
                     refusedCells_);
        }
    }

    template<typename TickT>
    void service(TickT const& tick) {
        if(state_ == StoreState::pending) [[unlikely]] { retry(tick.now); }
    }

    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("wifi")) { return false; }
        change(cmd, out);
        return true;
    }

    static constexpr std::string_view usage() {
        return "wifi [sta <ssid hex> [<passphrase hex>] | ap <ssid hex> <passphrase hex> | forget "
               "<sta|ap>]";
    }

    [[nodiscard]] Stored const& stored() const { return stored_; }

    [[nodiscard]] StoreState state() const { return state_; }

private:
    [[nodiscard]] typename Eth::StationConfig stationConfig() const {
        return {.ssid = stored_.station.ssidView(), .passphrase = stored_.station.passphraseView()};
    }

    [[nodiscard]] AccessPointConfig accessPointConfig() const {
        AccessPointConfig cfg = accessPoint_;
        cfg.ssid              = stored_.accessPoint.ssidView();
        cfg.passphrase        = stored_.accessPoint.passphraseView();
        return cfg;
    }

    // The command's body, out of line: once per admin line.
    template<typename Writer>
    [[gnu::noinline]] void change(Kvasir::Net::CommandLine const& cmd,
                                  Writer&                         out) {
        auto const what = cmd.word(1);
        if(what.empty()) {
            report(out);
            return;
        }
        if(what == "forget") {
            auto const role = cmd.word(2);
            if(role != "sta" && role != "ap") {
                out.putLine(usage());
                return;
            }
            (role == "sta" ? stored_.station : stored_.accessPoint) = Network{};
            persist(Clock::now());
            out.putLine(role == "sta" ? std::string_view{"forgotten sta, from the next boot"}
                                      : std::string_view{"forgotten ap, from the next boot"});
            return;
        }
        if(what != "sta" && what != "ap") {
            out.putLine(usage());
            return;
        }
        bool const             ap = what == "ap";
        std::array<char, 32>   ssid{};
        std::array<char, 64>   passphrase{};
        auto const             ssidLength       = decodeHex(cmd.word(2), ssid);
        auto const             passphraseLength = decodeHex(cmd.word(3), passphrase);
        std::optional<Refusal> refusal{};
        std::string_view       ssidView{};
        std::string_view       passphraseView{};
        if(!ssidLength || !passphraseLength) {
            refusal = Refusal::notHex;
        } else {
            ssidView       = {ssid.data(), *ssidLength};
            passphraseView = {passphrase.data(), *passphraseLength};
            refusal        = ap ? checkAccessPoint(ssidView, passphraseView)
                                : checkStation(ssidView, passphraseView);
        }
        if(refusal) {
            out.put("refused: ");
            out.putLine(describe(*refusal));
            return;
        }
        (ap ? stored_.accessPoint : stored_.station).set(ssidView, passphraseView);
        persist(Clock::now());
        out.put(ap ? std::string_view{"stored ap"} : std::string_view{"stored sta"});
        if(state_ == StoreState::pending) {
            out.put(" (in use, not in the flash yet: tried again)");
        }
        out.put(", ");
        out.putLine(ap ? useAccessPoint() : useStation());
    }

    // What the driver does with the new station network: joined now by a station that has not joined (the radio
    // that waited for it), kept for the next join otherwise - the reply is on the connection a join would drop.
    std::string_view useStation() {
        bool const waiting = eth_.mode() == Eth::Mode::station && !eth_.ready();
        auto const r
          = waiting ? eth_.connect(stationConfig()) : eth_.configureStation(stationConfig());
        if(!r) { return Eth::describe(r.error()); }
        return waiting ? std::string_view{"joining"} : std::string_view{"used from the next join"};
    }

    // An access point that serves is not restarted under the connection the reply is on: the next start uses it.
    std::string_view useAccessPoint() {
        auto const r = eth_.configureAp(accessPointConfig());
        if(!r) { return Eth::describe(r.error()); }
        return "used from the next start of the access point";
    }

    template<typename Writer>
    void report(Writer& out) const {
        out.kv("station", stored_.station.present() ? 1U : 0U);
        out.kv("access_point", stored_.accessPoint.present() ? 1U : 0U);
        out.kv("store", describe(state_));
        out.kv("store_failures", storeFailures_);
        out.kv("refused_cells", refusedCells_);
    }

    void persist(time_point now) {
        if(auto const w = Cells::store(stored_); w) {
            state_ = StoreState::stored;
            backoff_.succeeded();
            return;
        }
        ++storeFailures_;
        state_ = StoreState::pending;
        backoff_.failed(now);
        UC_LOG_E(
          "wifi: the networks are not in the flash yet - in use until a reset, tried again in {}",
          std::chrono::duration_cast<std::chrono::seconds>(backoff_.next - now));
    }

    [[gnu::noinline,
      gnu::cold]] void
    retry(time_point now) {
        if(!backoff_.due(now)) { return; }
        persist(now);
        if(state_ == StoreState::stored) { UC_LOG_I("wifi: the networks are in the flash now"); }
    }

    Eth&                                eth_;
    AccessPointConfig                   accessPoint_;
    Stored                              stored_{};
    StoreState                          state_{StoreState::empty};
    Kvasir::Backoff<Clock, RetryPauses> backoff_{};
    std::uint32_t                       storeFailures_{0};
    std::uint32_t                       refusedCells_{0};
};

}   // namespace WifiSettings
