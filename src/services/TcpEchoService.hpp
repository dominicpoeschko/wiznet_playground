#pragma once
// TCP echo (round trip). Everything that arrives goes straight back out.
//
// This is the service the throughput tests measure a round trip with, so both
// byte-moving paths matter and both are here, selected per pass by ApiMode.

#include "services/ApiMode.hpp"
#include "services/ConnectionLog.hpp"

#include <algorithm>
#include <array>
#include <cstddef>
#include <kvasir/Net/FunctionRef.hpp>
#include <uc_log/uc_log.hpp>

template<typename Port>
class TcpEchoService {
public:
    TcpEchoService(Port                                port,
                   Kvasir::Net::FunctionRef<ApiMode()> mode)
      : port_{port}
      , mode_{mode} {}

    // The mode is read once per pass, exactly as the old per-call parameter
    // guaranteed (ApiMode.hpp says why that matters): holding the SOURCE of
    // the mode rather than a copy of it is what let the parameter go and the
    // signature become the canonical service(Tick).
    template<typename TickT>
    void service(TickT const& /* tick */) {
        auto const mode = mode_();
        // A peer that has hung up and left nothing behind is closed by
        // Port::service() itself (PeerClose::finish_when_drained).
        port_.service(
          [&](auto& conn) {
              (void)(mode == ApiMode::copy ? echoCopy(conn) : echoBorrowed(conn));
              if(conn.closed()) { UC_LOG_D("TCP[{}] closed", port_.number()); }
          },
          onConnect(port_));
    }

private:
    // Out of the receive queue into a buffer of ours, then into the send
    // queue. Bounded by what the send queue will take, so the receive queue is
    // never drained into nowhere.
    template<typename Conn>
    static bool echoCopy(Conn& conn) {
        std::array<std::byte, 2048> buffer{};
        bool                        moved = false;
        for(int round = 0; round < 16; ++round) {
            std::size_t const room = conn.sendSpace();
            if(room == 0) { break; }
            auto const received
              = conn.receive(std::span<std::byte>{buffer}.first(std::min(buffer.size(), room)));
            if(received.empty()) { break; }
            (void)conn.send(std::span<std::byte const>{received});
            moved = true;
        }
        return moved;
    }

    // The borrowing interface, which is one library call now: pipe() moves
    // the bytes where they already sit, and owns the view-acquisition
    // ordering rule that used to live in a comment here (write view first -
    // see Handles.hpp, and the test that keeps it that way).
    template<typename Conn>
    static bool echoBorrowed(Conn& conn) {
        return Kvasir::Net::pipe(conn, conn) > 0;
    }

    Port                                port_;
    Kvasir::Net::FunctionRef<ApiMode()> mode_;
};

template<typename Port>
TcpEchoService(Port,
               Kvasir::Net::FunctionRef<ApiMode()>) -> TcpEchoService<Port>;
