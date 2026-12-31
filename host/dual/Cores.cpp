// The two cores as two threads, each on a stack of its own between the linker script's symbols.
#include <Platform.hpp>
#include <cstdio>
#include <cstdlib>
#include <pthread.h>
#include <unistd.h>

// The linker symbols _LINKER_stack_start_ .. _LINKER_stack1_end_ are set on these two (dual.cmake, --defsym). Of
// different sizes, so that one core's figure reported as the other's is seen.
extern "C" {
extern std::uint32_t wiznetHostCore0Stack[Board::core0StackBytes / sizeof(std::uint32_t)];
extern std::uint32_t wiznetHostCore1Stack[Board::core1StackBytes / sizeof(std::uint32_t)];
alignas(4096) std::uint32_t wiznetHostCore0Stack[Board::core0StackBytes / sizeof(std::uint32_t)];
alignas(4096) std::uint32_t wiznetHostCore1Stack[Board::core1StackBytes / sizeof(std::uint32_t)];
}

namespace {
template<std::size_t Words>
void startThread(std::uint32_t (&stack)[Words],
                 void* (*body)(void*)) {
    pthread_attr_t attributes;
    pthread_t      thread{};
    if(::pthread_attr_init(&attributes) != 0
       || ::pthread_attr_setstack(&attributes, stack, sizeof(stack)) != 0
       || ::pthread_attr_setdetachstate(&attributes, PTHREAD_CREATE_DETACHED) != 0
       || ::pthread_create(&thread, &attributes, body, nullptr) != 0)
    {
        std::fputs("dual: a core's thread did not start\n", stderr);
        std::_Exit(1);
    }
    (void)::pthread_attr_destroy(&attributes);
}

// SecondaryCore::start(): core 1's own list, the ready flag, its main.
void* core1Body(void* /* argument */) {
    Board::enterCore(1);
    Core1::ready.store(true, std::memory_order_release);
    core1Main();
}

// Core 0 from its Startup list on, as far as the list has a part in the wiring: the runtime, then core 1, last.
void* core0Body(void* /* argument */) {
    Board::enterCore(0);
    Runtime::StackProtector::runtimeInit();
    Runtime::Guard::runtimeInit();
    Core1::runtimeInit();
    (void)core0Main();
    return nullptr;
}
}   // namespace

// The one fatal path in the wiring, StackProtector's: the program ends, as the board resets.
void Kvasir::Panic::raiseAt(Cause cause,
                            std::uint32_t /* pc */,
                            std::uint32_t detail) {
    std::fprintf(stderr,
                 "dual: panic, cause %u, detail %u\n",
                 static_cast<unsigned>(cause),
                 detail);
    std::_Exit(1);
}

void Core1::runtimeInit() {
    for(auto& word : wiznetHostCore1Stack) { word = stackFill; }
    Board::beforeCore1();
    startThread(wiznetHostCore1Stack, core1Body);
    while(!running()) { (void)Clock::now(); }
}

void startCores() {
    startThread(wiznetHostCore0Stack, core0Body);
    Board::superviseCores();
}
