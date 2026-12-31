// src/services/WifiSettings.hpp on a host: the radio's networks as `wifi` stores them, in Kvasir::Flash::CellStore on
// a NOR flash in RAM, and what the radio's driver is handed at boot and at each change - against a stand-in for
// Cyw43Raw that records its calls. And the cell scripts/wifi_settings.py writes for a board without a network: given
// as `wifi_settings_test <region.bin>` (scripts/hostcheck.sh makes one from a credentials file of made-up networks),
// it must load and give the driver those networks.
//
// No case prints a value it stores: a failure names the check, as the firmware's replies and log lines do.
#include "services/RoleCommand.hpp"
#include "services/WifiSettings.hpp"

#include <algorithm>
#include <array>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <expected>
#include <fstream>
#include <iterator>
#include <kvasir/Hal/Flash.hpp>
#include <kvasir/Net/LineCommandServer.hpp>
#include <kvasir/Net/TextWriter.hpp>
#include <kvasir/Runtime/CellStore.hpp>
#include <span>
#include <string>
#include <string_view>
#include <vector>

namespace {

int failures = 0;

void check(bool             ok,
           std::string_view what) {
    if(!ok) {
        ++failures;
        std::printf("FAIL %.*s\n", static_cast<int>(what.size()), what.data());
    }
}

// NOR flash in RAM, two 4096-byte sectors of 256-byte pages as the RP2350's QSPI flash has them; a program clears bits
// only. `refuse`: every program and erase fails and changes nothing (a flash the clock does not trust, a locked one).
struct RamFlash {
    static constexpr std::uint32_t sectorBytes = 4096;
    static constexpr std::uint32_t pageBytes   = 256;
    static constexpr std::uint32_t sectors     = WifiSettings::flashSectors;
    static inline std::array<std::byte, std::size_t{sectorBytes} * sectors> mem{};
    static inline bool                                                      refuse{false};
    static inline std::uint32_t                                             programs{0};

    static void blank() {
        mem.fill(std::byte{0xFF});
        refuse   = false;
        programs = 0;
    }
};

struct Region
  : Kvasir::Hal::FlashRegionBase<Region,
                                 Kvasir::Hal::FlashGeometry{0x1000'0000U
                                                              + WifiSettings::flashOffset,
                                                            RamFlash::sectorBytes,
                                                            RamFlash::pageBytes,
                                                            RamFlash::sectors},
                                 Kvasir::Hal::PageSplit::split> {
    static void readAt(std::uint32_t        addr,
                       std::span<std::byte> out) {
        std::copy_n(RamFlash::mem.begin() + addr, out.size(), out.begin());
    }

    static bool programPage(std::uint32_t                  page,
                            std::span<std::byte const,
                                      RamFlash::pageBytes> bytes) {
        if(RamFlash::refuse) { return false; }
        ++RamFlash::programs;
        for(std::size_t i = 0; i != bytes.size(); ++i) { RamFlash::mem[page + i] &= bytes[i]; }
        return true;
    }

    static bool eraseSector(std::uint32_t sector) {
        if(RamFlash::refuse) { return false; }
        std::fill_n(RamFlash::mem.begin() + (std::size_t{sector} * RamFlash::sectorBytes),
                    RamFlash::sectorBytes,
                    std::byte{0xFF});
        return true;
    }

    [[nodiscard]] static bool outsideImage() { return true; }
};

using Cells = Kvasir::Flash::CellStore<Region, WifiSettings::Stored>;

struct FakeClock {
    using duration   = std::chrono::milliseconds;
    using rep        = duration::rep;
    using period     = duration::period;
    using time_point = std::chrono::time_point<FakeClock>;
    static inline time_point at{};

    static time_point now() { return at; }
};

// Cyw43Raw's members WifiSettings::Service uses, recording what it was given.
struct FakeRadio {
    using Clock = FakeClock;

    enum class Mode : std::uint8_t { station, accessPoint };

    enum class ConfigError : std::uint8_t { ssidEmpty };

    using Result = std::expected<void, ConfigError>;

    struct StationConfig {
        std::string_view ssid{};
        std::string_view passphrase{};
    };

    struct AccessPointConfig {
        std::string_view ssid{};
        std::string_view passphrase{};
        std::uint32_t    channel{6};
    };

    static constexpr std::string_view describe(ConfigError) { return "SSID is empty"; }

    Mode mode_{Mode::station};
    bool ready_{false};

    std::string   stationSsid, stationPassphrase, apSsid, apPassphrase;
    std::uint32_t apChannel{0};
    int           configuredStation{0}, joined{0}, configuredAp{0};

    [[nodiscard]] Mode mode() const { return mode_; }

    [[nodiscard]] bool ready() const { return ready_; }

    Result configureStation(StationConfig const& cfg) {
        ++configuredStation;
        stationSsid       = cfg.ssid;
        stationPassphrase = cfg.passphrase;
        return {};
    }

    Result connect(StationConfig const& cfg) {
        ++joined;
        stationSsid       = cfg.ssid;
        stationPassphrase = cfg.passphrase;
        return {};
    }

    Result configureAp(AccessPointConfig const& cfg) {
        ++configuredAp;
        apSsid       = cfg.ssid;
        apPassphrase = cfg.passphrase;
        apChannel    = cfg.channel;
        return {};
    }

    // RoleCommand's (`mode`): an access point started, the configured one or one given by words
    static constexpr bool apRole      = true;
    static constexpr bool stationRole = true;
    int                   startedAp{0};

    [[nodiscard]] bool hasApConfig() const { return configuredAp != 0; }

    Result startAp() {
        ++startedAp;
        return {};
    }

    Result startAp(AccessPointConfig const& cfg) {
        ++startedAp;
        apSsid       = cfg.ssid;
        apPassphrase = cfg.passphrase;
        return {};
    }

    Result connect() {
        ++joined;
        return {};
    }
};

// the admin server as RoleCommand sees it
struct FakeServer {
    int paused{0};

    void pauseUntil(FakeClock::time_point) { ++paused; }
};

using Service = WifiSettings::Service<FakeRadio, Cells>;
using Writer  = Kvasir::Net::TextWriter<1024>;

constexpr FakeRadio::AccessPointConfig apAddresses{.channel = 11};

std::string hex(std::string_view text) {
    static constexpr std::string_view digits = "0123456789abcdef";
    std::string                       out;
    for(char const c : text) {
        auto const b = static_cast<unsigned char>(c);
        out += digits[b >> 4U];
        out += digits[b & 0xFU];
    }
    return out;
}

std::string ask(Service&         s,
                std::string_view line) {
    Writer                         out{};
    Kvasir::Net::CommandLine const cmd{line};
    check(s.command(cmd, out), "the service takes `wifi`");
    return std::string{out.view()};
}

// a "reboot": RAM forgotten, the flash kept, a new service and radio
struct Boot {
    FakeRadio radio{};
    Service   service{radio, apAddresses};

    Boot() {
        Cells::forget();
        service.configure();
    }
};

constexpr std::string_view homeSsid = "home net 2.4";   // a space in it: why the words are hex
constexpr std::string_view homePassphrase = "correct horse battery";
constexpr std::string_view apSsid         = "kvasir-ap";
constexpr std::string_view apPassphrase   = "staple-staple";

void hexDecoding() {
    std::array<char, 4> out{};
    check(WifiSettings::decodeHex("4a6B", out) == std::size_t{2} && out[0] == 'J' && out[1] == 'k',
          "hex decodes");
    check(WifiSettings::decodeHex("", out) == std::size_t{0}, "empty hex is no octets");
    check(!WifiSettings::decodeHex("4a6", out), "odd hex refused");
    check(!WifiSettings::decodeHex("4g", out), "a non-digit refused");
    check(!WifiSettings::decodeHex("0102030405", out), "more octets than room refused");
}

void checks() {
    using WifiSettings::Refusal;
    check(!WifiSettings::checkStation("x", ""), "a station may join an open network");
    check(WifiSettings::checkStation("x", "1234567") == Refusal::passphraseTooShort,
          "a short passphrase refused");
    check(WifiSettings::checkStation(std::string(33, 'x'), "") == Refusal::ssidTooLong,
          "33 octets refused");
    check(!WifiSettings::checkStation(std::string(32, 'x'), std::string(64, 'f')),
          "32 and 64 taken");
    check(WifiSettings::checkStation("x", std::string(65, 'f')) == Refusal::passphraseTooLong,
          "65 refused");
    check(WifiSettings::checkAccessPoint("x", "") == Refusal::accessPointWithoutPassphrase,
          "an open access point refused");
    check(WifiSettings::checkAccessPoint("", "") == Refusal::ssidEmpty,
          "an access point needs a name first");
    check(!WifiSettings::checkAccessPoint("x", "12345678"),
          "an access point with a passphrase taken");
}

// Nothing stored: nothing is handed to the driver, `wifi` says so; credentials that arrive are joined at once by the
// station that waited, and are there after a reboot.
void emptyThenStored() {
    RamFlash::blank();
    {
        Boot b{};
        check(b.radio.configuredStation == 0 && b.radio.configuredAp == 0,
              "an empty store configures nothing");
        auto const r = ask(b.service, "wifi");
        check(r.contains("station 0\n") && r.contains("access_point 0\n")
                && r.contains("store empty\n"),
              "`wifi` on an empty store");
        auto const sta = ask(b.service, "wifi sta " + hex(homeSsid) + " " + hex(homePassphrase));
        check(sta == "stored sta, joining\n", "`wifi sta` on a waiting station joins");
        check(b.radio.joined == 1 && b.radio.stationSsid == homeSsid
                && b.radio.stationPassphrase == homePassphrase,
              "the waiting station joins the network it was given");
        auto const ap = ask(b.service, "wifi ap " + hex(apSsid) + " " + hex(apPassphrase));
        check(ap == "stored ap, used from the next start of the access point\n",
              "`wifi ap` stores");
        check(b.radio.configuredAp == 1 && b.radio.apSsid == apSsid && b.radio.apChannel == 11,
              "the access point keeps the application's addresses and takes the stored name");
        check(b.service.state() == WifiSettings::StoreState::stored, "in the flash");
        for(auto const& reply : {sta, ap, ask(b.service, "wifi")}) {
            check(!reply.contains(homeSsid) && !reply.contains(homePassphrase)
                    && !reply.contains(apPassphrase) && !reply.contains(hex(homePassphrase)),
                  "no reply repeats a value");
        }
    }
    Boot b{};
    check(b.radio.configuredStation == 1 && b.radio.stationSsid == homeSsid
            && b.radio.stationPassphrase == homePassphrase,
          "after a reboot the stored station network is configured");
    check(b.radio.configuredAp == 1 && b.radio.apSsid == apSsid
            && b.radio.apPassphrase == apPassphrase,
          "after a reboot the stored access point is configured");
    check(b.radio.joined == 0, "configure() configures, the boot role joins");
}

// Refusals store nothing and hand nothing over.
void refusals() {
    RamFlash::blank();
    Boot b{};
    check(ask(b.service, "wifi ap " + hex(apSsid))
            .starts_with("refused: an access point needs a passphrase"),
          "`wifi ap` without a passphrase refused");
    check(ask(b.service, "wifi ap " + hex(apSsid) + " 4").starts_with("refused: not hex"),
          "odd hex refused");
    check(ask(b.service, "wifi sta").starts_with("refused: SSID is empty"),
          "`wifi sta` without a name refused");
    check(ask(b.service, "wifi sta " + hex(std::string(33, 'n'))).starts_with("refused: not hex"),
          "33 octets do not fit");
    check(ask(b.service, "wifi bogus").starts_with("wifi ["), "an unknown word gets the usage");
    check(b.radio.configuredAp == 0 && b.radio.joined == 0 && b.radio.configuredStation == 0,
          "nothing handed over");
    check(RamFlash::programs == 0, "nothing written");
}

// A joined station keeps its connection: the new network is for the next join. An access point likewise.
void joinedKeepsConnection() {
    RamFlash::blank();
    Boot b{};
    b.radio.ready_ = true;
    check(ask(b.service, "wifi sta " + hex(homeSsid)) == "stored sta, used from the next join\n",
          "a joined station is not moved under the reply");
    check(b.radio.joined == 0 && b.radio.configuredStation == 1
            && b.radio.stationPassphrase.empty(),
          "configured for the next join, an open network");
    b.radio.ready_ = false;
    b.radio.mode_  = FakeRadio::Mode::accessPoint;
    (void)ask(b.service, "wifi sta " + hex(homeSsid) + " " + hex(homePassphrase));
    check(b.radio.joined == 0 && b.radio.configuredStation == 2,
          "an access point is not left under the reply");
}

// The flash refuses: the networks are in use, `wifi` says pending, and the store is tried again until it holds.
void failedStoreRecovers() {
    RamFlash::blank();
    Boot b{};
    RamFlash::refuse = true;
    auto const reply = ask(b.service, "wifi sta " + hex(homeSsid) + " " + hex(homePassphrase));
    check(reply.starts_with("stored sta (in use, not in the flash yet: tried again), joining"),
          "a refused store says so and still joins");
    check(b.radio.joined == 1, "in use although not stored");
    check(ask(b.service, "wifi").contains("store pending\nstore_failures 1\n"), "`wifi` pending");

    struct Tick {
        FakeClock::time_point now;
    };

    FakeClock::at += std::chrono::seconds{10} - std::chrono::milliseconds{1};
    b.service.service(Tick{FakeClock::now()});
    check(ask(b.service, "wifi").contains("store_failures 1\n"), "not tried before 10 s");
    FakeClock::at += std::chrono::milliseconds{1};
    b.service.service(Tick{FakeClock::now()});
    check(ask(b.service, "wifi").contains("store_failures 2\n"), "tried again, refused again");
    // the pause doubles: a flash that keeps refusing is not erased every 10 s for good
    FakeClock::at += std::chrono::seconds{10};
    b.service.service(Tick{FakeClock::now()});
    check(ask(b.service, "wifi").contains("store_failures 2\n"), "the second pause is longer");
    FakeClock::at += std::chrono::seconds{10};
    b.service.service(Tick{FakeClock::now()});
    check(ask(b.service, "wifi").contains("store_failures 3\n"), "tried after twice 10 s");
    // ... up to ten minutes (the header's promise, not Service's constant: a longer ceiling must fail), never past it
    for(int i = 0; i != 12; ++i) {
        FakeClock::at += std::chrono::minutes{10};
        b.service.service(Tick{FakeClock::now()});
    }
    check(ask(b.service, "wifi").contains("store_failures 15\n"),
          "at least once every ten minutes");
    RamFlash::refuse = false;
    FakeClock::at += std::chrono::minutes{10};
    b.service.service(Tick{FakeClock::now()});
    check(b.service.state() == WifiSettings::StoreState::stored, "stored once the flash takes it");
    // a success starts the pauses over: the next failure is tried again after 10 s, not after the ceiling
    RamFlash::refuse = true;
    (void)ask(b.service, "wifi ap " + hex(apSsid) + " " + hex(apPassphrase));
    check(ask(b.service, "wifi").contains("store pending\nstore_failures 16\n"), "refused again");
    FakeClock::at += std::chrono::seconds{10};
    b.service.service(Tick{FakeClock::now()});
    check(ask(b.service, "wifi").contains("store_failures 17\n"),
          "the pause starts over after a success");
    RamFlash::refuse = false;
    FakeClock::at += std::chrono::seconds{20};
    b.service.service(Tick{FakeClock::now()});
    check(b.service.state() == WifiSettings::StoreState::stored, "and the flash takes it");
    Boot after{};
    check(after.radio.stationSsid == homeSsid && after.radio.stationPassphrase == homePassphrase,
          "the retried store holds across a reboot");
}

// `wifi forget` clears one role from the next boot on.
void forget() {
    RamFlash::blank();
    {
        Boot b{};
        (void)ask(b.service, "wifi sta " + hex(homeSsid) + " " + hex(homePassphrase));
        (void)ask(b.service, "wifi ap " + hex(apSsid) + " " + hex(apPassphrase));
        check(ask(b.service, "wifi forget ap") == "forgotten ap, from the next boot\n",
              "`wifi forget ap`");
        check(ask(b.service, "wifi forget").starts_with("wifi ["), "`wifi forget` needs a role");
    }
    Boot b{};
    check(b.radio.configuredStation == 1 && b.radio.configuredAp == 0,
          "the access point is gone after a reboot");
}

// A cell that holds an open access point (one this code never writes: a hand-made cell) is not served.
void storedOpenAccessPointRefused() {
    RamFlash::blank();
    WifiSettings::Stored s{};
    s.station.set(homeSsid, homePassphrase);
    s.accessPoint.set(apSsid, "");
    check(static_cast<bool>(Cells::store(s)), "a hand-made cell stored");
    Boot b{};
    check(b.radio.configuredStation == 1 && b.radio.configuredAp == 0,
          "the open access point is not configured");
    check(ask(b.service, "wifi")
            .contains("access_point 0\nstore stored\nstore_failures 0\nrefused_cells 1\n"),
          "and counted");
}

// The region scripts/wifi_settings.py wrote from hostcheck's made-up credentials file.
void scriptCell(char const* path) {
    std::ifstream           file{path, std::ios::binary};
    std::vector<char> const bytes{std::istreambuf_iterator<char>{file}, {}};
    check(bytes.size() == RamFlash::mem.size(), "the script's region is the store's two sectors");
    if(bytes.size() != RamFlash::mem.size()) { return; }
    RamFlash::blank();
    std::ranges::transform(bytes, RamFlash::mem.begin(), [](char c) {
        return static_cast<std::byte>(c);
    });
    Boot b{};
    check(b.service.state() == WifiSettings::StoreState::stored, "the script's cell loads");
    check(b.radio.stationSsid == "hostcheck station"
            && b.radio.stationPassphrase == "hostcheck-station-psk",
          "the script's station network");
    check(b.radio.apSsid == "hostcheck ap" && b.radio.apPassphrase == "hostcheck-ap-psk",
          "the script's access point");
    // and the firmware's next store goes on from it
    check(ask(b.service, "wifi forget ap") == "forgotten ap, from the next boot\n",
          "stored after the script's cell");
    Boot again{};
    check(again.radio.configuredAp == 0 && again.radio.stationSsid == "hostcheck station",
          "the ring goes on");
}

// `mode ap`: the stored access point; one given by words needs a passphrase - the device's own access point is never
// open - and none stored is said so.
void roleCommand() {
    using Role      = RoleCommand<FakeRadio, FakeServer>;
    auto const mode = [](Role& role, std::string_view line) {
        Writer                         out{};
        Kvasir::Net::CommandLine const cmd{line};
        check(role.command(cmd, out), "RoleCommand takes `mode`");
        return std::string{out.view()};
    };
    FakeRadio  radio{};
    FakeServer server{};
    Role       role{radio, server, apAddresses};
    check(mode(role, "mode ap") == "no access point network stored (wifi ap)\n",
          "`mode ap` with none stored");
    check(mode(role, "mode ap open-one").starts_with("an access point needs a passphrase"),
          "`mode ap <ssid>` refused");
    check(radio.startedAp == 0 && server.paused == 0, "no access point started");
    check(mode(role, "mode ap given 12345678") == "switching to ap\n",
          "`mode ap <ssid> <passphrase>` starts");
    check(radio.startedAp == 1 && radio.apSsid == "given", "the access point given by words");
    (void)radio.configureAp({.ssid = apSsid, .passphrase = apPassphrase});
    check(mode(role, "mode ap") == "switching to ap\n" && radio.startedAp == 2,
          "`mode ap` starts the stored one");
}

}   // namespace

int main(int    argc,
         char** argv) {
    hexDecoding();
    checks();
    emptyThenStored();
    refusals();
    joinedKeepsConnection();
    failedStoreRecovers();
    forget();
    storedOpenAccessPointRefused();
    roleCommand();
    if(argc > 1) { scriptCell(argv[1]); }
    std::printf("%s: %d failure(s)%s\n",
                failures == 0 ? "PASS" : "FAIL",
                failures,
                argc > 1 ? "" : " (no region file given: the script's cell not checked)");
    return failures == 0 ? 0 : 1;
}
