#pragma once
// What the application (NetMain.hpp) stands on, on the RP2350. NetMain.hpp includes <Platform.hpp>, and each build
// has exactly one file of that name on its include path: this directory for the firmware (CMakeLists.txt), host/
// for the Linux build. The names it owes the application are listed at the head of NetMain.hpp.

#include "ApplicationConfig.hpp"
#include "StackUsage.hpp"
//

#include "Entropy.hpp"
#include "StatusLed.hpp"
#include "Telemetry.hpp"

#include <cstdint>
#include <kvasir/Health/Health.hpp>
#include <kvasir/Util/attributes.hpp>
#include <string_view>

#ifdef USE_LAN8650
    #include "T1sWiringProbe.hpp"
#endif
#ifdef USE_CYW43
    #include "services/WifiSettings.hpp"

    #include <chip/rp_common/FlashRegion.hpp>
    #include <kvasir/Runtime/CellStore.hpp>
#endif
#include <kvasir/Runtime/AnnouncedReset.hpp>
#include <kvasir/StartUp/StartUp.hpp>

// The health-gated watchdog (NetHealth.hpp): fed only while the network's checks beat. Its turns run in the loop
// that owns the board - netMain's on one core, core 0's watch loop in the dual build - and its boot half (holdOff,
// logReport) first thing in main.
using Health = Kvasir::Health::Supervisor<Startup, Watchdog, Clock>;

// fed while an announced reset waits for the log printer (kvasir/Runtime/AnnouncedReset.hpp)
template<>
struct Kvasir::AnnouncedReset::WatchdogFor<Kvasir::Tag::User> {
    using type = ::Watchdog;
};

#ifdef USE_CYW43
// The radio's networks, in two sectors of the flash of their own (services/WifiSettings.hpp says where and why there).
using WifiSettingsCells = Kvasir::Flash::CellStore<
  Kvasir::Flash::Region<WifiSettings::flashOffset, WifiSettings::flashSectors>,
  WifiSettings::Stored>;
#endif

// The supervisor's turn, out of line and in flash: inlined into netMain, which runs from SRAM (KVASIR_HOT_FUNC), its
// code took 1.1-1.7 KiB of SRAM per image for a call that does its work once a period (10 ms) and otherwise reads the
// clock and returns.
[[gnu::noinline]] inline void healthTurn() { Health::service(); }

// What the application (NetMain.hpp) asks of its platform besides the names above. The link driver finds its chip by
// itself, so there is nothing to hand over; and a pass of the single-core loop owes the board these four.
inline void platformAttach(Eth& /* eth */) {}

[[gnu::always_inline]] inline void platformTurn(Eth& /* eth */) {
    Runtime::StackProtector::turn();
    Runtime::Guard::turn();   // the boot guard: a run this long is healthy
    Startup::runChipEntries<Kvasir::Hook::MainLoop>();   // RP: the degraded boot's switch-up
    healthTurn();                                        // the watchdog, fed while the checks beat
}
