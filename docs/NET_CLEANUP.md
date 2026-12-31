# Net stack cleanup: the checklist

A file-by-file pass over `kvasir_devices/src/kvasir/Devices/` - the Net stack and both drivers (62 files), applying one
set of rules to every file. **All 62 done** (2026-08-06), except the two CYW43
files marked `[~]`, whose remaining work is deliberately deferred until the
radio board can be put back on the test network - see "Verification caveat".

Verified after each batch: eight firmware targets warning-free, 13/13 host unit
tests, and - for the batch that touched every data path - the full device suite
(`scripts/run_all.sh`: services 25/25, throughput 22/22, robustness 12/12,
ipv6 9/9, faults 7/7).

Rules per file:

- modern C++26; `constexpr`/`consteval` wherever the body allows it
- configuration as template config structures
- no short or abbreviated names (RFC and datasheet vocabulary excepted:
  `snd_una`, `rcv_nxt`, `Sn_SR` keep their standard spelling)
- no C-style interfaces: spans instead of pointer+length, returns instead of
  out-parameters, `std::array` instead of `T[N]`
- **no `reinterpret_cast`** unless there is genuinely no other way, and then
  with a comment saying why
- **no name-based overloading** (`load_be16` / `load_be32`): the type selects
  the overload, so it is `load_big_endian<std::uint16_t>`
- **no pointers and no pointer arithmetic** unless there is absolutely no
  alternative. A span knows its length; `p + 12` does not. Frames are built
  through `FrameWriter` and read through `subspan`, and a header writer returns
  the remaining span rather than "one past what I wrote"
- short, reusable functions; modular components

## Drivers (added 2026-08-06)
- [x] W5500_raw.hpp (1725) — partly done: registers, SPI steps, span register API
- [x] W5500.hpp (1973) — DELETED. The chip's own TCP/IP offload driver: nothing
      in this tree used it, and keeping a second description of the same silicon
      alive means the two disagree. What was shared moved out first
      (W5500Registers.hpp, W5500SpiCommands.hpp, W5500Header.hpp) and the
      address types it re-exported are now re-exported by W5500_raw.hpp
- [x] W5500Registers.hpp (121) — written to these rules
- [x] W5500SpiCommands.hpp (85) — written to these rules
- [x] W5500Header.hpp (107) — the 3-byte SPI header, extracted so W5500.hpp
      could go. `BlockSelect` is buildable only by naming what it selects
- [~] Cyw43/Cyw43Raw.hpp (1871) — mem* gone, firmware/CLM/SSID paths use spans; the
      pointer-cursor header building is left until the radio board can be tested
- [~] Cyw43/Cyw43Ll.hpp (1126) — mem* gone, byte access assembled not memcpy'd, span
      buffer accessors added; the bus-header cursors still walk `std::uint8_t*`
- [x] Cyw43/Cyw43PioSpi.hpp (519)
- [x] Cyw43/Cyw43Credentials.hpp (92) — written to these rules
- [x] Cyw43/Cyw43Firmware.hpp (95) — the blob wrapper. **No macros anywhere in
      the tree now**: `tools/cyw43_blob_to_header.py` converts the vendored C
      headers once into `firmware/Cyw43CombinedImage.hpp` and
      `firmware/Cyw43NvramImage.hpp`, which declare the blobs as
      `constexpr std::array<std::uint32_t, N>` packed low byte first. A word
      array is 4-aligned because of what it is, so `CYW43_RESOURCE_ATTRIBUTE`
      is gone; the lengths are constants, so `CYW43_WIFI_FW_LEN` and
      `CYW43_CLM_LEN` are gone. The vendored .h files stay as provenance and
      are included by nothing; `--check` says whether the generated headers are
      still in step. The CLM is reached by `subspan`, not by adding an offset
- [x] TC6_raw.hpp (700) — **superseded and deleted (2026-08-06).** The cleanup
      pass modernised this file in place; it was then replaced outright when a
      real TC6 backend was written for the Microchip LAN8650, because the
      cleanup could not fix what was actually wrong with it. It was on the
      *legacy* driver contract (span `FrameSink`, its own frame ring, the old
      pointer-returning socket API), so no current service would have compiled
      against it — and reading it against the data sheet turned up two protocol
      errors that no amount of tidying would have found: control reads were
      framed as 8 bytes with the value at offset 4 (they are 12, at offset 8),
      and any `PHYINT` triggered a full re-initialisation, which on that chip is
      a sticky aggregate of jabber, over-temperature, under-voltage and PLCA
      events, so the first one would have re-initialised for ever. Replaced by
      `Tc6/Tc6Protocol.hpp`, `Tc6/Tc6Raw.hpp`, `Tc6/Lan8650*.hpp` and
      `test/unit/test_tc6_lan8650.cpp`; see `kvasir_devices/docs/Net/Tc6.md`.
      Still unverified on hardware, for the same reason as before.

## Foundations
- [x] Endian.hpp (56)
- [x] Checksum.hpp (139)
- [x] Address.hpp (164)
- [x] IpAddr.hpp (203)
- [x] Ethernet.hpp (80)
- [x] Isn.hpp (75)
- [x] FunctionRef.hpp (71)
- [x] ByteRing.hpp (87)
- [x] TokenBucket.hpp (60)
- [x] EphemeralPort.hpp (47)
- [x] EntropyPool.hpp (57)
- [x] RttEstimator.hpp (83) — already met the rules
- [x] NetTraits.hpp (721) — the config structures
- [x] BufferArena.hpp (99)
- [x] ArenaRing.hpp (234)
- [x] TxStagingRing.hpp (72)
- [x] FrameBuilder.hpp (89)
- [x] FrameWriter.hpp (new) — the frame-building cursor the layers share
- [x] Packet.hpp (295)
- [x] Host.hpp (185)
- [x] Handles.hpp (232)
- [x] HybridRxQueue.hpp (288)

## Codecs / helpers
- [x] Tlv.hpp (302)
- [x] DnsMessage.hpp (201)
- [x] DhcpMessage.hpp (349)
- [x] FragmentReassembly.hpp (233)
- [x] NetFormatters.hpp (100)
- [x] FaultInjection.hpp (135)
- [x] Counters.hpp (297)
- [x] CounterFields.hpp (101) — done earlier
- [x] NetStack.hpp (250)

## Layers
- [x] L3.hpp (128)
- [x] Arp.hpp (131)
- [x] Icmp.hpp (126)
- [x] Icmpv6.hpp (259)
- [x] Ipv4.hpp (449)
- [x] Ipv6.hpp (556)
- [x] NeighborCache.hpp (322)
- [x] Udp.hpp (355)
- [x] Tcp.hpp (2248) — renamed earlier, re-check
- [x] TcpTypes.hpp / TcpConnection.hpp / TcpOutOfOrder.hpp / TcpConnectionPool.hpp

## Services
- [x] Dhcp.hpp (295)
- [x] Dhcpv6.hpp (289)
- [x] DhcpServer.hpp (316)
- [x] Dhcpv6Server.hpp (264)
- [x] Slaac.hpp (144)
- [x] RouterAdvertiser.hpp (145)
- [x] Dns.hpp (439)
- [x] Sntp.hpp (286)
- [x] Ptp.hpp (409)
- [x] Mdns.hpp (229)
- [x] HostServices.hpp (215) — mine
- [x] UdpPortBinding.hpp (98) — mine

## Traps this pass walked into (do not re-learn these)

- **A host test binary that fails to compile still runs.** The old one is still
  there and still prints "all checks passed". Check the BUILD's exit status,
  then the test output. This nearly hid `Checksum::acc` becoming private.
- **A failed flash leaves the previous image running**, and the device suite
  then passes beautifully against code you did not build. `devcycle.sh` prints
  `FLASH OK`; if it does not, nothing after it means anything.
- **"It is big-endian on the wire" is not always true.** The DHCP transaction
  id and magic cookie are compared as OBJECT REPRESENTATIONS - `xid` is copied
  in raw and `MagicCookie` is spelled in the order those bytes land in
  (0x63538263, not the wire's 63 82 53 63). Reading either with
  `load_big_endian` compares two different numbers, rejects every reply, and
  the device silently never gets a lease. Caught by the device suite in one
  run; use `std::bit_cast<std::array<std::byte, 4>>` and compare bytes.
- **UBSan earns its keep.** Rewriting the checksum's alignment probe with
  `std::align` looked obviously correct and fed the word loop a misaligned
  pointer for odd-addressed buffers. `test_checksum` failed on the spot with
  "load of misaligned address"; a release build would have kept quiet.

## Verification caveat

Everything in `Cyw43*` is **compile-verified only**: the wired board occupies
the isolated test network, so the radio has not run this code. The changes made
there are deliberately local (no restructuring of the bring-up sequence or the
bus cursors) for that reason. Run `wifi_release_log` + `net_mode_cycle.py`
before trusting them.

## Transitional debt — all removed (2026-08-06)

Every pointer-shaped accessor kept alive during the pass is gone, along with its
last caller. Nothing below still exists; the list stays as the record of what
had to be converted to get there.

- `Endian.hpp` pointer forms of `load_big_endian`/`store_big_endian` — 60-odd
  call sites across Tcp/Udp/Ptp/Dhcpv6/Tlv/Ipv6/Icmp/Sntp/Mdns/DhcpMessage and
  10 host test files, all now `(span, offset)`.
- `Ethernet.hpp` pointer overload of `EthHeader::write`.
- `BufferArena::data(block)` — ArenaRing now takes `block_bytes_of().subspan()`,
  which also removed the `const_cast` in its second `run_at` overload: the
  storage belongs to the arena, so one const function serves both callers.
- `FrameBuilder::data()` — the TCP send path was its last user and now builds
  its segment through `pkt.data()` as a span.
- Pointer arithmetic in the out-of-order drain (`block.data.data().data() + skip`)
  and in ICMP's quoted-header parse, both now `subspan`.
