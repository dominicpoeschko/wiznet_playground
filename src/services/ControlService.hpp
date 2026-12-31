#pragma once
// UDP control port, and the one connection this device OPENS rather than
// accepts.
//
//   "connect <port>"  -> the device opens a TCP connection back to the sender.
//                        The whole active-open path (SYN from us, SynSent, the
//                        initial sequence number for an outbound connection)
//                        is otherwise never exercised on hardware: the demo
//                        services only ever accept.
//   "metrics"         -> dump every counter to the log.
//
// Both verbs are matched in full. "cooooooo9999" used to be accepted as
// "connect", and the port accumulator used to wrap silently, so "connect
// 65538" became port 2.

#include "services/NetMetrics.hpp"

#include <array>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <kvasir/Net/NetStack.hpp>
#include <kvasir/Net/Node.hpp>
#include <kvasir/Net/TcpClient.hpp>
#include <kvasir/Net/UdpPort.hpp>
#include <span>
#include <string_view>
#include <uc_log/uc_log.hpp>
#include <utility>

template<typename Eth>
class ControlService {
public:
    using time_point = typename Eth::Clock::time_point;
    using Client     = Kvasir::Net::TcpClient<Eth>;

    // `port` is a service-class UDP binding (node.udp(n, PortClass::service)):
    // it answers one small request at a time. `client` is the one outbound
    // connection (node.tcp_client()); it notices a link loss itself.
    // One command datagram at a time; the replies are short.
    static constexpr auto portClass = Kvasir::Net::PortClass::service;

    ControlService(Eth&                      eth,
                   Kvasir::Net::UdpPort<Eth> port,
                   Client                    client)
      : eth_{eth}
      , port_{std::move(port)}
      , outbound_{std::move(client)} {
        Kvasir::Net::checkPortClass(port_, portClass, "control");
    }

    // The group resets this on a link loss (ServiceGroup): the UDP binding
    // was on the old network. The outbound TcpClient watches the epoch
    // itself, as every client does.
    static constexpr bool resetOnLinkLoss = true;

    void reset() { port_.reset(); }

    // Tick, not now: see Tick.hpp.
    template<typename TickT>
    void service(TickT const& tick) {
        auto const now = tick.now;
        receive(now);   // port_.service() opens the port itself
        outbound_.service(tick);
        driveOutbound(now);
    }

private:
    // A full table is ~57 RTT lines, and RTT logging is slow enough that a
    // flood of "metrics" turned the main loop into a logging loop and stalled
    // eth.poll() - the same shape as the sink-drain stall the sink service
    // documents. Hence the rate limit.
    static constexpr auto metricsInterval  = std::chrono::seconds{2};
    static constexpr auto outboundLifetime = std::chrono::seconds{20};

    void receive(time_point now) {
        port_.service([&](auto& d) {
            auto const text = Kvasir::Net::asText(d.data);

            if(text.starts_with("metrics") && now >= metricsAt_) {
                metricsAt_ = now + metricsInterval;
                NetMetrics::logAll(eth_);
                static constexpr std::string_view ack{"metrics dumped to log\n"};
                (void)port_->reply(d, ack);
            }

            if(auto const port = connectPort(text); port != 0 && outboundIdle()) {
                [[maybe_unused]] bool const started = outbound_.connect(d.from.ip, port);
                outboundDeadline_                   = now + outboundLifetime;
                greeted_                            = false;
                UC_LOG_D("control: connecting out to port {} ({})",
                         port,
                         started ? "started" : "no slot");
            }
        });
    }

    // "connect <port>", or 0 for anything else. Bounded: a uint16_t
    // multiply-accumulate wraps silently.
    static std::uint16_t connectPort(std::string_view text) {
        static constexpr std::string_view verb{"connect "};
        if(!text.starts_with(verb)) { return 0; }
        std::uint32_t value  = 0;
        std::size_t   digits = 0;
        for(char const c : text.substr(verb.size())) {
            if(c < '0' || c > '9') { break; }
            value = value * 10 + static_cast<std::uint32_t>(c - '0');
            if(++digits > 5 || value > 65535) { return 0; }
        }
        return static_cast<std::uint16_t>(value);
    }

    // Nothing in flight: idle, or finished one way or the other.
    [[nodiscard]] bool outboundIdle() const {
        using State  = typename Client::State;
        auto const s = outbound_.state();
        return s == State::idle || s == State::closed || s == State::failed;
    }

    // Greet, echo, then close when the peer does (TcpClient finishes that
    // half itself) or when the lifetime runs out - an outbound connection
    // nobody is talking on is a held pool slot.
    void driveOutbound(time_point now) {
        if(outboundIdle()) { return; }
        auto& stream = outbound_.stream();
        if(outbound_) {
            if(!greeted_) {
                static constexpr std::string_view greeting{"hello-from-device\n"};
                if(stream.send(greeting) > 0) { greeted_ = true; }
            }
            std::array<std::byte, 256> buf{};
            auto const                 got = stream.receive(std::span<std::byte>{buf});
            if(!got.empty()) { (void)stream.send(got); }
        }
        if(now >= outboundDeadline_) {
            UC_LOG_D("control: outbound connection lifetime over");
            outbound_.reset();
        }
    }

    Eth&                      eth_;
    Kvasir::Net::UdpPort<Eth> port_;
    Client                    outbound_;
    time_point                outboundDeadline_{};
    time_point                metricsAt_{};
    bool                      greeted_{false};
};

template<typename Eth>
ControlService(Eth&,
               Kvasir::Net::UdpPort<Eth>,
               Kvasir::Net::TcpClient<Eth>) -> ControlService<Eth>;
