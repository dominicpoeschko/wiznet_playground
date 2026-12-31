#pragma once
// The application: which services this device runs, on which ports, in which order they are pumped - and the loop.
// What it stands on comes from <Platform.hpp>, of which each build has exactly one on its include path
// (src/rp2350/ for the firmware, host/ for Linux):
//
//   Eth, Clock, NetCfg                      the link driver, its clock, the node's configuration
//   HW::harvestEntropy()                    the stack's key
//   StatusLed<Eth, Clock>, Telemetry<Eth, Clock, Sampler>, hasVsysSense
//   boardHealth()                           what the board's DMA had to give up (services/BoardHealth.hpp)
//   netHealthBeats(tick), turnEthBus(), platformAttach(eth), platformTurn(eth)   what a pass of the loop owes it
//   Runtime::Guard::plannedReset()          right before a reboot on request: the boot guard is not to count it
//   core1Main(), DualCore::                 the dual-core builds: the heartbeat, a planned reset (DualCore.hpp)
//   KVASIR_HOT_FUNC, KVASIR_NO_DESTROY, UC_LOG_*
//   WifiSettingsCells                       the radio builds only: where the radio's networks are stored
//
// Included once, by the main of a platform: src/main.cpp is the RP2350's, host/main.cpp Linux's.

#include "AdminAccess.hpp"
#include "services/AddressServers.hpp"
#include "services/AddressWatch.hpp"
#include "services/AdminCommands.hpp"
#include "services/ApiMode.hpp"
#include "services/ControlService.hpp"
#include "services/DiagnosticsPage.hpp"
#include "services/NetMetrics.hpp"
#include "services/ServicesCommand.hpp"
#include "services/SlookService.hpp"
#include "services/TcpEchoService.hpp"
#include "services/TcpSinkService.hpp"
#include "services/TcpSourceService.hpp"
#include "services/UdpEchoService.hpp"
#include "services/UdpSinkService.hpp"
#include "services/UdpSourceService.hpp"

#include <Platform.hpp>
#include <cstddef>
#include <cstdint>
#include <kvasir/Net/LineCommandServer.hpp>
#include <kvasir/Net/Node.hpp>
#include <kvasir/Net/ServiceGroup.hpp>
#include <slook/kvasir_net.hpp>
#include <string_view>

#ifdef USE_LAN8650
    #include "services/LinkCommand.hpp"
#endif

#ifdef WIZNET_IRQ_LOAD
    #include "IrqLoadLever.hpp"
    #include "services/IrqLoadCommand.hpp"
#endif

#ifdef USE_CYW43
    #include "services/ApServices.hpp"
    #include "services/CaptiveDns.hpp"
    #include "services/ProvisionFallback.hpp"
    #include "services/RoleCommand.hpp"
    #include "services/WifiPortal.hpp"
    #include "services/WifiSettings.hpp"
#endif

// ---------------------------------------------------------------------------
// This file is the wiring diagram and nothing else: which services this device
// runs, on which ports, and in which order they are pumped. Every service is a
// component that owns its own sockets and its own state, so what is left here
// is a list of constructions and a loop. The driver, the connection pool and
// the host services (mDNS, DNS, SNTP, PTP) live in one Kvasir::Net::Node,
// which also does the boot sequence - see Node.hpp for what it replaced.
//
// Two rules keep it that way. A service that answers a question from the admin
// port implements `command()` and is handed to the command server, so there is
// no central switch statement to grow. And a service that holds state learned
// on a link watches the stack's link generation itself (Kvasir::Net::LinkEpoch)
// and starts over when it moves, so there is no "link went away, rebuild
// everything" list here at all - there used to be one, and it is where the
// leaked DNS slot, the released-then-overwritten UDP handles, the multicast
// groups nobody rejoined and every service somebody forgot to add all lived.
// ---------------------------------------------------------------------------

static constexpr std::uint16_t kTcpPort    = 8080;   // echo (round trip)
static constexpr std::uint16_t kSinkPort   = 8081;   // device receives & discards (PC->device)
static constexpr std::uint16_t kSourcePort = 8082;   // device blasts data        (device->PC)
// 8083 admin (TCP, line oriented): ask the device a question, get a machine
// readable answer. In BOTH builds - `metrics` in particular, because pulling
// counters out of the RTT log means a test script needs a J-Link attached.
static constexpr std::uint16_t kAdminPort = 8083;
// 8084 diagnostics (TCP, HTTP): the same counters as `metrics`, in a browser.
// Its own port on EVERY backend rather than port 80, because the radio build
// already serves the provisioning portal there and a service whose address
// depends on the build is a service nobody can find. See DiagnosticsPage.hpp.
static constexpr std::uint16_t kDiagPort = 8084;

// UDP test ports (datagram throughput + loss).
static constexpr std::uint16_t kUdpEchoPort   = 9000;   // device echoes each datagram
static constexpr std::uint16_t kUdpSinkPort   = 9001;   // device counts & discards (PC->device)
static constexpr std::uint16_t kUdpSourcePort = 9002;   // device blasts datagrams  (device->PC)
static constexpr std::uint16_t kControlPort   = 9003;   // "connect <port>", "metrics"

#ifdef USE_CYW43
// The WiFi provisioning portal, on the port a browser reaches without being
// told one. Radio only: it exists to choose a network to join, which is not a
// question a wired board has.
static constexpr std::uint16_t kPortalPort = 80;
#endif

// ADC channels (RP2350A): GPIO29 -> ADC3 (VSYS/3), internal temperature -> ADC4.
static constexpr std::uint8_t kVsysChannel = 3;
static constexpr std::uint8_t kTempChannel = 4;

// slook's datagram is its own frame ("slook", its shape hash, the message; slook_commands.hpp): UDP's
// checksum covers it and a datagram never arrives half, so no length, marker or CRC goes around it.
using SlookServer = slook::KvasirNetServer<Eth::Stack, Clock, 2, 1>;

// The advertised names are "<hostname>.echo" and "<hostname>.admin". They share
// a prefix on purpose: slook matches a trailing '#' as "starts with", so
// `--pattern rp2350#` finds every service on every board on the LAN.
static constexpr std::string_view kSlookEchoSuffix  = ".echo";
static constexpr std::string_view kSlookAdminSuffix = ".admin";

#ifdef USE_CYW43
// Which role the radio starts in after a reset. Both roles ship in this
// firmware and the admin port switches between them at runtime, so this is a
// starting point, not a build variant. Station is the useful default: it comes
// up on the LAN, where the admin port can be reached to ask for the AP.
static constexpr auto kBootRole = Eth::Mode::station;

// The access point's addresses. Its name and passphrase are the stored ones
// (services/WifiSettings.hpp, `wifi ap`), never the source's or the build's.
static constexpr Eth::AccessPointConfig kApConfig{.ip     = "192.168.42.1"_ip,
                                                  .subnet = "255.255.255.0"_subnet_mask,
                                                  .v6
                                                  = Kvasir::Net::Ipv6Address{"fd6b:7076:6e64::1"}};
#endif

// The network: the driver, the stack, every service and the loop that pumps
// them. One function so that it is the same code on one core and on two: the
// single-core builds call it from main(), the dual-core build from core1Main().
// `sampler` is whatever answers read(channel) for the telemetry - the Sampler
// itself where the ADC is on this core, a RemoteSampler where it is not.
//
// KVASIR_HOT_FUNC: with the image's HOT_FUNCS ram the whole function runs from SRAM, the pass of every service in the
// group inlined into it; noinline, because its one caller runs from flash and would take an inlined copy there.
// Measured on the W5500 board (release_log, net's NET_HOT set already in SRAM; docs/TODO.md 000018), single core:
// upload 36.2 -> 37.6 Mbit/s, download 33.7 -> 34.9, echo 18.7 -> 19.4, UDP download 40.4 -> 41.7, for 27 KiB of SRAM;
// dual (this on core 1): 35.9 -> 38.5, 34.0 -> 36.2, 18.9 -> 20.1, 41.1 -> 42.8. The loop alone in a function of its
// own (setup left in flash, 18 KiB) gave 37.1, 34.3, 19.1, 41.7 single core: apart from the setup, it reaches every
// service through pointers, which cost more than the RAM it saves is worth here.
template<typename SamplerT>
[[noreturn,
  KVASIR_HOT_FUNC,
  gnu::noinline]] void
netMain(SamplerT& sampler) {
    // The driver and everything on top of it that every device wants. Static
    // storage, never destroyed (main never returns): it holds the RX/TX rings,
    // so an atexit registration for it would be pure cost.
    // The stack's 128-bit key is its constructor argument, from the TRNG (see
    // Entropy.hpp): drawn here, when netMain first runs, after the Startup
    // list has set the TRNG up.
    [[KVASIR_NO_DESTROY]] static Kvasir::Net::Node<Eth> node{{.hostname = NetCfg::hostname},
                                                             HW::harvestEntropy()};
    Eth&                                                eth = node.eth();
    // The link's device, where the platform has to hand it over (Linux: a descriptor).
    platformAttach(eth);

    // The DHCPv4/DHCPv6 servers and the router advertisement - one set for the
    // whole image, because they are lease tables and UDP sockets and there is
    // no reason to hold two.
    //
    // WHO STARTS THEM depends on the build. On the radio, `apServices` below
    // follows the AP mode. On any link, the `dhcpd` admin command can start
    // them directly, which is what finally made these two components testable
    // on real hardware without a second board - see AdminCommands.hpp, and
    // Traits::dhcpServerControl for why that command must not ship enabled.
    AddressServers<Eth, Clock> addressServers{eth};

#ifdef USE_CYW43
    // BOTH roles are configured up front, so either can be started later from
    // the admin port. Configuring is not starting: only one of them is brought
    // up now, and the other waits with its settings ready. Their networks are
    // the stored ones (services/WifiSettings.hpp: `wifi sta`, `wifi ap`, the
    // settings cell of scripts/wifi_settings.py), never the source's or the
    // build's. A role with none stored is said so once and waits.
    WifiSettings::Service<Eth, WifiSettingsCells> wifiSettings{eth, kApConfig};
    wifiSettings.configure();

    if(kBootRole == Eth::Mode::station ? eth.hasStationConfig() : eth.hasApConfig()) {
        auto const role = eth.startRole(kBootRole);
        if(!role) { UC_LOG_E("net: could not start role - {}", Eth::describe(role.error())); }
    }

    // Address servers for the stations that join us, started and stopped by
    // the radio's current mode.
    ApServices<Eth, Clock> apServices{
      eth,
      addressServers,
      {.poolBase   = "192.168.42.100"_ip,
        .poolSize   = 8,
        .v6PoolBase = Kvasir::Net::Ipv6Address{"fd6b:7076:6e64::100"},
        .v6PoolSize = 8,
        .v6Prefix   = Kvasir::Net::Ipv6Address{"fd6b:7076:6e64::"}}
    };
#endif

#ifdef USE_CYW43
    // The provisioning page. `service` rather than `bulk`: it answers one small
    // request at a time and never streams, so it has no business reserving
    // arena blocks a transfer could be using.
    WifiPortal portal{node.tcp(kPortalPort, Kvasir::Net::PortClass::service), eth};

    // Answers every name with this device, but only while this device is the
    // network. See CaptiveDns.hpp - the mode check is the whole safety story.
    CaptiveDns captiveDns{eth, node.udp(CaptiveDns<Eth>::dnsPort, Kvasir::Net::PortClass::service)};

    // If the stored network is not there (or none is stored), become one, so the portal above
    // is reachable in the situation it exists for. Declares Pump::always
    // itself - a station that never joins is never ready.
    ProvisionFallback provision{eth};
#endif

    // The copy/nocopy switch, constructed before the services that read it:
    // each holds a FunctionRef to it and reads the mode ONCE per pass, which
    // is the same runtime-switching guarantee the old per-call parameter gave
    // (ApiMode.hpp says why that matters).
    ApiCommand api{};
    auto const apiMode = Kvasir::Net::FunctionRef<ApiMode()>::bind<&ApiCommand::mode>(api);

    // Every TCP service draws its connections from the node's one pool through
    // a port of its own and never sees another's.
    TcpEchoService   echo{node.tcp(kTcpPort), apiMode};
    TcpSinkService   sink{node.tcp(kSinkPort), apiMode};
    TcpSourceService source{node.tcp(kSourcePort), apiMode};

    UdpEchoService   udpEcho{node.udp(kUdpEchoPort), apiMode};
    UdpSinkService   udpSink{node.udp(kUdpSinkPort), apiMode};
    UdpSourceService udpSource{node.udp(kUdpSourcePort), apiMode};
    ControlService   control{eth,
                             node.udp(kControlPort, Kvasir::Net::PortClass::service),
                             node.tcpClient()};

    SlookService<Eth, SlookServer> slook{eth, NetCfg::hostname};
    (void)slook.advertise(kSlookEchoSuffix, kTcpPort);
    (void)slook.advertise(kSlookAdminSuffix, kAdminPort);

    AddressWatch addresses{eth,
                           Kvasir::Net::Ipv4Address{"239.6.7.8"},
                           Kvasir::Net::Ipv6Address{"ff02::6:7708"}};

    StatusLed<Eth, Clock> led{eth};

    Telemetry<Eth, Clock, SamplerT> telemetry{
      eth,
      sampler,
      {.temperatureChannel = kTempChannel, .vsysChannel = kVsysChannel, .hasVsys = hasVsysSense}
    };

    // The admin port and its commands. Services that answer for themselves
    // (the sink's digest, slook's discoveries) are simply passed to service()
    // alongside these. Who may ask comes from the build (AdminAccess.hpp): the
    // admitted prefixes besides link-local, and the token, if one was set.
    // Its reply buffer is as long as the longest reply there is, the counter table with every value at ten
    // digits (MetricsCommand::maxReplyBytes); the server does not build with less.
    // Its line is 256 characters on the radio: `wifi ap` carries a 32-octet SSID and a 64-character passphrase as hex
    // (200 characters with the words), past the library's 128.
    auto const adminTcp = node.tcp(kAdminPort, Kvasir::Net::PortClass::service);
#ifdef USE_CYW43
    static constexpr std::size_t adminLineBytes = 256;
#else
    static constexpr std::size_t adminLineBytes = 128;
#endif
    Kvasir::Net::LineCommandServer<std::remove_cvref_t<decltype(adminTcp)>,
                                   Kvasir::Net::lineReplyBytes<NetMetrics::MetricsCommand<Eth>>,
                                   adminLineBytes>
      admin{
        adminTcp,
        {.allowed = AdminAccess::allowed, .token = AdminAccess::token}
    };

    // `service`, not `bulk`: it answers one small request at a time and never
    // streams, so it has no business reserving arena blocks a transfer could
    // be using. Same reasoning as the portal.
    DiagnosticsPage diagnostics{node.tcp(kDiagPort, Kvasir::Net::PortClass::service), eth};

    NetMetrics::MetricsCommand<Eth> metrics{eth};
    FaultCommand<Eth>               fault{eth};
    PhyCommand<Eth, Clock>          phy{eth};
    UbProbeCommand<Eth>             ubProbe{};
    // Restarts the device from the network; declares Pump::always itself.
    RebootCommand<Eth, Clock> reboot{eth};
    // Holds the loop on request (P32 board stress, a chip's receive buffer filled and counted); Pump::always.
    StallCommand<Eth, Clock> stall{};
#ifdef WIZNET_IRQ_LOAD
    // Long interrupts and a cold XIP cache on request, the loop's turns measured under them (docs/IRQ_LOAD.md).
    IrqLoadCommand<HW::IrqLoadLever> irqLoad{};
#endif
    // Every service reports its own state, so a host test can assert on all of
    // them rather than on the ones that happen to answer on a socket.
    ServicesCommand serviceStates{eth, node.host()};
#ifdef USE_CYW43
    auto const currentRole = [&eth] {
        return eth.mode() == Eth::Mode::accessPoint ? std::string_view{"ap"}
                                                    : std::string_view{"sta"};
    };
    RoleCommand roleCommand{eth, admin, kApConfig};
#else
    auto const currentRole = [] { return std::string_view{"wired"}; };
#endif

#ifdef USE_LAN8650
    // The segment, as only this node can describe it (PLCA role, beacon
    // state, silicon revision) - and runtime PLCA control, which is what lets
    // the PLCA test matrix run without a reflash per point. Declares
    // Pump::always itself: applying a change drops ready(). LinkCommand.hpp.
    LinkCommand<Eth> linkState{eth};
#endif

    DhcpdCommand<Eth, Clock, decltype(addressServers)> dhcpd{addressServers, NetCfg::dhcpdConfig()};
    StatusCommand status{eth, api, NetCfg::hostname, currentRole};

    // THE ONE LIST (ServiceGroup.hpp). Order here is pump order; the
    // ready-gating, the link-loss resets and the admin handler set all derive
    // from this list, so a service present here cannot be missing from any of
    // them - which is where the deaf-DHCP-server class of bug lived. Services
    // that must run link-down say so themselves (Pump::always: provision,
    // reboot, linkState, led, telemetry), and services whose state belongs to
    // one network declare reset_on_link_loss instead of each carrying the
    // epoch preamble.
    //
    // The address servers still differ per backend for the reason the old
    // pump comments gave: on the radio, apServices decides WHETHER they run,
    // from the mode; on a wire nothing decides for them and addressServers
    // itself is what binds their sockets - leaving it out is not a quiet
    // no-op, it is the deaf server.
    Kvasir::Net::ServiceGroup group{node,          addresses,    slook,
#ifdef USE_CYW43
                                    apServices,    portal,       captiveDns,
#else
                                    addressServers,
#endif
                                    echo,          sink,         source,
                                    serviceStates, diagnostics,  udpEcho,
                                    udpSink,       udpSource,    control,
#ifdef USE_CYW43
                                    provision,     wifiSettings,
#endif
                                    reboot,        stall,        phy,
#ifdef WIZNET_IRQ_LOAD
                                    irqLoad,
#endif
#ifdef USE_LAN8650
                                    linkState,
#endif
                                    led,           telemetry};

    [[maybe_unused]] std::uint32_t turns = 0;
    while(true) {
        telemetry.countLoop();
#ifdef USE_DUAL_CORE
        // Core 0 watches this move; a store rather than an RMW, since there
        // is one writer.
        DualCore::heartbeat.store(++turns, std::memory_order_relaxed);
#endif
        auto const tick = group.poll();
        // NetHealthChecks.hpp: a pass came back, and whether the stack calls it live
        netHealthBeats(tick);
        if(tick.ready) {
            // Group members with a command() are handed over automatically;
            // the explicit ones are command-ONLY components with no per-pass
            // work, listed exactly once, here. (Their command() bodies run once
            // per admin line, out of line: net's LineCommandServer::dispatch.)
            group.serveAdmin(admin,
                             tick,
                             metrics,
                             status,
                             api,
                             fault,
                             ubProbe,
                             dhcpd
#ifdef USE_CYW43
                             ,
                             roleCommand
#endif
            );
        }
        // The link's bus (ApplicationConfig.hpp), on the core whose Startup list holds it: its queued master masks
        // only the calling core, so a turn() from the other core can leave this one masked for good - in the dual
        // build every DMA completion on core 1 was then lost, each frame failed after 2 ms (2026-11-03).
        turnEthBus();
#ifndef USE_DUAL_CORE
        // What a pass owes the platform besides: on the RP2350 the stack protector, the boot guard, the chip's
        // main-loop entries and the watchdog's turn (main.cpp).
        platformTurn(eth);
#endif
    }
}
