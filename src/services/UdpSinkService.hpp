#pragma once
// UDP sink: count datagrams and bytes, discard both. A "STAT" query gets an
// 8-byte reply of two big-endian 32-bit counters [bytes, packets], which is
// how the host measures loss - it knows what it sent, and this says what
// arrived.

#include "services/ApiMode.hpp"

#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdint>
#include <kvasir/Net/Endian.hpp>
#include <kvasir/Net/FunctionRef.hpp>
#include <kvasir/Net/Udp.hpp>
#include <span>
#include <string_view>
#include <uc_log/uc_log.hpp>
#include <utility>

template<typename Port>
class UdpSinkService {
public:
    UdpSinkService(Port                                port,
                   Kvasir::Net::FunctionRef<ApiMode()> mode)
      : port_{std::move(port)}
      , mode_{mode} {}

    template<typename TickT>
    void service(TickT const& /* tick */) {
        // One handler for both paths: the Datagram is the same type whether
        // it owns its packet or views a stack buffer, so only the buffer
        // choice is the mode's.
        auto const sink = [&](auto& d) { handle(d); };
        if(mode_() == ApiMode::zerocopy) {
            port_.service(sink);
        } else {
            port_.template service<2048>(sink);
        }
    }

private:
    template<typename Datagram>
    void handle(Datagram const& d) {
        std::span<std::byte const> const  payload{d.data};
        static constexpr std::string_view stat{"STAT"};
        if(payload.size() == stat.size()
           && std::equal(payload.begin(),
                         payload.end(),
                         stat.begin(),
                         [](std::byte received, char wanted) {
                             return received == static_cast<std::byte>(wanted);
                         }))
        {
            std::array<std::byte, 8> reply{};
            Kvasir::Net::storeBigEndian<std::uint32_t>(reply, 0, bytes_);
            Kvasir::Net::storeBigEndian<std::uint32_t>(reply, 4, packets_);
            (void)port_->reply(d, reply);
            UC_LOG_D("UDP sink: {} bytes, {} pkts", bytes_, packets_);
            return;
        }
        bytes_ += static_cast<std::uint32_t>(payload.size());
        ++packets_;
    }

    Port                                port_;
    Kvasir::Net::FunctionRef<ApiMode()> mode_;
    std::uint32_t                       bytes_{0};
    std::uint32_t                       packets_{0};
};

template<typename Port>
UdpSinkService(Port,
               Kvasir::Net::FunctionRef<ApiMode()>) -> UdpSinkService<Port>;
