#pragma once
// TCP sink: one-way PC -> device. Everything that arrives is counted and
// discarded, which is how the upload direction gets measured.
//
// It also answers the `sink` admin command, because the upload direction is
// the one the host CANNOT check for itself: those bytes arrive here and are
// dropped, so nothing on the far side ever sees what actually turned up.
// Counting bytes proves traffic; comparing the digest proves the bytes were
// right.

#include "services/ApiMode.hpp"
#include "services/ConnectionLog.hpp"

#include <array>
#include <cstddef>
#include <cstdint>
#include <kvasir/Net/FunctionRef.hpp>
#include <kvasir/Net/LineCommandServer.hpp>
#include <span>
#include <string_view>
#include <uc_log/uc_log.hpp>

template<typename Port>
class TcpSinkService {
public:
    TcpSinkService(Port                                port,
                   Kvasir::Net::FunctionRef<ApiMode()> mode)
      : port_{port}
      , mode_{mode} {}

    template<typename TickT>
    void service(TickT const& /* tick */) {
        auto const mode = mode_();
        port_.service(
          [&](auto& conn) {
              (void)(mode == ApiMode::copy ? drainCopy(conn) : drainBorrowed(conn));
              if(conn.closed()) { UC_LOG_D("TCP[{}] closed", port_.number()); }
          },
          onConnect(port_));
    }

    //   sink        -> digest and byte count of everything received
    //   sink reset  -> start a fresh measurement
    //   sink on/off -> hashing costs ~10 % of upload throughput, so it is off
    //                  unless a verification run asks for it
    template<typename Writer>
    bool command(Kvasir::Net::CommandLine const& cmd,
                 Writer&                         out) {
        if(!cmd.is("sink")) { return false; }
        auto const sub = cmd.word(1);
        if(sub == "reset") {
            restart();
            out.putLine("sink reset");
        } else if(sub == "on") {
            restart();
            digesting_ = true;
            out.putLine("sink digest on");
        } else if(sub == "off") {
            digesting_ = false;
            out.putLine("sink digest off");
        } else {
            out.put("sink_bytes ");
            out.putUint(static_cast<std::uint32_t>(bytes_ & 0xffffffffU));
            out.put("\nsink_bytes_hi ");
            out.putUint(static_cast<std::uint32_t>(bytes_ >> 32));
            out.put("\nsink_digest_lo ");
            out.putUint(static_cast<std::uint32_t>(digest_ & 0xffffffffU));
            out.put("\nsink_digest_hi ");
            out.putUint(static_cast<std::uint32_t>(digest_ >> 32));
            out.put("\nsink_digest_enabled ");
            out.putUint(digesting_ ? 1U : 0U);
            out.put("\n");
        }
        return true;
    }

    static constexpr std::string_view usage() { return "sink [reset|on|off]"; }

private:
    static constexpr std::uint64_t fnvOffset = 0xcbf29ce484222325ULL;
    static constexpr std::uint64_t fnvPrime  = 0x100000001b3ULL;

    void restart() {
        digest_ = fnvOffset;
        bytes_  = 0;
    }

    // FNV-1a over the stream: one xor and one multiply per byte. Cheap, but
    // not free - measured at ~10 % of upload throughput (20.3 vs 22.7 Mbit/s),
    // which would silently distort the very number the throughput test exists
    // to report. Hence the on/off switch rather than always-on.
    void absorb(std::span<std::byte const> data) {
        if(!digesting_) { return; }
        std::uint64_t hash = digest_;
        for(std::byte const byte : data) {
            hash ^= static_cast<std::uint64_t>(std::to_integer<std::uint8_t>(byte));
            hash *= fnvPrime;
        }
        digest_ = hash;
        bytes_ += data.size();
    }

    // Drain EVERYTHING available, not one buffer's worth: a single receive()
    // per pass caps this service at buf.size() per poll, so its throughput
    // would be set by how often the main loop runs rather than by the link.
    // Bounded all the same - draining "until empty" starves the main loop, the
    // driver's RX batch never advances, and the watchdog quite correctly
    // declares the device stalled. Several buffers per pass keeps the receive
    // window open without owning the CPU.
    template<typename Conn>
    bool drainCopy(Conn& conn) {
        std::array<std::byte, 2048> buf{};
        bool                        got = false;
        for(int drained = 0; drained < 8; ++drained) {
            auto const bytes = conn.receive(buf);
            if(bytes.empty()) { break; }
            absorb(bytes);
            got = true;
        }
        return got;
    }

    // Same bound, borrowing instead of copying: the bytes are never moved,
    // only accounted for. A read view consumes what it is told to on
    // destruction, so discarding here is commit(all).
    template<typename Conn>
    bool drainBorrowed(Conn& conn) {
        bool got = false;
        for(int drained = 0; drained < 8; ++drained) {
            auto received = conn.receiveView();
            if(!received) { break; }
            absorb(received.bytes());
            received.commit(received.bytes().size());
            got = true;
        }
        return got;
    }

    Port                                port_;
    Kvasir::Net::FunctionRef<ApiMode()> mode_;
    bool                                digesting_{false};
    std::uint64_t                       digest_{fnvOffset};
    std::uint64_t                       bytes_{0};
};

template<typename Port>
TcpSinkService(Port,
               Kvasir::Net::FunctionRef<ApiMode()>) -> TcpSinkService<Port>;
