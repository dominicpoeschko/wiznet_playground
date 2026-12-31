#pragma once
// `mode sta|ap [ssid] [passphrase]` - switch the radio between station and
// access-point mode without reflashing.
//
// Both roles ship in one firmware and each keeps its own credentials, so this
// can go back and forth indefinitely. The reply is sent before the switch
// starts, because switching drops this very connection: the driver holds the
// change back for a moment so the bytes get out, and the command server is
// asked to stop reading for the same window - parsing another command on a
// network that is going away is how a role switch used to leave the UDP
// services unbound.
//
// Credentials arrive as words on the command line, never from a config struct
// or a build flag, and are not stored: a reboot goes back to the stored networks
// (`wifi`, services/WifiSettings.hpp). Without words each role starts on its
// stored network. The addresses come from the application, which owns them.

#include <chrono>
#include <kvasir/Net/LineCommandServer.hpp>
#include <string_view>
#include <uc_log/uc_log.hpp>

template<typename Eth, typename Server>
class RoleCommand {
public:
    using AccessPointConfig = typename Eth::AccessPointConfig;
    using time_point        = typename Eth::Clock::time_point;

    RoleCommand(Eth&                     eth,
                Server&                  server,
                AccessPointConfig const& ap)
      : eth_{eth}
      , server_{server}
      , ap_{ap} {}

    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("mode")) { return false; }
        auto const wanted     = cmd.word(1);
        auto const ssid       = cmd.word(2);
        auto const passphrase = cmd.word(3);

        bool switching = false;
        if(wanted == "ap" && Eth::apRole) {
            if(ssid.empty() && !eth_.hasApConfig()) {
                out.putLine("no access point network stored (wifi ap)");
            } else if(!ssid.empty() && passphrase.empty()) {
                // The device's own access point is never open (services/WifiSettings.hpp).
                out.putLine("an access point needs a passphrase: an open one is not served");
            } else {
                AccessPointConfig cfg = ap_;
                cfg.ssid              = ssid;
                cfg.passphrase        = passphrase;
                auto const result     = ssid.empty() ? eth_.startAp() : eth_.startAp(cfg);
                switching             = result.has_value();
                out.putLine(switching ? std::string_view{"switching to ap"}
                                      : Eth::describe(result.error()));
            }
        } else if(wanted == "sta" && Eth::stationRole) {
            auto const result = ssid.empty()
                                ? eth_.connect()
                                : eth_.connect({.ssid = ssid, .passphrase = passphrase});
            switching         = result.has_value();
            out.putLine(switching ? std::string_view{"switching to sta"}
                                  : Eth::describe(result.error()));
        } else {
            out.putLine("usage: mode <sta|ap> [ssid] [passphrase]");
        }

        if(switching) {
            server_.pauseUntil(nowPlusSettle());
            UC_LOG_D("admin: switching role to {}", wanted);
        }
        return true;
    }

    static constexpr std::string_view usage() { return "mode <sta|ap> [ssid] [passphrase]"; }

private:
    static time_point nowPlusSettle() { return Eth::Clock::now() + std::chrono::milliseconds{500}; }

    Eth&              eth_;
    Server&           server_;
    AccessPointConfig ap_;
};

template<typename Eth,
         typename Server>
RoleCommand(Eth&,
            Server&,
            typename Eth::AccessPointConfig const&) -> RoleCommand<Eth,
                                                                   Server>;
