#pragma once

// uc_log.hpp reads kvasir_config.hpp (log sink, log clock) before anything else; every other header in
// any order.
#include <chip/chip.hpp>
#include <uc_log/uc_log.hpp>

namespace HW {
using ComBackend = uc_log::ComBackend<uc_log::Tag::User>;

// The clock tree (chip/rp_common/clock_config.hpp): Provides (every driver's clock checked against it), the clock
// init, and what the chip's Clocks::DegradedBoot and a Clocks::Resus need of it - with the two numbers spelled once.
using ClockSettings = Kvasir::DefaultClockSettings::Settings<clockSpeedValue, crystalSpeed>;
}   // namespace HW
