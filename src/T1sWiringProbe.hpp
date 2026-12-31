#pragma once
// Which of the six wires to the MAC-PHY is actually connected.
//
// Runs once at boot, before the driver takes the bus, and answers the only
// question a bench with flying leads keeps asking. It exists because the
// driver cannot: `tc6: RESETC never appeared` is what a missing SCLK, a
// missing CS_N, an unpowered part and a wrong SPI mode all look like from
// inside the driver, and they have four different fixes.
//
// THE TRICK is that every input line here can be interrogated without a scope
// by reading it twice, once with the MCU's own pull-up and once with its
// pull-down. A line nothing is driving follows the pull. A line something is
// driving ignores it. That distinguishes "not connected" from "connected and
// held", which is the distinction the driver's counters cannot make.
//
// WHAT THE PART PROMISES, and therefore what this can check (DS60001734F):
//
//   3.3   IRQ_N is HIGH IMPEDANCE while RESET_N is asserted, and a push-pull
//         output otherwise. So toggling RESET_N must move IRQ_N - if it does
//         not, one of those two wires is not connected.
//   4.1.2 Coming out of reset the part sets RESETC and asserts IRQ_N. So
//         IRQ_N low, with the reset released, is a live and waiting chip.
//   5.1   SDO is driven only while CS_N is asserted. This one turned out NOT
//         to be checkable here - see the note at the test itself - so those
//         two states are printed as evidence and left unjudged.
//
// This is a wiring check and nothing more: it says which lines are alive, not
// whether they carry the right bits. Once the segment works it costs one pair
// of log lines at boot and can stay.

#include "HWConfig.hpp"

#include <chrono>
#include <cstdint>
#include <string_view>
#include <uc_log/uc_log.hpp>

namespace HW {

template<typename Clock>
struct T1sWiringProbe {
    enum class Line : std::uint8_t { floating, drivenHigh, drivenLow };

    static constexpr std::string_view describe(Line line) {
        switch(line) {
        case Line::floating:   return "FLOATING (nothing connected)";
        case Line::drivenHigh: return "driven HIGH";
        case Line::drivenLow:  return "driven LOW";
        }
        return "?";
    }

    // Long enough for the pad's own pull - a weak one - to win against the
    // line's capacitance, which on bench leads is the slow part.
    static void settle() {
        auto const until = Clock::now() + std::chrono::milliseconds{2};
        while(Clock::now() < until) {}
    }

    template<typename Pin>
    static Line sense(Pin pin) {
        apply(action(Kvasir::Io::Action::inputPU, pin));
        settle();
        bool const high = get<0>(apply(read(pin)));
        apply(action(Kvasir::Io::Action::inputPD, pin));
        settle();
        bool const low = get<0>(apply(read(pin)));
        if(high != low) { return Line::floating; }
        return high ? Line::drivenHigh : Line::drivenLow;
    }

    // `maybe_unused` throughout this type, and it is not cosmetic: the whole
    // output of this probe is log lines, and the `release` variant compiles
    // UC_LOG_D away entirely. Without it the probe builds clean in three of
    // the four variants and fails the fourth, which is the house rule about
    // all twelve targets in its most avoidable form.
    template<typename Pin>
    static void report([[maybe_unused]] std::string_view name,
                       [[maybe_unused]] Pin              pin) {
        UC_LOG_D("t1s wiring:   {} reads {}", name, describe(sense(pin)));
    }

    // Put a pin back the way the rest of the image expects to find it.
    // `sense` leaves a pull-down behind, and a probe that changes what it
    // measured is worse than no probe: the driver would then read a line this
    // code pulled low and report it as the chip's answer.
    template<typename Pin>
    static void releaseToSpi(Pin pin) {
        apply(action(Kvasir::Io::Action::inputPN, pin));
        apply(action(Kvasir::Io::Action::PinFunction<1>{}, pin));
    }

    static void run() {
        // ------------------------------------------------------------------
        // 1. Every line as an input, including the four the MCU normally
        //    drives.
        //
        // A correctly wired MAC-PHY presents high impedance on all four of
        // its inputs - SCLK, SDI, CS_N, RESET_N - so those must read
        // FLOATING here, with CS_N the one allowed exception (§3.3 gives it
        // an internal 55 kOhm pull-up, which may or may not beat the MCU's
        // own pull-down; either answer is fine for that one line).
        //
        // Anything else reading `driven` is a line tied to a rail, and on a
        // header-to-header harness that is what an off-by-one connector looks
        // like: whatever lands on a 3V3 pin reads driven HIGH for ever, and
        // whatever lands on a ground pin reads driven LOW.
        // ------------------------------------------------------------------
        UC_LOG_D("t1s wiring: line scan (chip inputs should all be FLOATING)");
        report("SCLK    gp2", Pin::eth_sclk{});
        report("SDI     gp3", Pin::eth_mosi{});
        report("SDO     gp4", Pin::eth_miso{});
        report("CS_N    gp5", Pin::eth_cs{});
        report("IRQ_N   gp6", Pin::eth_int{});
        report("RESET_N gp7", Pin::eth_rst{});

        // Drive the outputs again before the behavioural tests below.
        apply(makeOutputInitHigh(Pin::eth_cs{}));
        apply(makeOutputInitHigh(Pin::eth_rst{}));
        releaseToSpi(Pin::eth_sclk{});
        releaseToSpi(Pin::eth_mosi{});

        // ------------------------------------------------------------------
        // 2. IRQ_N against RESET_N. Assert reset: IRQ_N must go high
        //    impedance (§3.3), so the pull decides it. Release: the part sets
        //    RESETC and pulls IRQ_N low (§4.1.2).
        // ------------------------------------------------------------------
        apply(clear(Pin::eth_rst{}));
        settle();
        [[maybe_unused]] Line const irqInReset = sense(Pin::eth_int{});

        apply(makeOutputInitHigh(Pin::eth_rst{}));
        settle();
        [[maybe_unused]] Line const irqOutOfReset = sense(Pin::eth_int{});

        // "Not low" rather than "floating" in reset, and that distinction was
        // MEASURED, not assumed: on this board IRQ_N reads driven HIGH while
        // the part is held in reset, because the 10 kOhm pull-up to VDDP the
        // data sheet recommends (§3.3) beats the MCU's own weak pull-down.
        // The first version of this check demanded `floating`, and so called
        // a perfectly wired board `unexpected` on the very run that first
        // brought the chip up. What matters is only that IRQ_N MOVES with
        // RESET_N: a line the reset cannot move is a line the chip is not on.
        [[maybe_unused]] bool const irqHealthy
          = irqInReset != Line::drivenLow && irqOutOfReset == Line::drivenLow;
        UC_LOG_D("t1s wiring: IRQ_N in reset {}, out of reset {} -> {}",
                 describe(irqInReset),
                 describe(irqOutOfReset),
                 irqHealthy ? std::string_view{"chip alive, RESET_N and IRQ_N both wired"}
                 : irqInReset == irqOutOfReset
                   ? std::string_view{"RESET_N does not reach the chip, or IRQ_N is not wired"}
                   : std::string_view{"IRQ_N moves with RESET_N but the wrong way round"});

        // ------------------------------------------------------------------
        // 3. SDO against CS_N. SDO is driven only while CS_N is asserted
        //    (§5.1), so it must be high impedance with CS_N high.
        // ------------------------------------------------------------------
        apply(set(Pin::eth_cs{}));
        settle();
        [[maybe_unused]] Line const sdoIdle = sense(Pin::eth_miso{});

        apply(clear(Pin::eth_cs{}));
        settle();
        [[maybe_unused]] Line const sdoSelected = sense(Pin::eth_miso{});
        apply(set(Pin::eth_cs{}));

        // Reported, deliberately WITHOUT a verdict.
        //
        // §5.1 says SDO is driven only while CS_N is asserted, so in theory
        // this separates "the chip does not see CS_N" from "the chip is
        // fine". In practice it does not, and this board is the proof: it
        // reads driven LOW in both states on a part that brings up cleanly
        // and passes traffic. Whatever holds the line - a pull-down on the
        // module, or the part presenting its first bit early - swamps the
        // difference this test was looking for.
        //
        // So it prints the two states as evidence and stops there. The
        // definitive answer for this line is one line further down the log:
        // `tc6: ready` cannot be reached without SDO.
        UC_LOG_D(
          "t1s wiring: SDO with CS_N high {}, with CS_N low {} "
          "(inconclusive by design - `tc6: ready` is the real proof)",
          describe(sdoIdle),
          describe(sdoSelected));

        // Hand every pin back: IRQ_N to the pulled-up input HW::PinConfig set
        // up, the three bus lines to the SPI block that owns them.
        apply(action(Kvasir::Io::Action::inputPU, Pin::eth_int{}));
        releaseToSpi(Pin::eth_miso{});
    }
};

}   // namespace HW
