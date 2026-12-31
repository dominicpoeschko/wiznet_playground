// The radio image from power-on with stored networks: src/NetMain.hpp itself - the settings store, configure(), the
// boot role's gate, the services in their order, the admin port - on the radio's driver and a model of its chip
// (wifi_start/Platform.hpp). wifi_settings_test.cpp has the store and `wifi` alone; here is what they come to: which
// network the chip is told to join or to serve, whether the board is reachable there, and that it finds its way back
// by itself from every state it is started in or brought into.
//
// Each boot is a process of its own (netMain() never returns and its node is static): the flash is in memory they
// share, everything else starts anew. In a boot the application and the case take turns, one at a time: the case runs
// in a thread of its own, which until()/run() put to sleep while the application makes its passes.
//
// The air (World): two home networks with a router each - DHCP, a router advertisement, a client for the admin port -
// and a laptop that joins the board's access point. An association is judged by what the chip was given: the SSID, the
// security and the key of its last requests. All names and passphrases are made up.
//
// No passphrase the board is given may leave it: every log line of every level and every frame it sends is searched
// for them, as text, as hex and as a form carries them, in every case (World::looksFor); everyReply() asks for
// everything there is to ask.
#include <uc_log/uc_log.hpp>

// The recorder: every line of every level, its arguments in it. Before anything that logs.
#include <algorithm>
#include <chrono>
#include <concepts>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <functional>
#include <ranges>
#include <string>
#include <string_view>
#include <type_traits>
#include <vector>

namespace Log {

inline std::vector<std::string> lines{};

// Bytes as they are, integers in decimal, anything else that is a range element by element: what a line could carry a
// name in is kept, the rest reads "?".
template<typename T>
std::string text(T const& value) {
    if constexpr(std::is_convertible_v<T const&, std::string_view>) {
        return std::string{std::string_view{value}};
    } else if constexpr(std::same_as<T, char> || std::same_as<T, std::byte>) {
        return std::string(1, static_cast<char>(value));
    } else if constexpr(std::is_integral_v<T>) {
        return std::to_string(value);
    } else if constexpr(std::ranges::input_range<T const>) {
        std::string out;
        for(auto const& element : value) { out += text(element); }
        return out;
    } else {
        return "?";
    }
}

template<typename... Args>
void record(std::string_view format,
            Args const&... args) {
    std::vector<std::string> const values{text(args)...};
    std::string                    out;
    std::size_t                    next = 0;
    for(std::size_t i = 0; i < format.size(); ++i) {
        auto const close = format[i] == '{' ? format.find('}', i) : std::string_view::npos;
        if(close == std::string_view::npos) {
            out += format[i];
            continue;
        }
        out += next < values.size() ? values[next] : std::string{"<missing>"};
        ++next;
        i = close;
    }
    lines.push_back(std::move(out));
}

inline long count(std::string_view part) {
    return static_cast<long>(
      std::ranges::count_if(lines, [&](auto const& line) { return line.contains(part); }));
}

}   // namespace Log

#undef UC_LOG_T
#undef UC_LOG_D
#undef UC_LOG_I
#undef UC_LOG_W
#undef UC_LOG_E
#undef UC_LOG_C
#define UC_LOG_T(...) ::Log::record(__VA_ARGS__)
#define UC_LOG_D(...) ::Log::record(__VA_ARGS__)
#define UC_LOG_I(...) ::Log::record(__VA_ARGS__)
#define UC_LOG_W(...) ::Log::record(__VA_ARGS__)
#define UC_LOG_E(...) ::Log::record(__VA_ARGS__)
#define UC_LOG_C(...) ::Log::record(__VA_ARGS__)

#include "NetMain.hpp"

#include <Platform.hpp>
#include <array>
#include <cerrno>
#include <deque>
#include <kvasir/Net/DhcpServer.hpp>
#include <kvasir/Net/drivers/Linux/FdLink.hpp>
#include <memory>
#include <new>
#include <optional>
#include <semaphore>
#include <span>
#include <sys/mman.h>
#include <sys/wait.h>
#include <thread>
#include <unistd.h>

namespace {

using namespace std::chrono_literals;
using Cyw43Test::Chip;
using Cyw43Test::Firmware;
using Frame = std::vector<std::byte>;

// ----- what outlives a boot ------------------------------------------------------------------------------------

struct Shared {
    RamFlash::State flash{};
    int             checks{0};
    int             failures{0};
};

Shared* shared = nullptr;

void check(bool               ok,
           std::string const& what) {
    ++shared->checks;
    if(ok) { return; }
    ++shared->failures;
    std::printf("    [FAIL] %s\n", what.c_str());
}

// ----- the networks --------------------------------------------------------------------------------------------

struct Named {
    std::string_view ssid;
    std::string_view passphrase;
};

constexpr Named homeNet{"home net 2.4", "correct horse battery"};
constexpr Named workNet{"work net", "another long phrase"};
constexpr Named ownAp{"board ap", "staple-staple-staple"};
constexpr Named openNet{"open net", ""};
// a passphrase that is right nowhere, and the one the home router is changed to
constexpr std::string_view wrongPassphrase       = "nobody's passphrase";
constexpr std::string_view changedHomePassphrase = "a new phrase for home";

constexpr std::array secrets{homeNet.passphrase,
                             workNet.passphrase,
                             ownAp.passphrase,
                             wrongPassphrase,
                             changedHomePassphrase};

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

std::string upper(std::string text) {
    std::ranges::transform(text, text.begin(), [](char c) {
        return c >= 'a' && c <= 'z' ? static_cast<char>(c - 'a' + 'A') : c;
    });
    return text;
}

// As a browser's form carries it (application/x-www-form-urlencoded): what the portal is handed.
std::string form(std::string_view text) {
    std::string out;
    for(char const c : text) {
        bool const plain = (c >= '0' && c <= '9') || (c >= 'a' && c <= 'z')
                        || (c >= 'A' && c <= 'Z') || c == '-' || c == '.' || c == '_' || c == '*';
        if(plain) {
            out += c;
        } else if(c == ' ') {
            out += '+';
        } else {
            out += '%' + upper(hex({&c, 1}));
        }
    }
    return out;
}

bool carriesASecret(std::string_view text) {
    return std::ranges::any_of(secrets, [&](std::string_view secret) {
        return text.contains(secret) || text.contains(hex(secret))
            || text.contains(upper(hex(secret))) || text.contains(form(secret));
    });
}

// ----- the machines on the air ---------------------------------------------------------------------------------

// The wire of the machines beside the board: a pair of queues for each, found by the descriptor's number.
struct Wire {
    std::deque<Frame> toMachine{};
    std::deque<Frame> fromMachine{};
};

std::array<Wire, 3> wires{};

struct QueueIo {
    static ssize_t read(int                  descriptor,
                        std::span<std::byte> into) {
        auto& queue = wires[static_cast<std::size_t>(descriptor)].toMachine;
        if(queue.empty()) {
            errno = EAGAIN;
            return -1;
        }
        auto const frame = std::move(queue.front());
        queue.pop_front();
        auto const length = std::min(frame.size(), into.size());
        std::copy_n(frame.begin(), length, into.begin());
        return static_cast<ssize_t>(length);
    }

    static ssize_t write(int                        descriptor,
                         std::span<std::byte const> from) {
        wires[static_cast<std::size_t>(descriptor)].fromMachine.emplace_back(from.begin(),
                                                                             from.end());
        return static_cast<ssize_t>(from.size());
    }
};

struct QueueTraits : Kvasir::Linux::DefaultTraits {
    using Io = QueueIo;
};

struct MachineTraits : Kvasir::Net::BaseNetTraits {
    static constexpr Kvasir::Net::TcpSizing tcp{.connections = 4, .rxBytes = 8192, .txBytes = 4096};
};

template<int Number>
struct RouterCfg {
    using Traits = MachineTraits;
    static constexpr Kvasir::Net::MacAddress mac
      = Number == 0 ? "02:00:00:00:01:01"_mac : "02:00:00:00:02:01"_mac;
    static constexpr std::string_view            hostname = "router";
    static constexpr Kvasir::Net::StaticIpConfig ipConfig{
      Number == 0 ? "192.0.2.1"_ip : "198.51.100.1"_ip,
      Number == 0 ? "192.0.2.1"_gateway : "198.51.100.1"_gateway,
      "255.255.255.0"_subnet_mask};
};

struct LaptopCfg {
    using Traits = MachineTraits;

    static constexpr Kvasir::Net::MacAddress   mac      = "02:00:00:00:03:01"_mac;
    static constexpr std::string_view          hostname = "laptop";
    static constexpr Kvasir::Net::DhcpIpConfig ipConfig{};
};

// One exchange over TCP: what is asked, and what comes back until the other side closes.
template<typename Link>
class Exchange {
public:
    Exchange(Link&                    link,
             Kvasir::Net::Ipv4Address board,
             std::uint16_t            port,
             std::string              question)
      : stream_{link.connectTcp(board,
                                port)}
      , question_{std::move(question)} {}

    bool done() {
        if(!stream_ || stream_.closed()) { return true; }
        if(asked_ < question_.size() && stream_.open()) {
            asked_ += stream_.send(std::string_view{question_}.substr(asked_));
        }
        std::array<std::byte, 2048> buffer{};
        for(auto got = stream_.receive(buffer); !got.empty(); got = stream_.receive(buffer)) {
            reply_ += Kvasir::Net::asText(got);
        }
        return stream_.peerClosed();
    }

    [[nodiscard]] std::string const& reply() const { return reply_; }

private:
    Kvasir::Net::TcpStream<typename Link::Stack> stream_;
    std::string                                  question_;
    std::string                                  reply_{};
    std::size_t                                  asked_{0};
};

struct Machine {
    Machine()                          = default;
    Machine(Machine const&)            = delete;
    Machine& operator=(Machine const&) = delete;
    virtual ~Machine()                 = default;

    virtual void                                   poll()                      = 0;
    virtual void                                   link(bool up)               = 0;
    virtual void                                   ask(std::uint16_t port,
                                                       std::string   question) = 0;
    [[nodiscard]] virtual bool                     answered()                  = 0;
    [[nodiscard]] virtual std::string              reply() const               = 0;
    [[nodiscard]] virtual Kvasir::Net::Ipv4Address address()                   = 0;
};

// The machine keeps its stack across the board's comings and goings, as a router does; the laptop's loses its link with
// the access point.
template<typename Cfg, int Descriptor>
struct MachineOf : Machine {
    using Link = Kvasir::Linux::FdLink<Clock, Cfg, QueueTraits>;

    static constexpr bool isRouter = !Link::hasDhcp;

    std::unique_ptr<Link> eth
      = std::make_unique<Link>(Kvasir::Net::SecretKey{.k0 = 1, .k1 = Descriptor + 1});
    Kvasir::Net::DhcpServer<typename Link::Stack> dhcp{eth->stack};
    Kvasir::Net::Ipv4Address                      board{};
    std::optional<Exchange<Link>>                 exchange{};

    MachineOf(Kvasir::Net::Ipv4Address boardAddress,
              Kvasir::Net::Ipv6Address prefix)
      : board{boardAddress} {
        if constexpr(isRouter) {
            eth->attach(Descriptor);
            dhcp.start({.poolBase = board, .poolSize = 1});
            eth->stack.advertiser.start({.prefix = prefix});
        }
    }

    void poll() override {
        eth->poll();
        if constexpr(isRouter) {
            dhcp.service(Kvasir::Net::Tick<Clock>{.now         = Clock::now(),
                                                  .ready       = true,
                                                  .linkChanged = false,
                                                  .live        = true});
        }
    }

    void link(bool up) override {
        auto& wire = wires[Descriptor];
        wire.toMachine.clear();
        wire.fromMachine.clear();
        if constexpr(!isRouter) {
            if(up) {
                eth->attach(Descriptor);
            } else {
                (void)eth->detach();
            }
        }
    }

    void ask(std::uint16_t port,
             std::string   question) override {
        exchange.emplace(*eth, board, port, std::move(question));
    }

    bool answered() override { return exchange->done(); }

    [[nodiscard]] std::string reply() const override { return exchange->reply(); }

    [[nodiscard]] Kvasir::Net::Ipv4Address address() override { return eth->host.ip; }
};

// ----- the air ------------------------------------------------------------------------------------------------

constexpr auto homeLease = "192.0.2.77"_ip;
constexpr auto workLease = "198.51.100.77"_ip;
constexpr auto apAddress = "192.168.42.1"_ip;

struct AccessPoint {
    Named    named;
    Machine* router;
    bool     onAir;
};

// WLC_SET_WSEC, the vendor's number (georgerobotics cyw43-driver, cyw43_ll.c); 0 is an open network.
constexpr std::uint32_t setWsec = 134;

struct World {
    MachineOf<RouterCfg<0>, 0> homeRouter{homeLease, Kvasir::Net::Ipv6Address{"2001:db8:0:1::"}};
    MachineOf<RouterCfg<1>, 1> workRouter{workLease, Kvasir::Net::Ipv6Address{"2001:db8:0:2::"}};
    MachineOf<LaptopCfg, 2>    laptop{apAddress, Kvasir::Net::Ipv6Address{}};

    AccessPoint home{homeNet, &homeRouter, false};
    AccessPoint work{workNet, &workRouter, false};
    AccessPoint open{openNet, &workRouter, false};

    Eth*         eth{nullptr};
    AccessPoint* joined{nullptr};
    bool         laptopWants{false};   // somebody is there who joins the board's access point
    bool         laptopJoined{false};
    bool         apFails{false};   // the chip refuses to bring an access point up
    int          unanswered{0};    // how many joins more get no answer to their keys
    int          powerUps{0};
    std::array<std::string, 2> keys{};     // the key the chip has for each interface
    std::string                apSsid{};   // the name the chip serves
    bool        secured{false};            // the chip is set to join WPA2 networks, not open ones
    long        joins{0};                  // joins the chip was told to make
    Named       asked{};   // ... the last one's name (into askedSsid) and key (into askedKey)
    std::string askedSsid{};
    std::string askedKey{};

    // The times of day a watchdog would look at: NetHealth.hpp lets net.link starve after five minutes.
    Clock::time_point lastLive{};

    std::size_t linesSeen{0};
    bool        said{false};

    void looksFor(std::string_view text,
                  char const*      where) {
        if(said || !carriesASecret(text)) { return; }
        said = true;   // once a boot; the text itself is not printed
        check(false, std::string{"a passphrase in "} + where);
    }

    void request(Firmware::Request const& r) {
        if(r.command == Firmware::setPmk && r.data.size() >= 4 && r.interface < keys.size()) {
            std::size_t const length = r.data[0];
            keys[r.interface].assign(r.data.begin() + 4,
                                     r.data.begin() + 4 + static_cast<std::ptrdiff_t>(length));
        }
        if(Firmware::varName(r) == "bsscfg:ssid") {
            // name and its zero, the interface, the length, 32 octets
            std::size_t const at = std::string_view{"bsscfg:ssid"}.size() + 1 + 4;
            apSsid.assign(r.data.begin() + static_cast<std::ptrdiff_t>(at) + 4,
                          r.data.begin() + static_cast<std::ptrdiff_t>(at + 4 + r.data[at]));
        }
        if(r.command == setWsec && !r.data.empty()) { secured = r.data[0] != 0; }
        if(r.command != Firmware::setSsid || r.data.size() < 4) { return; }
        ++joins;
        askedSsid.assign(r.data.begin() + 4, r.data.begin() + 4 + r.data[0]);
        askedKey = keys[0];
        joined   = nullptr;
        for(auto* ap : {&home, &work, &open}) {
            if(!ap->onAir || ap->named.ssid != askedSsid) { continue; }
            if(secured == ap->named.passphrase.empty()
               || (secured && ap->named.passphrase != keys[0]))
            {
                Firmware::report({.type = 3, .status = 1});   // the authentication refused
                return;
            }
            if(unanswered > 0) {
                // Associated, and the access point silent on the second handshake message - a wrong passphrase, or a
                // router still busy with its own start: the supplicant gives up after 2.5 s; its refusal and the access
                // point's deauthentication follow, when a next attempt may be under way.
                --unanswered;
                Firmware::report({.type = 3});
                Firmware::report({.type = 16, .flags = 1});
                Firmware::report({.type = 0});
                Firmware::reportAfter(2500ms, {.type = 46, .status = 8, .reason = 15});
                Firmware::reportAfter(4000ms, {.type = 46, .status = 8, .reason = 14});
                Firmware::reportAfter(4000ms, {.type = 6, .reason = 15});
                return;
            }
            joined = ap;
            joined->router->link(true);
            Firmware::report({.type = 3});
            Firmware::report({.type = 16, .flags = 1});
            if(!ap->named.passphrase.empty()) { Firmware::report({.type = 46, .status = 6}); }
            Firmware::report({.type = 0});
            return;
        }
        Firmware::report({.type = 0, .status = 3});   // no such network
    }

    void setOnAir(AccessPoint& ap,
                  bool         on) {
        ap.onAir = on;
        if(!on && joined == &ap) {
            joined = nullptr;
            Firmware::report({.type = 16});
        }
    }

    void pass() {
        Firmware::iovarStatus.erase("bss");
        if(apFails) { Firmware::iovarStatus.emplace("bss", Firmware::bcmeError); }
        if(Chip::powerUps != powerUps) {
            powerUps = Chip::powerUps;
            joined   = nullptr;
        }
        auto const requests = std::exchange(Firmware::requests, {});
        for(auto const& r : requests) { request(r); }

        bool const serves = eth->mode() == Eth::Mode::accessPoint && eth->ready() && Chip::powered;
        bool const joins_
          = laptopWants && serves && apSsid == ownAp.ssid && keys[1] == ownAp.passphrase;
        if(joins_ != laptopJoined) {
            laptopJoined = joins_;
            laptop.link(joins_);
        }

        auto const sent = std::exchange(Firmware::sent, {});
        for(auto const& frame : sent) {
            looksFor({reinterpret_cast<char const*>(frame.ethernet.data()), frame.ethernet.size()},
                     "a frame");
            Frame bytes(frame.ethernet.size());
            std::ranges::transform(frame.ethernet, bytes.begin(), [](std::uint8_t b) {
                return std::byte{b};
            });
            if(frame.interface == 0 && joined != nullptr) {
                (joined->router == &homeRouter ? wires[0] : wires[1])
                  .toMachine.push_back(std::move(bytes));
            } else if(frame.interface == 1 && laptopJoined) {
                wires[2].toMachine.push_back(std::move(bytes));
            }
        }
        if(joined != nullptr) {
            joined->router->poll();
            deliver(joined->router == &homeRouter ? wires[0] : wires[1], 0);
        }
        if(laptopJoined) {
            laptop.poll();
            deliver(wires[2], 1);
        }
        for(; linesSeen < Log::lines.size(); ++linesSeen) {
            looksFor(Log::lines[linesSeen], "a log line");
        }
    }

    static void deliver(Wire&        wire,
                        std::uint8_t interface) {
        for(auto const& frame : wire.fromMachine) { Firmware::receive(frame, interface); }
        wire.fromMachine.clear();
    }
};

World* world = nullptr;

// ----- the turns ----------------------------------------------------------------------------------------------

struct Turns {
    std::binary_semaphore     application{0};
    std::binary_semaphore     test{0};
    std::function<bool()>     wanted{};
    Clock::time_point         until{};
    std::chrono::microseconds step{1000};
    bool                      met{false};
};

Turns* turns = nullptr;

// The application runs until `wanted` holds, at most `limit`; whether it did.
bool until(std::function<bool()>     wanted,
           std::chrono::milliseconds limit) {
    turns->wanted = std::move(wanted);
    turns->until  = Clock::current + limit;
    turns->application.release();
    turns->test.acquire();
    return turns->met;
}

void run(std::chrono::milliseconds span) {
    (void)until([] { return false; }, span);
}

// `line` on the admin port from the machine that can reach the board now; empty when nobody can.
std::string ask(std::string line) {
    Machine* const from = world->joined != nullptr ? world->joined->router
                        : world->laptopJoined      ? &world->laptop
                                                   : nullptr;
    if(from == nullptr) { return {}; }
    from->ask(kAdminPort, std::move(line) + "\n");
    (void)until([&] { return from->answered(); }, 5s);
    auto reply = from->reply();
    world->looksFor(reply, "a reply");
    return reply;
}

std::string http(std::uint16_t      port,
                 std::string const& request,
                 std::string const& body = {}) {
    Machine* const from = world->joined != nullptr ? world->joined->router : &world->laptop;
    from->ask(port,
              request + " HTTP/1.1\r\nHost: board\r\nContent-Length: " + std::to_string(body.size())
                + "\r\n\r\n" + body);
    (void)until([&] { return from->answered(); }, 5s);
    auto reply = from->reply();
    world->looksFor(reply, "a page");
    return reply;
}

// The portal's "Connect": the fields as a browser sends them.
std::string connectOverThePortal(std::string_view ssid,
                                 std::string_view passphrase) {
    return http(kPortalPort, "POST /connect", "ssid=" + form(ssid) + "&pass=" + form(passphrase));
}

bool isStationOn(AccessPoint const& ap) {
    auto& eth = *world->eth;
    return eth.mode() == Eth::Mode::station && eth.ready() && world->joined == &ap;
}

bool serves() {
    auto& eth = *world->eth;
    return eth.mode() == Eth::Mode::accessPoint && eth.ready() && world->apSsid == ownAp.ssid
        && world->keys[1] == ownAp.passphrase;
}

// On `ap`, with its router's lease, answering on the admin port.
void expectOn(AccessPoint const&        ap,
              std::chrono::milliseconds limit,
              std::string const&        what) {
    check(until([&] { return isStationOn(ap); }, limit),
          what + ": joins " + std::string{ap.named.ssid});
    auto const lease = ap.router->address() == "192.0.2.1"_ip ? homeLease : workLease;
    check(until([&] { return world->eth->host.ip == lease; }, 15s), what + ": has its lease");
    check(ask("status").contains("role sta\n"), what + ": answers there");
}

// The board's own access point, a laptop on it with a lease, answering on the admin port.
void expectServing(std::chrono::milliseconds limit,
                   std::string const&        what) {
    check(until([] { return serves(); }, limit), what + ": serves the stored access point");
    world->laptopWants = true;
    check(until([] { return !(world->laptop.address() == "0.0.0.0"_ip); }, 20s),
          what + ": gives a laptop an address");
    check(ask("status").contains("role ap\n"), what + ": answers there");
}

// How a boot ended, as its process's exit status: `test` returned, or the application restarted the board. Only the
// one a case says is right: a board that restarts by itself in the middle of a case would skip the rest of its checks.
enum class Ended : int { withTheTest = 0, byReboot = 3 };

[[noreturn]] void end(Ended how) {
    std::fflush(stdout);
    std::_Exit(static_cast<int>(how));
}

// A boot of the board with the flash as it is, `test` beside it, until `test` returns or the board restarts.
void boot(void (*test)(),
          Ended wanted = Ended::withTheTest) {
    std::fflush(stdout);
    auto const child = ::fork();
    if(child == 0) {
        Clock::reset();
        Clock::advance(1s);
        Chip::clear();
        Firmware::running = true;
        world             = new World;
        turns             = new Turns;
        world->lastLive   = Clock::current;
        std::thread{[test] {
            turns->test.acquire();
            test();
            end(Ended::withTheTest);
        }}.detach();
        NoSampler sampler{};
        netMain(sampler);
    }
    int status = 0;
    (void)::waitpid(child, &status, 0);
    check(WIFEXITED(status) && WEXITSTATUS(status) == static_cast<int>(wanted),
          wanted == Ended::byReboot ? "the board restarted"
                                    : "the boot ran to the end of its case: no crash, no restart");
}

// ----- the flash as somebody left it ---------------------------------------------------------------------------

void store(Named station,
           Named accessPoint) {
    WifiSettings::Stored s{};
    if(!station.ssid.empty()) { s.station.set(station.ssid, station.passphrase); }
    if(!accessPoint.ssid.empty()) { s.accessPoint.set(accessPoint.ssid, accessPoint.passphrase); }
    WifiSettingsCells::forget();
    check(static_cast<bool>(WifiSettingsCells::store(s)), "the cell is written");
    WifiSettingsCells::forget();
}

void only(Named station,
          Named accessPoint) {
    RamFlash::blank();
    store(station, accessPoint);
}

// ----- the cases ----------------------------------------------------------------------------------------------

constexpr auto joinTime  = 5s;    // power-on to an association
constexpr auto graceTime = 45s;   // ProvisionFallback's 30 s, and the access point's start
// The pause after which a fallback access point that nobody uses looks for the network again (ProvisionFallback).
constexpr auto lookAgain = 7min;

}   // namespace

void platformAttach(Eth& eth) { world->eth = &eth; }

void passSeen(Clock::time_point now,
              bool              live) {
    if(live) { world->lastLive = now; }
    if(now - world->lastLive > 5min) {
        world->lastLive = now;
        check(false, "the watchdog's net.link check starved: the board would have been reset");
    }
}

void platformTurn(Eth&) {
    world->pass();
    if(!turns->wanted || turns->wanted() || Clock::current >= turns->until) {
        turns->met = turns->wanted && turns->wanted();
        turns->test.release();
        turns->application.acquire();
    }
    Clock::advance(turns->step);
}

[[noreturn]] void Kvasir::Bootrom::reboot() { end(Ended::byReboot); }

namespace {

void stationOnly() {
    std::printf("station only\n");
    only(homeNet, {});
    boot([] {
        world->setOnAir(world->home, true);
        expectOn(world->home, joinTime, "boot");
        check(world->joins == 1 && world->askedSsid == homeNet.ssid
                && world->askedKey == homeNet.passphrase,
              "one join, with the stored name and key");
        auto const wifi = ask("wifi");
        check(wifi.contains("station 1\naccess_point 0\nstore stored\nstore_failures 0\n"),
              "`wifi`");
        boardSays          = {.dmaBusErrors = 3, .adcBusErrors = 1};
        auto const metrics = ask("metrics");
        check(metrics.contains("board.dma_bus_errors 3\nboard.adc_bus_errors 1\n"),
              "`metrics` has the board's DMA bus errors");
        // Every line "<name> <value>" as long as it can get, ten digits: what the reply's size is to have room for.
        std::size_t longest = 0;
        for(auto const line : metrics | std::views::split('\n')) {
            if(auto const name = std::ranges::distance(line.begin(), std::ranges::find(line, ' '));
               name != std::ranges::distance(line))
            {
                longest += static_cast<std::size_t>(name) + 1 + 10 + 1;
            }
        }
        check(metrics.ends_with("end\n")
                && longest <= NetMetrics::MetricsCommand<Eth>::maxReplyBytes,
              "and the reply has room for the whole table at its longest");
        run(60s);
        check(isStationOn(world->home) && world->joins == 1, "and stays there");
    });
}

void stationOnlyNetworkLate() {
    std::printf("station only, its network comes up after the grace\n");
    only(homeNet, {});
    boot([] {
        run(3min);
        check(world->eth->mode() == Eth::Mode::station,
              "no access point to serve: it keeps trying");
        check(Log::count("the access point could not start") == 1, "and says so once");
        world->setOnAir(world->home, true);
        expectOn(world->home, 60s, "the network is there");
        // The access point it lacked is given now, and the station is sent somewhere that is not there.
        check(
          ask("wifi ap " + hex(ownAp.ssid) + " " + hex(ownAp.passphrase)).starts_with("stored ap"),
          "`wifi ap`");
        (void)ask("mode sta nowhere " + std::string{wrongPassphrase});
        expectServing(graceTime,
                      "sent to a network that is not there, with an access point stored since");
    });
}

void accessPointOnly() {
    std::printf("access point only\n");
    only({}, ownAp);
    boot([] {
        run(20s);
        check(world->joins == 0 && world->eth->status() == Eth::Status::idle, "nothing to join");
        check(Log::count("no station network stored") == 1, "said once");
        expectServing(graceTime, "after the grace");
        world->setOnAir(world->home, true);
        auto const reply = ask("wifi sta " + hex(homeNet.ssid) + " " + hex(homeNet.passphrase));
        check(reply.starts_with("stored sta, used from the next join"),
              "`wifi sta` on the access point");
        run(1min);
        check(serves() && world->laptopJoined,
              "the access point is not taken away under the laptop");
        world->laptopWants = false;
        expectOn(world->home, lookAgain, "the laptop gone");
    });
    boot([] {
        world->setOnAir(world->home, true);
        expectOn(world->home, joinTime, "the next boot");
    });
}

void accessPointOnlyStaysUp() {
    std::printf("access point only, nobody there\n");
    only({}, ownAp);
    boot([] {
        check(until([] { return serves(); }, graceTime), "serves");
        auto const restarts = world->eth->health().chipRestarts;
        turns->step         = 10ms;
        run(30min);
        check(serves() && world->eth->health().chipRestarts == restarts,
              "without a station network there is nothing to look for: it goes on serving");
    });
}

void accessPointOnlyFails() {
    std::printf("access point only, and it does not come up for ten minutes\n");
    only({}, ownAp);
    boot([] {
        world->apFails = true;
        turns->step    = 5ms;
        run(10min);
        check(!serves(), "it does not come up");
        world->apFails = false;
        expectServing(2min, "the chip takes it again");
        // The fallback raised it, still: `wifi sta` given here is looked for without anybody's help.
        check(ask("wifi sta " + hex(homeNet.ssid) + " " + hex(homeNet.passphrase))
                .starts_with("stored sta"),
              "`wifi sta`");
        world->laptopWants = false;
        world->setOnAir(world->home, true);
        expectOn(world->home, lookAgain, "the network it was given");
    });
}

void bothStored() {
    std::printf("both stored\n");
    only(homeNet, ownAp);
    boot([] {
        world->setOnAir(world->home, true);
        expectOn(world->home, joinTime, "boot");
        run(60s);
        check(isStationOn(world->home), "no access point beside a network that is there");
        // A network the station has been on: it waits for it, however long.
        world->setOnAir(world->home, false);
        run(10min);
        check(world->eth->mode() == Eth::Mode::station, "its network gone: it stays a station");
        world->setOnAir(world->home, true);
        expectOn(world->home, 60s, "its network back");
    });
}

// The chip answers the join it is given and never says another word, on a network that is there.
void bothStoredSilentRadio() {
    std::printf("both stored, the radio falls silent at its joins\n");
    only(homeNet, ownAp);
    boot([] {
        world->setOnAir(world->home, true);
        Firmware::silentJoins = 1;
        expectOn(world->home, 10s, "silent at the first join");
        run(60s);
        check(isStationOn(world->home), "and stays there");
        check(Log::count("starting the access point") == 0, "no access point was raised");
    });
    boot([] {
        world->setOnAir(world->home, true);
        Firmware::silentJoins = 1000;
        run(2min);
        check(world->eth->silentRestarts() > 5, "silent at every join: restarted for it");
        check(Log::count("starting the access point") == 0,
              "two minutes of it use up nothing of the thirty seconds");
        Firmware::silentJoins = 0;
        expectOn(world->home, 25s, "the radio well again");
    });
    boot([] {
        world->setOnAir(world->home, true);
        Firmware::silentJoins = 1000;
        run(170s);
        check(world->eth->mode() == Eth::Mode::station, "a station for three minutes");
        expectServing(graceTime, "then the portal, on a chip that is silent as a station only");
    });
    // The thirty seconds are those of a radio that works: a wrong passphrase still ends them.
    only({homeNet.ssid, wrongPassphrase}, ownAp);
    boot([] {
        world->setOnAir(world->home, true);
        Firmware::silentJoins = 1;
        expectServing(graceTime, "silent once, then the passphrase refused");
    });
}

void bothStoredNetworkLate() {
    std::printf("both stored, the network comes up after the access point\n");
    only(homeNet, ownAp);
    boot([] {
        run(29s);
        check(world->eth->mode() == Eth::Mode::station, "the network has 30 s to appear");
        expectServing(20s, "no network");
        world->setOnAir(world->home, true);
        run(15min);
        check(serves() && world->laptopJoined, "somebody is on the access point: it stays");
        world->laptopWants = false;
        expectOn(world->home, lookAgain, "nobody is on it any more");
        run(60s);
        check(isStationOn(world->home), "and stays there");
    });
}

// The right passphrase, and an access point that is on the air before it answers keys: board and router after the same
// power cut. That is no refusal: the board has its thirty seconds, and if they are not enough it comes back by itself.
void bothStoredKeysUnanswered() {
    std::printf("both stored, the network there and its keys unanswered at first\n");
    only(homeNet, ownAp);
    for(auto const attempts : {1, 3}) {
        static int unanswered = 0;
        unanswered            = attempts;
        boot([] {
            world->setOnAir(world->home, true);
            world->unanswered = unanswered;
            expectOn(world->home, 29s, std::to_string(unanswered) + " unanswered, then answered");
            check(world->joins == unanswered + 1, "with the next attempt");
            run(60s);
            check(isStationOn(world->home), "and stays there");
            check(Log::count("starting the access point") == 0, "no access point was raised");
        });
    }
    boot([] {
        world->setOnAir(world->home, true);
        world->unanswered = 1000;
        run(29s);
        check(world->eth->mode() == Eth::Mode::station, "never answered: a station for 30 s");
        check(until([] { return serves(); }, 20s), "then the portal");
        world->unanswered = 0;
        expectOn(world->home, lookAgain, "nobody on it, and the keys answered again");
        run(60s);
        check(isStationOn(world->home), "and stays there");
    });
}

void bothStoredNetworkNeverThere() {
    std::printf("both stored, the network not there for an hour\n");
    only(homeNet, ownAp);
    boot([] {
        turns->step  = 5ms;
        long serving = 0;
        long passes  = 0;
        (void)until(
          [&] {
              ++passes;
              serving += serves() ? 1 : 0;
              return false;
          },
          1h);
        check(serving * 10 > passes * 8, "the portal can be reached most of the time");
        check(world->joins > 5, "and the network is looked for");
        // An hour of access points that came up does not count against one that did not.
        check(until([] { return !serves(); }, lookAgain), "it leaves the access point again");
        world->apFails = true;
        check(until([] { return world->eth->mode() == Eth::Mode::accessPoint; }, graceTime),
              "back to it");
        run(25s);
        world->apFails = false;
        check(until([] { return serves(); }, 90s),
              "one that failed once is tried again after a grace");
        world->setOnAir(world->home, true);
        expectOn(world->home, lookAgain, "the network is there");
    });
}

void accessPointFailsOnce() {
    std::printf("both stored, no network, and the access point does not come up at first\n");
    only(homeNet, ownAp);
    boot([] {
        world->apFails = true;
        turns->step    = 5ms;
        run(10min);
        check(!serves(), "neither is there");
        check(Log::count("starting the access point") == 2,
              "two attempts, then the station has ten minutes for itself");
        world->apFails = false;
        expectServing(15min, "the chip takes the access point again");
    });
    boot([] {
        world->apFails = true;
        turns->step    = 5ms;
        run(10min);
        world->setOnAir(world->home, true);
        expectOn(world->home, 2min, "the network is there, the access point never");
    });
}

void wrongPassphraseStored() {
    std::printf("a wrong passphrase stored\n");
    only({homeNet.ssid, wrongPassphrase}, ownAp);
    boot([] {
        world->setOnAir(world->home, true);
        expectServing(15s, "refused: no need to wait the grace out");
        auto const provision = ask("provision");
        check(provision.contains("fallback_triggered 1\n") && provision.contains("ever_joined 0\n"),
              "`provision` says that it is the fallback's");
        // Put right over the portal, once wrongly.
        check(connectOverThePortal(homeNet.ssid, wrongPassphrase).contains("200 OK"),
              "the portal takes a network");
        check(until([] { return world->eth->mode() == Eth::Mode::station; }, 5s), "and joins it");
        expectServing(graceTime, "wrong again: the portal is back");
        check(connectOverThePortal(homeNet.ssid, homeNet.passphrase).contains("200 OK"),
              "the portal takes the right one");
        expectOn(world->home, 15s, "the right one");
    });
}

void nothingStored() {
    std::printf("nothing stored\n");
    RamFlash::blank();
    boot([] {
        world->setOnAir(world->home, true);
        turns->step = 5ms;
        run(10min);
        check(world->joins == 0 && world->eth->status() == Eth::Status::idle, "the radio waits");
        check(world->eth->health().chipRestarts == 0, "without restarting its chip");
        check(Log::count("no station network stored") == 1
                && Log::count("no access point network stored") == 1,
              "both said once");
        check(Log::count("the access point could not start") == 1, "and that there is no fallback");
        check(Log::count("could not start role") == 0, "no role is started without its network");
    });
}

void damagedCell() {
    std::printf("a damaged cell\n");
    // The newer cell damaged: the one before it is used.
    only(homeNet, ownAp);
    auto const before = RamFlash::state->mem;
    store(workNet, ownAp);
    auto const newer = std::ranges::mismatch(before, RamFlash::state->mem).in2;
    check(newer != RamFlash::state->mem.end(), "the second store wrote a second cell");
    *(newer + 40) ^= std::byte{0xFF};   // in the payload, behind the 16-byte header
    boot([] {
        world->setOnAir(world->home, true);
        world->setOnAir(world->work, true);
        expectOn(world->home, joinTime, "the cell before the damaged one");
        // ... and it is written again by the next change.
        check(ask("wifi sta " + hex(workNet.ssid) + " " + hex(workNet.passphrase))
                .starts_with("stored sta, used from the next join"),
              "`wifi sta`");
    });
    boot([] {
        world->setOnAir(world->home, true);
        world->setOnAir(world->work, true);
        expectOn(world->work, joinTime, "stored behind the damaged one");
    });
    // The only cell damaged: as nothing stored.
    only(homeNet, ownAp);
    RamFlash::state->mem[40] ^= std::byte{0xFF};
    boot([] {
        world->setOnAir(world->home, true);
        run(40s);
        check(world->joins == 0 && world->eth->status() == Eth::Status::idle,
              "nothing of a damaged cell is used");
    });
}

void refusedCell() {
    std::printf("a cell whose network fails the checks\n");
    only({homeNet.ssid, "short"}, ownAp);
    boot([] {
        world->setOnAir(world->home, true);
        run(20s);
        check(world->joins == 0, "a refused station network is not joined");
        expectServing(graceTime, "the other one is used");
        check(ask("wifi").contains("station 0\naccess_point 1\nstore stored\nstore_failures 0\n"
                                   "refused_cells 1\n"),
              "`wifi`");
        check(ask("wifi sta " + hex(homeNet.ssid) + " " + hex(homeNet.passphrase))
                .starts_with("stored sta"),
              "a good one is taken");
        world->laptopWants = false;
        expectOn(world->home, lookAgain, "the laptop gone");
    });
    only(homeNet, {ownAp.ssid, ""});
    boot([] {
        world->setOnAir(world->home, true);
        expectOn(world->home, joinTime, "a refused access point does not hold the station up");
        check(ask("mode ap").starts_with("no access point network stored"),
              "an open one is not served");
    });
}

void anotherNetworkWhileJoined() {
    std::printf("`wifi sta` while joined\n");
    auto const change = [] {
        world->setOnAir(world->home, true);
        world->setOnAir(world->work, true);
        expectOn(world->home, joinTime, "boot");
        check(ask("wifi sta " + hex(workNet.ssid) + " " + hex(workNet.passphrase))
                .starts_with("stored sta, used from the next join"),
              "`wifi sta`");
        run(60s);
        check(isStationOn(world->home) && world->joins == 1, "the connection it came on stands");
    };
    auto const onWorkOnly = [] {
        run(10s);
        auto const status = ask("status");
        check(status.contains("2001:0db8:0000:0002") || status.contains("2001:db8:0:2"),
              "an address of the new network's prefix");
        check(!status.contains("2001:0db8:0000:0001") && !status.contains("2001:db8:0:1:"),
              "and none of the old one's");
    };
    static auto const changed    = change;
    static auto const newAddress = onWorkOnly;

    only(homeNet, ownAp);
    boot([] {
        changed();
        // A joined station that is sent to another network goes at once: the reply may not arrive.
        (void)ask("mode sta");
        expectOn(world->work, 15s, "the next join, asked for");
        newAddress();
    });
    only(homeNet, ownAp);
    boot([] {
        changed();
        world->setOnAir(world->home, false);
        expectOn(world->work, 5s, "the next join, after a lost link, at the first attempt");
        newAddress();
    });
    only(homeNet, ownAp);
    boot(
      [] {
          changed();
          (void)ask("reboot");
          run(5s);
      },
      Ended::byReboot);
    boot([] {
        world->setOnAir(world->home, true);
        world->setOnAir(world->work, true);
        expectOn(world->work, joinTime, "after a reboot");
    });
}

void openNetworkWhileJoined() {
    std::printf("`wifi sta` with an open network while joined\n");
    only(homeNet, ownAp);
    boot([] {
        world->setOnAir(world->home, true);
        world->setOnAir(world->open, true);
        expectOn(world->home, joinTime, "boot");
        check(ask("wifi sta " + hex(openNet.ssid)).starts_with("stored sta"), "`wifi sta`");
        world->setOnAir(world->home, false);
        expectOn(world->open, 5s, "after a lost link, at the first attempt");
        check(world->joins == 2, "one join each");
    });
}

void anotherNetworkThatIsNotThere() {
    std::printf("`wifi sta` with a network that is not there\n");
    only(homeNet, ownAp);
    boot([] {
        world->setOnAir(world->home, true);
        expectOn(world->home, joinTime, "boot");
        check(ask("wifi sta " + hex(workNet.ssid) + " " + hex(workNet.passphrase))
                .starts_with("stored sta"),
              "`wifi sta`");
        (void)ask("mode sta");
        expectServing(graceTime, "it has not been on that one: the portal");
        world->laptopWants = false;
        world->setOnAir(world->work, true);
        expectOn(world->work, lookAgain, "it is there now");
    });
}

void askedForAccessPoint() {
    std::printf("`mode ap` and back\n");
    only(homeNet, ownAp);
    boot([] {
        world->setOnAir(world->home, true);
        expectOn(world->home, joinTime, "boot");
        check(ask("mode ap").starts_with("switching to ap"), "`mode ap`");
        expectServing(15s, "asked for");
        world->laptopWants = false;
        turns->step        = 5ms;
        run(20min);
        check(serves(), "one that was asked for is left to who asked");
        world->laptopWants = true;
        turns->step        = 1ms;
        (void)until([] { return !(world->laptop.address() == "0.0.0.0"_ip); }, 20s);
        check(ask("mode sta").starts_with("switching to sta"), "`mode sta`");
        expectOn(world->home, 15s, "and back");
    });
}

// Credentials are a name and a passphrase: another passphrase for the network in use is another way in.
void newPassphraseForTheNetworkInUse() {
    std::printf("a new passphrase for the network in use, given before the router has it\n");
    only(homeNet, ownAp);
    boot([] {
        world->setOnAir(world->home, true);
        expectOn(world->home, joinTime, "boot");
        check(ask("wifi sta " + hex(homeNet.ssid) + " " + hex(changedHomePassphrase))
                .starts_with("stored sta, used from the next join"),
              "`wifi sta`");
        world->setOnAir(world->home, false);
        world->home.named.passphrase = changedHomePassphrase;
        world->setOnAir(world->home, true);
        expectOn(world->home, 5s, "the router changed, at the first attempt");
        check(world->joins == 2, "one join each");
    });
}

void wrongPassphraseForTheNetworkInUse() {
    std::printf("a wrong passphrase for the network in use\n");
    // The network is one the board has been on, the passphrase is not: the portal, as for any other wrong one.
    static constexpr auto putRight = [] {
        check(ask("wifi sta " + hex(homeNet.ssid) + " " + hex(homeNet.passphrase))
                .starts_with("stored sta"),
              "the right one");
        world->laptopWants = false;
        expectOn(world->home, lookAgain, "the laptop gone");
    };
    only(homeNet, ownAp);
    boot([] {
        world->setOnAir(world->home, true);
        expectOn(world->home, joinTime, "boot");
        check(connectOverThePortal(homeNet.ssid, wrongPassphrase).contains("200 OK"),
              "the portal takes it");
        expectServing(graceTime, "given over the portal");
        putRight();
    });
    boot([] {
        world->setOnAir(world->home, true);
        expectOn(world->home, joinTime, "boot");
        check(ask("wifi sta " + hex(homeNet.ssid) + " " + hex(wrongPassphrase))
                .starts_with("stored sta, used from the next join"),
              "`wifi sta`");
        world->setOnAir(world->home, false);
        world->setOnAir(world->home, true);
        expectServing(graceTime, "stored, then a lost link");
        putRight();
    });
}

// The names in the reply to an unknown command, "usage: <command> <arguments> | <command> ...": the first word of each,
// brackets kept together (`wifi [sta ... | ap ...]` is one).
std::vector<std::string> commandsOf(std::string_view usage) {
    std::vector<std::string> names{};
    int                      depth = 0;
    bool                     first = false;   // at a command's name
    for(char const c : usage.substr(std::min(usage.find(':'), usage.size()))) {
        if(c == '[' || c == '<') { ++depth; }
        if(c == ']' || c == '>') { --depth; }
        if((c == '|' || c == ':') && depth == 0) {
            names.emplace_back();
            first = true;
        } else if(first && c != ' ' && c != '\n') {
            names.back() += c;
        } else if(first && !names.back().empty()) {
            first = false;
        }
    }
    return names;
}

// Every command there is and every page, in both roles: ask() and http() search each answer.
void everyReply() {
    std::printf("every command and every page\n");
    static constexpr auto all = [] {
        auto const commands = commandsOf(ask("help"));
        check(commands.size() > 12, "the commands, from the usage line");
        for(auto const& command : commands) {
            // The one ends the boot, the other is undefined behaviour on request, which ends it too.
            if(command == "reboot" || command == "ub") { continue; }
            check(!ask(command).empty(), "`" + command + "` is answered");
            check(!ask(command + " nonsense").empty(), "`" + command + " nonsense` is answered");
        }
        // Credentials that are refused, the passphrase in each of them.
        check(ask("wifi ap  " + hex(ownAp.passphrase)).starts_with("refused: "), "no passphrase");
        check(ask("wifi sta " + hex(homeNet.passphrase + std::string(20, 'x')) + " "
                  + hex(homeNet.passphrase))
                .starts_with("refused: "),
              "a name too long");
        check(ask("wifi sta " + hex(homeNet.ssid) + " " + hex(homeNet.passphrase) + "0")
                .starts_with("refused: "),
              "an odd number of digits");
        check(ask("wifi nonsense " + hex(homeNet.passphrase)).starts_with("wifi [sta"), "usage");
        check(!ask("nonsense " + std::string{homeNet.passphrase}).empty(), "an unknown command");
        for(std::string const page : {"GET /", "GET /status", "GET /nowhere", "GET /mode"}) {
            check(http(kPortalPort, page).starts_with("HTTP/1.1 "), "portal: " + page);
        }
        check(http(kPortalPort,
                   "POST /connect",
                   "ssid=" + std::string(33, 'x') + "&pass=" + form(homeNet.passphrase))
                .contains("400 Bad Request"),
              "portal: a name too long");
        check(http(kPortalPort,
                   "POST /connect",
                   "ssid=x&pass=" + form(homeNet.passphrase) + std::string(64, 'x'))
                .contains("400 Bad Request"),
              "portal: a passphrase too long");
        check(http(kPortalPort, "POST /mode", "to=" + form(homeNet.passphrase))
                .contains("400 Bad Request"),
              "portal: a mode there is not");
        check(http(kDiagPort, "GET /").starts_with("HTTP/1.1 200"), "the diagnostics page");
    };
    only(homeNet, ownAp);
    boot([] {
        world->setOnAir(world->home, true);
        expectOn(world->home, joinTime, "boot");
        all();
        check(isStationOn(world->home) && world->joins == 1, "none of it moved the station");
        (void)ask("mode ap");
        expectServing(15s, "`mode ap`");
        all();
        check(serves(), "none of it moved the access point");
    });
}

void forget() {
    std::printf("`wifi forget`\n");
    only(homeNet, ownAp);
    boot([] {
        world->setOnAir(world->home, true);
        expectOn(world->home, joinTime, "boot");
        check(ask("wifi forget sta").starts_with("forgotten sta, from the next boot"),
              "the network in use forgotten");
        run(60s);
        check(isStationOn(world->home), "it stays on it");
        world->setOnAir(world->home, false);
        run(2min);
        world->setOnAir(world->home, true);
        expectOn(world->home, 60s, "a lost link in this boot");
    });
    boot([] {
        world->setOnAir(world->home, true);
        expectServing(graceTime, "the next boot has the access point only");
        check(world->joins == 0, "and joins nothing");
        check(ask("wifi forget ap").starts_with("forgotten ap, from the next boot"),
              "the access point in use forgotten");
        run(60s);
        check(serves() && world->laptopJoined, "it goes on serving");
        check(ask("wifi sta " + hex(homeNet.ssid) + " " + hex(homeNet.passphrase))
                .starts_with("stored sta"),
              "`wifi sta`");
    });
    boot([] {
        world->setOnAir(world->home, true);
        expectOn(world->home, joinTime, "the next boot has the station only");
    });
}

void storeKeepsFailing() {
    std::printf("a store that keeps failing beside a running radio\n");
    only(homeNet, ownAp);
    boot([] {
        world->setOnAir(world->home, true);
        world->setOnAir(world->work, true);
        expectOn(world->home, joinTime, "boot");
        RamFlash::state->refuse = true;
        check(ask("wifi sta " + hex(workNet.ssid) + " " + hex(workNet.passphrase))
                .starts_with("stored sta (in use, not in the flash yet: tried again), used from"),
              "`wifi sta`");
        // One store is one try: the flash refuses its first page or erase.
        turns->step = 2ms;
        for(int quarter = 0; quarter != 4; ++quarter) {
            run(15min);
            check(isStationOn(world->home) && ask("wifi").contains("store pending\n"),
                  "the radio runs on, the store waits");
        }
        std::vector<std::chrono::seconds> pauses{};
        for(auto const [a, b] : RamFlash::refusedAt | std::views::pairwise) {
            pauses.push_back(std::chrono::round<std::chrono::seconds>(b - a));
        }
        std::vector<std::chrono::seconds> const
          want{10s, 20s, 40s, 80s, 160s, 320s, 600s, 600s, 600s, 600s};
        check(std::ranges::equal(pauses, want), "the pauses double from 10 s to 10 min");
        for(auto const pause : pauses) {
            std::printf("      %lld s", static_cast<long long>(pause.count()));
        }
        std::printf("\n");
        RamFlash::state->refuse = false;
        check(
          until([] { return Log::count("the networks are in the flash now") == 1; }, 10min + 1s),
          "stored once the flash takes it");
        check(ask("wifi").contains("store stored\n"), "`wifi`");
    });
    boot([] {
        world->setOnAir(world->home, true);
        world->setOnAir(world->work, true);
        expectOn(world->work, joinTime, "the retried store after a reboot");
    });
}

void storeFailsWithoutALink() {
    std::printf("a failed store is tried again while the link is down\n");
    only(homeNet, ownAp);
    boot([] {
        world->setOnAir(world->home, true);
        expectOn(world->home, joinTime, "boot");
        RamFlash::state->refuse = true;
        check(ask("wifi forget ap").starts_with("forgotten ap"), "`wifi forget ap`");
        world->setOnAir(world->home, false);
        run(1s);
        RamFlash::state->refuse = false;
        run(15s);
        check(Log::count("the networks are in the flash now") == 1, "stored, no link");
    });
}

// The recorder and the search see what they are for: a line with a passphrase as text, as hex and as bytes.
void theSearchFinds() {
    std::printf("the search for passphrases\n");
    Log::record("wifi: {}", homeNet.passphrase);
    Log::record("wifi: {}", hex(ownAp.passphrase));
    Log::record("wifi: {}", std::as_bytes(std::span{workNet.passphrase}));
    Log::record("wifi: {}", upper(hex(workNet.passphrase)));
    Log::record("portal: ssid=home&pass={}", "nobody%27s+passphrase");
    check(std::ranges::all_of(Log::lines, carriesASecret), "a passphrase is found in each form");
    check(!carriesASecret(homeNet.ssid) && !carriesASecret(hex(homeNet.ssid)), "a name is none");
    Log::lines.clear();
}

}   // namespace

int main(int    argc,
         char** argv) {
    void* const memory
      = ::mmap(nullptr, sizeof(Shared), PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    if(memory == MAP_FAILED) {
        std::printf("no shared memory\n");
        return 1;
    }
    shared          = new(memory) Shared{};
    RamFlash::state = &shared->flash;

    struct Case {
        std::string_view name;
        void (*run)();
    };

    static constexpr std::array cases{
      Case{             "search",                    theSearchFinds},
      Case{       "station-only",                       stationOnly},
      Case{  "station-only-late",            stationOnlyNetworkLate},
      Case{            "ap-only",                   accessPointOnly},
      Case{      "ap-only-alone",            accessPointOnlyStaysUp},
      Case{      "ap-only-fails",              accessPointOnlyFails},
      Case{               "both",                        bothStored},
      Case{        "both-silent",             bothStoredSilentRadio},
      Case{          "both-late",             bothStoredNetworkLate},
      Case{          "both-keys",          bothStoredKeysUnanswered},
      Case{         "both-never",       bothStoredNetworkNeverThere},
      Case{      "ap-fails-once",              accessPointFailsOnce},
      Case{   "wrong-passphrase",             wrongPassphraseStored},
      Case{            "nothing",                     nothingStored},
      Case{            "damaged",                       damagedCell},
      Case{            "refused",                       refusedCell},
      Case{   "sta-while-joined",         anotherNetworkWhileJoined},
      Case{  "open-while-joined",            openNetworkWhileJoined},
      Case{      "sta-not-there",      anotherNetworkThatIsNotThere},
      Case{            "mode-ap",               askedForAccessPoint},
      Case{            "new-key",   newPassphraseForTheNetworkInUse},
      Case{          "wrong-key", wrongPassphraseForTheNetworkInUse},
      Case{        "every-reply",                        everyReply},
      Case{             "forget",                            forget},
      Case{        "store-fails",                 storeKeepsFailing},
      Case{"store-fails-no-link",            storeFailsWithoutALink},
    };
    for(auto const& c : cases) {
        if(argc > 1 && c.name != argv[1]) { continue; }
        c.run();
    }
    std::printf("%s: %d checks, %d failure(s)\n",
                shared->failures == 0 && shared->checks != 0 ? "PASS" : "FAIL",
                shared->checks,
                shared->failures);
    return shared->failures == 0 && shared->checks != 0 ? 0 : 1;
}
