#pragma once
// UDP source: a trigger datagram (first 4 bytes = duration in ms, big-endian)
// starts a blast of sequence-numbered datagrams back to whoever asked.
//
// The sequence number is the point: UDP may reorder and drop, so the host
// counts what arrived and which numbers are missing rather than trusting a
// byte total.

#include "services/ApiMode.hpp"

#include <array>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <kvasir/Net/Endian.hpp>
#include <kvasir/Net/FunctionRef.hpp>
#include <kvasir/Net/Udp.hpp>
#include <uc_log/uc_log.hpp>
#include <utility>

template<typename Port>
class UdpSourceService {
public:
    using time_point = typename Port::Clock::time_point;

    static constexpr std::size_t datagramBytes = 1024;
    // Cap per pass so the blast does not starve the rest of the loop.
    static constexpr int burstPerPass = 64;

    UdpSourceService(Port                                port,
                     Kvasir::Net::FunctionRef<ApiMode()> mode)
      : port_{std::move(port)}
      , mode_{mode} {}

    template<typename TickT>
    void service(TickT const& tick) {
        auto const mode = mode_();
        auto const now  = tick.now;
        // The receive half is the pass shape; the blast below sends
        // unsolicited and needs the socket outside a drain, hence open().
        if(!port_.open()) { return; }

        port_.service([&](auto& d) {
            std::span<std::byte const> const request = d.data;
            // The trigger datagram carries the duration as uint32 milliseconds
            // big-endian on the wire; it becomes a chrono duration right here.
            std::chrono::milliseconds const duration
              = request.size() >= 4
                ? std::chrono::milliseconds{Kvasir::Net::loadBigEndian<std::uint32_t>(request, 0)}
                : defaultDuration;
            peer_     = d.from;
            sequence_ = 0;
            until_    = now + duration;
            active_   = true;
            UC_LOG_D("UDP source: blasting {} ms", duration.count());
        });

        if(active_ && now < until_) {
            for(int datagram = 0; datagram < burstPerPass; ++datagram) {
                if(!emit(mode)) { break; }
                ++sequence_;
            }
        } else if(active_) {
            active_ = false;
            UC_LOG_D("UDP source: done, {} datagrams", sequence_);
        }
    }

private:
    static constexpr std::chrono::milliseconds defaultDuration{5000};

    bool emit(ApiMode mode) {
        if(mode == ApiMode::zerocopy) {
            // Zeroed, because only the first four bytes are written: with
            // plain allocate() the other 1020 were whatever the pool slot
            // last held - a previous TCP segment, a DHCP lease, a portal
            // form - sent to the peer with every datagram (audit 2026-08-21,
            // H10). The copying branch below sends a zero-filled buffer, and
            // the two modes are supposed to be indistinguishable on the wire.
            auto packet = port_->allocateZeroed(datagramBytes);
            if(!packet) { return false; }   // pool drained - resume next poll
            Kvasir::Net::storeBigEndian<std::uint32_t>(packet.data(), 0, sequence_);
            return Kvasir::Net::ok(port_->sendTo(peer_, std::move(packet)));   // staging full
        }
        // Copying variant: build the datagram in our own buffer and let the
        // socket copy it into a packet.
        std::array<std::byte, datagramBytes> out{};
        Kvasir::Net::storeBigEndian<std::uint32_t>(out, 0, sequence_);
        return Kvasir::Net::ok(port_->sendTo(peer_, std::span<std::byte const>{out}));
    }

    Port                                port_;
    Kvasir::Net::FunctionRef<ApiMode()> mode_;
    Kvasir::Net::UdpEndpoint            peer_{};
    time_point                          until_{};
    std::uint32_t                       sequence_{0};
    bool                                active_{false};
};

template<typename Port>
UdpSourceService(Port,
                 Kvasir::Net::FunctionRef<ApiMode()>) -> UdpSourceService<Port>;
