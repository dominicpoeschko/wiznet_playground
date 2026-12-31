#pragma once

// `reboot` on Linux: the process starts itself again (host/main.cpp keeps how it was started).
namespace Kvasir::Bootrom { [[noreturn]] void reboot(); }   // namespace Kvasir::Bootrom
