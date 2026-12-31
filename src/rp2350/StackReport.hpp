#pragma once
// Which stack "the stack high-water mark" means for the code that reports it: Telemetry's
// boot-log line and the admin port's `stack_used`. The single-core builds report the one
// stack there is, painted and measured by StackUsage. In the dual-core build the reporters
// run on core 1, whose stack is the linker's .stack1: the SDK fills it with a pattern at
// launch and SecondaryCore::stackHighWater() reads how much was ever used, which is the
// same measurement by the same method. Core 0's own figure goes out in its `core1 alive`
// line, from StackUsage directly. Both builds give a PaintSweep for the periodic report, which
// reads a slice per call instead of the whole region (StackUsage.hpp says why).

#include "ApplicationConfig.hpp"
#include "StackUsage.hpp"

namespace HW {

#ifdef USE_DUAL_CORE
using StackReport = DualCore::StackReportOf<Core1>;
#else
using StackReport = StackUsage;
#endif

}   // namespace HW
