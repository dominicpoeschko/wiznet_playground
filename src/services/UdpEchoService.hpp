#pragma once
// UDP echo: bounce every datagram back where it came from.
//
// The zero-copy path returns the datagram in the very packet it arrived in -
// the stripped headers are the reply's headroom - so a round trip costs no
// copy at all. The copying path exists to be measured against it. Since the
// two receive paths hand out the same Datagram, ONE handler serves both: only
// the buffer differs (`answer` owns the packet, `answer<N>` copies into N
// bytes of stack), and the handler tells them apart by whether `pkt` is
// engaged.
//
// `answer`, not `service`: a datagram stays in the queue until there is room
// for its echo. A burst longer than the staging ring lost its last ones.

#include "services/ApiMode.hpp"

#include <cstddef>
#include <kvasir/Net/FunctionRef.hpp>
#include <span>
#include <utility>

template<typename Port>
class UdpEchoService {
public:
    UdpEchoService(Port                                port,
                   Kvasir::Net::FunctionRef<ApiMode()> mode)
      : port_{std::move(port)}
      , mode_{mode} {}

    template<typename TickT>
    void service(TickT const& /* tick */) {
        auto const echo = [&](auto& d) {
            // Owning path: the reply goes out in the packet it arrived in
            // (the stripped headers are its headroom). Copying path: pkt is
            // empty and the span is what there is. Same handler either way.
            // reply, not sendTo(d.from): the answer leaves from the address the datagram was sent to.
            if(d.pkt) {
                (void)port_->reply(d, std::move(d.pkt));
            } else {
                (void)port_->reply(d, std::span<std::byte const>{d.data});
            }
        };
        if(mode_() == ApiMode::zerocopy) {
            port_.answer(echo);
        } else {
            port_.template answer<2048>(echo);
        }
    }

private:
    Port                                port_;
    Kvasir::Net::FunctionRef<ApiMode()> mode_;
};

template<typename Port>
UdpEchoService(Port,
               Kvasir::Net::FunctionRef<ApiMode()>) -> UdpEchoService<Port>;
