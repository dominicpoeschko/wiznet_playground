#pragma once
// TCP source: one-way device -> PC. Blasts as much as the send queue will
// take, which is how the download direction gets measured.
//
// The payload is DETERMINISTIC, not arbitrary. A download test that only
// counts bytes proves traffic, not correctness - a device corrupting every
// byte would pass. The host knows this generator (scripts/checked_stream.py),
// so it verifies the whole stream byte for byte with no cooperation from us
// and no cost on this side.
//
// A connection's stream is ONE table, over and over, from the connection's
// first byte. Two things about it are what the check rests on:
//
//   - The table is 2039 bytes, a prime, of xorshift32's top byte. A stream
//     that repeats every N bytes reads the same after a run of N * k bytes
//     went missing, came twice or changed places with another - and
//     `(i * 31 + 7) & 0xFF`, which this was, repeats every 256, so a whole
//     queue block of 1024 or 2048 bytes could do any of the three unseen. No
//     block, queue or segment here is a multiple of 2039.
//   - Where the stream stands is kept per CONNECTION, across refills. Starting
//     the table again at every refill agrees with the host only while every
//     refill is a multiple of the period: true for queues of whole blocks,
//     false for any other, and then the test reports a corruption that is
//     none.

#include "services/ApiMode.hpp"
#include "services/ConnectionLog.hpp"
#include "services/SourcePattern.hpp"

#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdint>
#include <kvasir/Net/FunctionRef.hpp>
#include <span>
#include <uc_log/uc_log.hpp>

template<typename Port>
class TcpSourceService {
public:
    static constexpr std::size_t patternSize = sourcePatternSize;

    TcpSourceService(Port                                port,
                     Kvasir::Net::FunctionRef<ApiMode()> mode)
      : port_{port}
      , mode_{mode} {
        fillSourcePattern(pattern_);
    }

    template<typename TickT>
    void service(TickT const& /* tick */) {
        auto const mode = mode_();
        port_.service(
          [&](auto& conn) {
              Position* const position = positionOf(conn);
              if(position == nullptr) {
                  // Cannot happen (positions_ says why); a stream nobody can
                  // check is not sent.
                  conn.abort();
                  return;
              }
              if(mode == ApiMode::copy) {
                  sendCopy(conn, position->phase);
              } else {
                  sendBorrowed(conn, position->phase);
              }
              if(conn.closed()) { UC_LOG_D("TCP[{}] closed", port_.number()); }
          },
          [&](auto& conn) {
              if(Position* const position = positionOf(conn); position != nullptr) {
                  position->phase = 0;
              }
              onConnect(port_)(conn);
          });
    }

    [[nodiscard]] std::span<std::byte const> pattern() const { return pattern_; }

private:
    // Where a connection's stream stands in the table.
    struct Position {
        void const* stream{};
        std::size_t phase{};
    };

    // What one pass hands a connection in copy mode, at most. It was the
    // length of the table while that was 2048; the throughput of copy mode is
    // measured with it, so it stays.
    static constexpr std::size_t copyBytesPerPass = 2048;

    // The entry of this connection, made on its first use. The pool hands the
    // accept hook and every later pass of a connection the same Stream object,
    // so its address names the connection for as long as it lives; an entry is
    // kept when the connection ends and found again by the next one in that
    // slot, which the accept hook puts back at the table's start.
    template<typename Conn>
    [[nodiscard]] Position* positionOf(Conn const& conn) {
        void const* const stream = &conn;
        Position*         unused = nullptr;
        for(auto& position : positions_) {
            if(position.stream == stream) { return &position; }
            if(unused == nullptr && position.stream == nullptr) { unused = &position; }
        }
        if(unused != nullptr) { unused->stream = stream; }
        return unused;
    }

    void advance(std::size_t& phase,
                 std::size_t  sent) const {
        phase = (phase + sent) % pattern_.size();
    }

    // The table from `phase` to its end, cut to `limit`.
    [[nodiscard]] std::span<std::byte const> run(std::size_t phase,
                                                 std::size_t limit) const {
        return std::span<std::byte const>{pattern_}.subspan(phase).first(
          std::min(pattern_.size() - phase, limit));
    }

    template<typename Conn>
    void sendCopy(Conn&        conn,
                  std::size_t& phase) {
        std::size_t budget = std::min(copyBytesPerPass, conn.sendSpace());
        while(budget > 0) {
            std::size_t const sent = conn.send(run(phase, budget));
            // Nothing taken: stop instead of spinning (sendSpace() is 0 itself
            // once the connection no longer sends).
            if(sent == 0) { return; }
            advance(phase, sent);
            budget -= sent;
        }
    }

    // Assemble straight into the send queue. Each view hands back one
    // contiguous run, so this loops until the queue stops offering room; a
    // view is filled whole, across the table's end.
    template<typename Conn>
    void sendBorrowed(Conn&        conn,
                      std::size_t& phase) {
        while(auto outgoing = conn.sendView()) {
            auto const  into   = outgoing.bytes();
            std::size_t filled = 0;
            while(filled < into.size()) {
                auto const from = run(phase, into.size() - filled);
                std::ranges::copy(from, into.subspan(filled).begin());
                filled += from.size();
                advance(phase, from.size());
            }
            outgoing.commit(filled);
        }
    }

    Port                                port_;
    Kvasir::Net::FunctionRef<ApiMode()> mode_;
    // In RAM rather than a constexpr table in flash: this is the hot read of
    // the download path, and XIP is not SRAM.
    std::array<std::byte, patternSize> pattern_{};
    // One entry a connection the stack can have: a pool's slots are at most
    // that many, and an entry is made per slot, never per connection.
    std::array<Position, Port::Stream::Traits::tcpConnections> positions_{};
};

template<typename Port>
TcpSourceService(Port,
                 Kvasir::Net::FunctionRef<ApiMode()>) -> TcpSourceService<Port>;
