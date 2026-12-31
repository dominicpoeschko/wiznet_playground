#pragma once

// `reboot` in tests/wifi_start_test.cpp: the end of this boot's process (Ended::byReboot).
namespace Kvasir::Bootrom { [[noreturn]] void reboot(); }   // namespace Kvasir::Bootrom
