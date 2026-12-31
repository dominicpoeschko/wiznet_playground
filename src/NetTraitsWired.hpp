#pragma once
// The W5500 board's stack sizing, in a file of its own: the Linux build of the
// application (host/) takes the same struct, so that a limit one of the device
// suites finds there is the limit it finds on the board. ApplicationConfig.hpp
// includes this where the wired board's configuration is.

#include <chrono>
#include <cstddef>
#include <kvasir/Net/NetTraits.hpp>
#include <kvasir/Net/drivers/W5500Registers.hpp>

// The wired board's sizing.
//
// This used to be absent, which meant `net_traits_of_t` silently fell back to
// DefaultNetTraits - 8 connections and no arena - while the radio build got 20.
// The two then failed different tests for no reason anyone could see from the
// config: `pool-saturation` asks for 16 connections and got 8, and
// `abrupt-reset` exhausted the pool. A driver with no Traits alias compiles
// perfectly and quietly serves a different device.
//
// Same shape as WifiNetTraits, minus what only the radio needs: no runtime
// role switch here, so the UDP socket budget does not have to cover two sets
// of services at once.
struct WiredNetTraits : Kvasir::Net::BaseNetTraits {
    // A build-time ceiling on what these traits may cost. footprint() - the
    // same arithmetic Node logs at boot - must stay under it, so a config
    // that quietly grows becomes a BUILD error naming the number instead of
    // a boot-log line one flash too late. A RATCHET like the coverage
    // threshold: raise it deliberately, with the growth in hand, never to
    // turn a red build green. Measured 157160 B on 2026-08-28; 159112 B on
    // 2026-11-26 with the tail loss probe on (+640 B: 32 B on each of the 20
    // connections); 16 KiB more with the arena's eight blocks more (below).
    static constexpr std::size_t ramBudget = 176 * 1024;

    // A mechanism the library leaves off by default, on for this board
    // (dominic, 2026-11-26). The tail loss probe with loss detection by time
    // (RFC 8985): a lost LAST segment is sent again after about two round
    // trips instead of waiting out the retransmission timer - with two or
    // three segments in flight that is every loss. What it costs here:
    // docs/TODO.md 000021.
    static constexpr Kvasir::Net::TcpFeatures features{.lossProbe = true};

    // Sized to what the WIRED link can actually drain, which is NOT the same
    // answer as for the radio even though the stack is identical.
    //
    // MACRAW transmits one frame per SEND_OK round trip over SPI, so the
    // device's send rate is bounded by bus latency rather than by the wire.
    // Configured like the radio - 20 connections with 8 KiB windows - the
    // offered load simply exceeds that: the TX staging ring fills, and the
    // first casualty is a SYN-ACK, so new connections stop establishing at
    // all. The device logs `SYN-ACK could not be sent (link backpressure)`
    // and an echo test stalls outright rather than merely slowing down.
    //
    // 20 connections is what the test suites ask for; the deeper staging ring
    // absorbs the bursts their aggregate in flight still makes.
    //
    // THE RECEIVE WINDOW MUST FIT THE CHIP'S RECEIVE RING. Every frame waits
    // in the W5500's 16 KiB socket-0 ring until the driver reads it, and the
    // ring holds whole frames only: 10 full-size ones (1514 B + the 2-byte
    // MACRAW length). A window of 16384 let the peer have 11.3 segments of
    // 1448 B in flight, so whenever the device fell a pass behind, the
    // eleventh frame found the ring full and the chip dropped it - no counter
    // here sees that, only the TCP reassembly behind it
    // (`tcp_out_of_order_parked` +334 in a 10 s upload). Ten segments' worth
    // fits with ~1.2 KiB to spare for ARP/ACKs: +334 -> 0, upload 19.97 ->
    // 21.44-21.97 Mbit/s (2026-11-04, `release`, download/echo unchanged).
    //
    // The send ring was 8192, under six segments: every round trip (~4.5 ms
    // of staging ring, wire and the peer's ACK) shipped one ring and stopped,
    // and the remainder past five full segments went as a Nagle-held partial
    // one (1228 B per segment on average). 16384, same day: download 14.46 ->
    // 18.27-18.28 Mbit/s, echo 8.86 -> 9.63, segments full-size (1444 B).
    // 24576 measured 18.55-18.68 / 10.29 - not taken: one connection's pair
    // would then be 20 of the arena's blocks, more than is left beside the
    // other connections' sixteen reserved ones (see arenaBlocks below).
    static constexpr std::size_t fullFrameInRing
      = 1514 + Kvasir::Wiznet::macRawLengthBytes;         // Ethernet header + 1500 B of IP
    static constexpr std::size_t segmentPayload = 1448;   // MSS 1460 less the timestamp option
    static constexpr Kvasir::Net::TcpSizing tcp{
      .connections = 20,
      // FIVE: 8080-8083 plus the diagnostics page on 8084. A listener table
      // that is one short does not fail loudly - see the note in
      // WifiNetTraits, which is where that trap is written down.
      .listeners = 5,
      // One half-open for each connection (88 B each, 1056 B more than the
      // library's eight): twelve uploads opened at once lost four to resets on
      // the CH390 board with eight - the newer SYNs took over the oldest
      // handshakes while their ACKs were on the way, and those ACKs found
      // nothing (tcp_half_open_recycled +4; 2026-12-15). The library now
      // drops a SYN rather than take over a handshake that young; this keeps
      // a burst up to the pool from waiting a second for its SYNs again.
      .backlog           = 20,
      .rxBytes           = Kvasir::Wiznet::socket0BufferBytes / fullFrameInRing * segmentPayload,
      .txBytes           = 16384,
      .rxKeepPacketBytes = 512,
      // One slot is reserved for the copy path (HybridRxQueue),
      // so 5 slots keep the old capacity of 4 retained packets
      // per connection alongside the reserve.
      .rxChunks = 5,
      // 16, not 8 (2026-12-04, dominic): the board-sized host node against the Linux kernel, load cell, same 32-frame
      // pool - 8 / 16 / 24 blocks: 381 / 230 / 230 retransmission timeouts, 484 / 133 / 94 segments dropped out of
      // order, ~7.5 / ~6 / ~6 s (plans/net_test_strategy). Shared by all connections; 8 entries more.
      .oooBlocks = 16,
      // 40 blocks: the cap below, the floor, and what connections borrow.
      //
      // Twenty connections x two rings x one reserved block was FORTY of the
      // old forty-eight - 83 % of the arena permanently held by connections
      // that are mostly idle, leaving eight blocks for everything actually
      // moving. Capping the reservation at eight connections bounds it at
      // sixteen, so 32 blocks now give the same sixteen shared blocks that 48
      // used to give eight.
      //
      // MEASURED, three runs each, one variable at a time (2026-08-08,
      // 250 MHz, nocopy API), because the arena is not just reservation - it
      // is also the budget `free_space()` advertises as the receive window,
      // so shrinking it too far shrinks the window:
      //
      //   48 blocks, no cap   upload 20.98 20.89 20.97   download 16.99 16.67 16.66
      //   48 blocks, cap 8    upload 21.02 20.90 20.87   download 16.70 16.67 16.64
      //   32 blocks, cap 8    upload 20.86 21.06 20.85   download 16.79 16.75 16.73
      //   24 blocks, cap 8    upload 18.81 18.32 18.48   download 15.92 16.11 16.12
      //
      // The cap itself is free. 32 blocks is free. 24 is not - it costs 11 %
      // of upload, because sixteen reserved plus one connection's eight-block
      // window leaves nothing over.
      //
      // That table is a lone stream over rings that grew into the sixteen
      // reserved blocks while nobody had taken them. They no longer do
      // (ArenaRing::lendableTo): the blocks promised to eight connections stay
      // for them, however many connections nobody reads came first. What is
      // lent is then the arena less sixteen less the floor: 12 blocks of 32,
      // 20 of 40. Measured on the board: a download beside three connections
      // nobody reads moved 24.9 Mbit/s before, 10.8 with 32 blocks and 25.3
      // with 40. Beside three that leave the device's answers unread too it
      // moved 25.3, 11.0 and 25.2, an upload 30.6, 21.0 and 31.0; beside four
      // 11.2, 10.7 and 11.0, an upload 21.9, 20.6 and 21.3. So 40 give back
      // what the rule takes beside three; beside four they do not all of it.
      // 16 KiB of RAM for it. 40 blocks without that rule cured
      // nothing: eight connections nobody reads still left the next one
      // without an answer.
      .arenaBlocks                = 40,
      .arenaBlockBytes            = 2048,
      .arenaReservedBlocksPerConn = 1,
      // Connections past the cap run unreserved, and those of a
      // PortClass::service port (the admin port) take no place among these
      // eight. What each finds: docs/Net/Buffers.md of kvasir_devices.
      .arenaReservingConnections = 8,
      // Two blocks - one connection's pair of rings - that a queue which
      // already holds storage may not take.
      //
      // Without it the arena is first-come: four connections whose peer stops
      // reading grow their rings until every block is spoken for, and the next
      // connection to establish gets NOTHING. It is accepted, it answers pings,
      // and it can never queue a byte, because `free_space()` on a queue that
      // holds no block is exactly what the arena has spare. That is the soak's
      // download-that-sources-nothing (docs/TODO.md 00000a) and the same run's
      // unreadable metrics port, and it reproduces on demand with four unread
      // echo connections (scripts/net_scenarios.py -t arena-starvation).
      //
      // FOUR blocks, because the floor is spent, not merely reserved: a queue
      // that holds none may take one, and it then KEEPS it. Two blocks let one
      // connection in - the download - and the admin port arriving behind it
      // still found nothing and still could not answer, which is the other half
      // of what the soak saw. So the size of the floor is "two blocks per
      // connection without a reservation that must be able to arrive while the
      // arena is held, one for each of its rings": the admin port, and one
      // connection past the eight that find what they were promised.
      //
      // MEASURED, three runs, this board at 250 MHz, nocopy, floor 2 against
      // floor 0 on the same tree and in the same session: identical within the
      // spread (see docs/TODO.md 00000a). A lone stream never approaches the
      // floor - its rings cap at eight blocks each - so it cannot.
      .arenaFloorBlocks = 4,
      // The ring above is the chip's, one for all connections (2026-12-15): eight uploads offered a ring each lost
      // 6 % of their frames in it and one waited 7 s for its retransmission timer. Shared, the parts add up to it
      // (kvasir_devices TcpSizing::linkRxBytes; plans/net_test_strategy/BOARD_RUNS.md).
      .linkRxBytes = Kvasir::Wiznet::socket0BufferBytes / fullFrameInRing * segmentPayload};
    // Fault injection ON for the wired board: it is a development board on a
    // bench, and the recovery paths (SPI soft recovery, watchdogs, SEND_OK
    // timeout, RX stall) are otherwise never executed by any test. See
    // FaultInjection.hpp - this must be false in anything deployed, because
    // the admin port that arms it is bounded by an address check and an
    // optional clear-text token, nothing more.
    static constexpr bool faultInjection = true;
    // The admin port (8083, main.cpp): off in the library's defaults, on here - the suites ask this board
    // everything through it. Bounded by WIZNET_ADMIN_ALLOW and WIZNET_ADMIN_TOKEN (CMakeLists.txt,
    // AdminAccess.hpp); 50 sessions a second rather than the library's 10, because a suite asks in bursts.
    static constexpr bool                                    adminServer = true;
    static constexpr Kvasir::Net::Rate<std::chrono::seconds> adminSessionRate{.count = 50};
    // Same bargain, and the same warning more firmly: this board is on an
    // isolated test network where the only other host is the one running the
    // suite, and it is the only way the DHCPv4/DHCPv6 servers have ever run on
    // real hardware. On a shared network a stranger could use it to hand out
    // addresses, routers and DNS servers to everyone on the link.
    static constexpr bool dhcpServerControl = true;
    // MEASURED, and the tiny slot class does NOT pay here - it is off.
    //
    // The pool can serve small frames (ACKs, ARP, ICMP, DNS, SNTP, PTP) from a
    // 352-byte slot instead of a 1632-byte one, and it does exactly what it
    // claims: twelve tiny slots drop the small class's peak occupancy from 17
    // to 11 (`pool.*_peak` over the admin port). The relief is real and worth
    // nothing, because it does not relax the constraint that actually sets
    // `count` - the transmit staging ring needs FULL-FRAME slots, a tiny slot
    // can never be one, and validate_traits therefore floors `count` at
    // txStagingFrames + 2 = 26 no matter how many tiny slots exist.
    //
    // So the comparison that decides it is at equal `count`, where the numbers
    // are exact rather than measured:
    //
    //   tiny 12, count 26   159,728 bytes
    //   tiny  0, count 26   155,832 bytes   <- 3,896 BYTES SMALLER
    //   tiny  0, count 32   165,640 bytes   <- shipped
    //
    // The tiny class costs 3,896 bytes to reach the same floor. It is strictly
    // worse than simply having fewer small slots, so it stays off.
    //
    // Dropping to count 26 on its own is a real option worth 9,792 bytes. It is
    // NOT taken here on throughput grounds, because on this board throughput
    // cannot currently answer a question that small - see the layout note in
    // docs/WORKFLOW.md. Deciding it needs a layout-controlled comparison.
    static constexpr Kvasir::Net::PacketSizing packets{.count = 32, .largeSlots = 2};
    // Sockets held at once, counted rather than guessed - 10 was one short of
    // what this firmware actually binds, and the shortfall was silent: whichever
    // service asked LAST simply never came up, and which one that was depended
    // on the order the application happened to start them in. It moved from PTP
    // to slook when that order changed, which is how it was finally noticed.
    //
    //   1 DHCPv4 client        1 DHCPv6 client
    //   1 mDNS responder       2 PTP (event + general)
    //   1 slook                4 test ports (9000-9003)
    //   ------------------------------------------------
    //  10 permanently bound, plus DNS and SNTP, which take one each around an
    //  exchange and give it straight back: 12 at the peak.
    // Split by what the port is FOR, not by how many there are.
    //
    // Of the twelve, eight are request/response services that hold one small
    // message at a time - DHCPv4, DHCPv6, mDNS, PTP event and general, slook,
    // and the DNS and SNTP clients' ephemeral ports. Four carry bulk traffic:
    // the echo, sink, source and control ports the suites hammer. A queued
    // datagram costs 48 bytes, so giving the services a depth of sixteen was
    // 5.4 KiB spent on slots that never fill.
    //
    // Two spare in each class: a service port that cannot get a service socket
    // falls back to the bulk pool rather than failing to open, but a device
    // that has to do that has been mis-sized and should say so in `footprint`.
    // Twelve service sockets, not ten. The two extra are the DHCPv4 and DHCPv6
    // SERVERS that `dhcpd` can start (Traits::dhcpServerControl above).
    //
    // At ten this overflowed by exactly two, and the way it failed is the point:
    // both servers reported themselves `running` while never binding a socket,
    // and every DISCOVER on the link was counted in `udp_dropped_no_socket` and
    // dropped. Nothing said why. That is the failure Readiness.md calls out -
    // "running out is silent, whichever service starts last simply never opens"
    // - and it took writing net_dhcp_server.py to see it. The servers now say
    // so in the log and in `dhcpd`, but the budget still has to be right.
    static constexpr Kvasir::Net::UdpSizing udp{.sockets          = 6,
                                                .rxDatagrams      = 16,
                                                .serviceSockets   = 12,
                                                .serviceDatagrams = 2};
    // Two lookups of a `.local` name at once (Mdns.hpp's MdnsQuerier, ~330 B a slot): the admin port's `services
    // mdns` starts each in a slot of its own and never cancels one still out (ServicesCommand.hpp).
    static constexpr Kvasir::Net::ServiceSizing services{.mdnsQueries = 2, .txStagingFrames = 24};
};
