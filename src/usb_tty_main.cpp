// USB CDC-ACM ("tty") exerciser for the Kvasir USB stack.
//
// A separate executable on purpose: the network image is the thing under test
// everywhere else in this repo, and a USB device stack needs its own PLL, its
// own ISR and 16 KiB of DPRAM, none of which the network image should have to
// carry. This one carries nothing else - no Ethernet, no radio - so a failure
// here is a USB failure and a failure there stays a network failure.
//
// What it does: enumerate as a CDC-ACM device and answer a line protocol on it.
// Every command exists because a host script (scripts/usb_tty_test.py) needs
// it to prove one property of the stack:
//
//   id             the build identity - proves WHICH image is answering, the
//                  same way `status` does on the admin port. The compiler is
//                  part of the string, so the gcc and clang builds of this file
//                  are told apart on the wire and not by trusting the flash.
//   ping           -> pong. Liveness with the smallest possible transfer.
//   echo <text>    the line back. Device->host framing of short writes.
//   blast <n>      n bytes of a known pattern, then "done". Device->host bulk:
//                  throughput and, at multiples of 64 and 4096, the zero-length
//                  packet and send-buffer boundaries.
//   sink <n>       consume the next n raw bytes, reply "sum <adler32>". Host->
//                  device bulk: throughput and byte-exactness without echoing
//                  them back through the slower direction.
//   stats          rx/tx byte and line counters - what the device saw.
//
// Composition mirrors ai_aw41_omniscope_fw, the one other firmware in ~/repos
// that drives this stack, so an API change there and here breaks the same way.

#include "HWConfig.hpp"
#include "HWConfigCommon.hpp"
#include "services/SourcePattern.hpp"

#include <algorithm>
#include <array>
#include <charconv>
#include <chip/rp_common/SerialNumber.hpp>
#include <chip/rp_common/usb/backend.hpp>
#include <cmake_git_version/version.hpp>
#include <core/SystemControl.hpp>
#include <cstddef>
#include <cstdint>
#include <kvasir/Devices/USB/CdcAcm.hpp>
#include <kvasir/Runtime/Standard.hpp>
#include <kvasir/StartUp/StartUp.hpp>
#include <optional>
#include <span>
#include <string_view>
#include <uc_log/uc_log.hpp>

using Clock = HW::SystickClock;
// the fault handler, the stack protector, a boot-loop guard and the boot report (kvasir/Runtime/Standard.hpp)
using Runtime = Kvasir::Runtime::Standard<Clock>;

struct USBConfig {
    static constexpr auto manufacturerString = "wiznet_playground";
    static constexpr auto productString      = CMakeGitVersion::Target::Name;
    static constexpr auto serialNumberString = []() { return Kvasir::serialNumberString(); };
    static constexpr auto productVersionBcd  = 0x0100;
    // Raspberry Pi's VID with the Pico SDK's CDC PID: the host binds the
    // stock cdc_acm driver and no udev rule or inf file is needed.
    static constexpr auto vendorId  = 0x2e8a;
    static constexpr auto productId = 0x000a;
};

using USB = Kvasir::USB::CdcAcm<Kvasir::USB::Rp::Backend, Clock, USBConfig>;

using Startup
  = Kvasir::Startup::Startup<HW::ClockSettings, Clock, HW::ComBackend, Runtime, HW::PinConfig, USB>;

namespace {

struct Stats {
    std::uint32_t rxBytes{0};
    std::uint32_t txBytes{0};
    std::uint32_t lines{0};
};

// A reply under construction. StaticString has no append; this is the whole
// of what the replies below need, and a reply that would overflow is cut
// rather than corrupted.
template<std::size_t N>
struct Reply {
    std::array<char, N> buf{};
    std::size_t         len{0};

    void append(std::string_view sv) {
        auto const n = std::min(sv.size(), buf.size() - len);
        std::copy_n(sv.begin(), n, buf.begin() + static_cast<std::ptrdiff_t>(len));
        len += n;
    }

    void append(std::uint32_t v) {
        std::array<char, 16> d{};
        auto [p, ec] = std::to_chars(d.data(), d.data() + d.size(), v);
        append(std::string_view{d.data(), p});
    }

    [[nodiscard]] std::string_view view() const { return {buf.data(), len}; }
};

std::optional<std::uint32_t> parseU32(std::string_view s) {
    std::uint32_t v{};
    auto [p, ec] = std::from_chars(s.data(), s.data() + s.size(), v);
    if(ec != std::errc{} || p != s.data() + s.size()) { return std::nullopt; }
    return v;
}

/// The console: the byte counters and everything that touches them. `parse_u32` above is
/// pure and stays a free function; main() holds one of these.
struct Console {
    Stats stats{};

    // Bounded: a host that stops reading leaves isSendReady() false for ever, and
    // every wait here has to end - the same rule as on the network side. 500 ms is
    // two orders of magnitude above a full-speed frame; a host that has not drained
    // 4 KiB in that time has gone away.
    bool writeAll(std::span<std::byte const> data) {
        auto const deadline = Clock::now() + std::chrono::milliseconds{500};
        while(!data.empty()) {
            if(!USB::isConnected()) { return false; }
            if(USB::isSendReady()) {
                // send() copies into the adapter's 4 KiB buffer; anything larger
                // is refused rather than truncated, so chunk to what it accepts.
                auto const chunk = data.first(std::min<std::size_t>(data.size(), 4096));
                if(USB::send(chunk)) {
                    stats.txBytes += static_cast<std::uint32_t>(chunk.size());
                    data = data.subspan(chunk.size());
                    continue;
                }
            }
            if(Clock::now() > deadline) { return false; }
        }
        return true;
    }

    bool writeLine(std::string_view s) {
        if(!writeAll(std::as_bytes(std::span{s}))) { return false; }
        static constexpr std::array<std::byte, 1> nl{std::byte{'\n'}};
        return writeAll(nl);
    }

    // Device->host bulk: the checked stream of the transfer tests
    // (services/SourcePattern.hpp, scripts/checked_stream.py), made a byte at a
    // time - four bytes of state, no table. It was the offset modulo 251, which
    // repeats: a run of 251 * k bytes that went missing, came twice or changed
    // places with another read the same. The 2039-byte period is a multiple of
    // no packet, buffer or chunk here, and no shift of it looks like it.
    void blast(std::uint32_t count) {
        static std::array<std::byte, 4096> buf{};
        SourceStream                       stream{};
        std::uint32_t                      offset = 0;
        while(offset < count) {
            auto const len = std::min<std::uint32_t>(count - offset, buf.size());
            for(std::uint32_t i = 0; i < len; ++i) { buf[i] = stream.next(); }
            if(!writeAll(std::span<std::byte const>{buf.data(), len})) {
                UC_LOG_W("blast: host stopped reading after {} of {} bytes", offset, count);
                return;
            }
            offset += len;
        }
        writeLine("done");
    }

    // Host->device bulk: consume n raw bytes straight out of the receive queue and
    // answer with an Adler-32 over them. Adler rather than a sum so a swapped pair
    // of bytes changes the answer.
    void sink(std::uint32_t count) {
        std::uint32_t a        = 1;
        std::uint32_t b        = 0;
        std::uint32_t received = 0;
        auto          deadline = Clock::now() + std::chrono::seconds{5};
        while(received < count) {
            // Not `c`: uc_log's escaping lambda binds that name and -Wshadow fires on
            // the log line below.
            std::byte in{};
            if(USB::getRecvBuffer().popInto(in)) {
                a = (a + static_cast<std::uint32_t>(in)) % 65521U;
                b = (b + a) % 65521U;
                ++received;
                deadline = Clock::now() + std::chrono::seconds{5};
                continue;
            }
            if(Clock::now() > deadline) {
                UC_LOG_W("sink: host stopped sending after {} of {} bytes", received, count);
                writeLine("timeout");
                return;
            }
        }
        stats.rxBytes += received;
        Reply<32> reply{};
        reply.append("sum ");
        reply.append((b << 16) | a);
        writeLine(reply.view());
    }

    void handleLine(std::string_view line) {
        ++stats.lines;
        auto const sp  = line.find(' ');
        auto const cmd = line.substr(0, sp);
        auto const arg = sp == std::string_view::npos ? std::string_view{} : line.substr(sp + 1);

        if(cmd == "id") {
            Reply<256> reply{};
            reply.append("id ");
            reply.append(CMakeGitVersion::fullVersion);
            writeLine(reply.view());
        } else if(cmd == "ping") {
            writeLine("pong");
        } else if(cmd == "echo") {
            writeLine(arg);
        } else if(cmd == "blast") {
            if(auto n = parseU32(arg)) {
                blast(*n);
            } else {
                writeLine("err blast <bytes>");
            }
        } else if(cmd == "sink") {
            if(auto n = parseU32(arg)) {
                sink(*n);
            } else {
                writeLine("err sink <bytes>");
            }
        } else if(cmd == "stats") {
            Reply<96> reply{};
            reply.append("rx ");
            reply.append(stats.rxBytes);
            reply.append(" tx ");
            reply.append(stats.txBytes);
            reply.append(" lines ");
            reply.append(stats.lines);
            writeLine(reply.view());
        } else if(!cmd.empty()) {
            writeLine("err unknown command");
        }
    }
};

}   // namespace

int main() {
    // the boot line (version, reset cause, what the run before ended in) came from Boot::Report before main
    UC_LOG_D("usb tty: VID {:#06x} PID {:#06x} serial {}",
             USBConfig::vendorId,
             USBConfig::productId,
             std::string_view{Kvasir::serialNumberString()});

    Console console{};

    // Line assembly. 256 is longer than any command; a line that overruns it
    // is discarded whole rather than split into two half-commands.
    std::array<char, 256> line{};
    std::size_t           len       = 0;
    bool                  overflow  = false;
    bool                  connected = false;

    while(true) {
        bool const nowConnected = USB::isConnected();
        if(nowConnected != connected) {
            connected = nowConnected;
            UC_LOG_D("usb tty: {}", connected ? "host opened the port" : "host closed the port");
        }

        std::byte in{};
        if(!USB::getRecvBuffer().popInto(in)) { continue; }
        ++console.stats.rxBytes;
        auto const ch = static_cast<char>(in);
        if(ch == '\n' || ch == '\r') {
            if(!overflow && len > 0) { console.handleLine(std::string_view{line.data(), len}); }
            len      = 0;
            overflow = false;
            continue;
        }
        if(len < line.size()) {
            line[len++] = ch;
        } else {
            overflow = true;
        }
    }
}

template struct Kvasir::Startup::Start<Startup>;
