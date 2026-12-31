#pragma once
// The DNS half of the captive portal: while this device IS the network, every
// name resolves to this device.
//
// Without it a phone that joins the access point sits on a network where
// nothing resolves, shows "no internet", and offers no way to reach the
// provisioning page short of typing an address into a browser - which is
// exactly the step the portal exists to avoid. With it, the phone's own
// connectivity probe is answered by this device, gets a redirect instead of the
// 204 it expected, and opens the page by itself.
//
// WHEN it runs is the same rule ApServices follows and for the same reason:
// only while `eth.mode()` is accessPoint. A DNS server that answered every
// query with this board's address on a network we merely JOINED would break
// name resolution for every other host on it. That is not a hypothetical
// carelessness - it is the identical mistake the address servers had to be
// guarded against, and the guard belongs in the same shape so the two are
// obviously the same policy.
//
// The reply itself is the stack's: Kvasir::Net::dns::captiveReply
// (kvasir_devices src/kvasir/Net/CaptiveDns.hpp, docs/Net/CaptiveDns.md), which
// is unit-tested and fuzzed against RFC 1035 there.

#include <array>
#include <cstddef>
#include <kvasir/Net/CaptiveDns.hpp>
#include <kvasir/Net/NetStack.hpp>
#include <kvasir/Net/Node.hpp>
#include <kvasir/Net/Udp.hpp>
#include <kvasir/Net/UdpPort.hpp>
#include <optional>
#include <span>
#include <uc_log/uc_log.hpp>
#include <utility>

template<typename Eth>
class CaptiveDns {
public:
    using Clock = typename Eth::Clock;

    static constexpr std::uint16_t dnsPort = 53;

    // `port` is node.udp(CaptiveDns::dnsPort, PortClass::service): one query at
    // a time, answered at once.
    // One 512-byte answer per question; never a stream.
    static constexpr auto portClass = Kvasir::Net::PortClass::service;

    CaptiveDns(Eth&                      eth,
               Kvasir::Net::UdpPort<Eth> port)
      : eth_{eth}
      , port_{std::move(port)} {
        Kvasir::Net::checkPortClass(port_, portClass, "captive-dns");
    }

    // Tick, not now: see Tick.hpp.
    template<typename TickT>
    void service(TickT const& /* tick */) {
        if constexpr(!Eth::apRole) {
            return;
        } else {
            if(epoch_.changed(eth_)) { reset(); }
            if(eth_.mode() != Eth::Mode::accessPoint) {
                // Not ours to serve. Hand the socket back rather than merely
                // stop reading it: a bound port that answers nothing is a
                // silent black hole for anything else that wants port 53.
                reset();
                return;
            }
            // 512 bytes: the classic UDP DNS message limit (RFC 1035 §4.2.1).
            port_.template answer<512>([&](auto& d) {
                std::array<std::byte, Kvasir::Net::dns::captiveReplyCapacity> out{};
                auto const reply = Kvasir::Net::dns::captiveReply(
                  std::span<std::byte const>{d.data},
                  eth_.host.hasIp() ? std::optional{eth_.host.ip} : std::nullopt,
                  out);
                if(reply.empty()) { return; }
                if(!announced_) {
                    UC_LOG_D("captive dns: answering every name with this device");
                    announced_ = true;
                }
                (void)port_->reply(d, reply);
            });
        }
    }

    void reset() {
        if(announced_) {
            UC_LOG_D("captive dns: released");
            announced_ = false;
        }
        port_.reset();
    }

private:
    Eth&                        eth_;
    Kvasir::Net::LinkEpoch<Eth> epoch_{};
    Kvasir::Net::UdpPort<Eth>   port_;
    bool                        announced_{false};
};

template<typename Eth>
CaptiveDns(Eth&,
           Kvasir::Net::UdpPort<Eth>) -> CaptiveDns<Eth>;
