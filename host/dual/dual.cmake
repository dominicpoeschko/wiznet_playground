# The dual-core application (dual/Platform.hpp): src/main.cpp - core 1's network, core 0's watch loop - on two threads.
# What is between the cores is the firmware's own source; `main` gets another name, the process has its own. The two
# stacks lie between the linker script's symbols, as on the chip (dual/Cores.cpp).
#
# clang only: the ignore list is its own, and gcc puts the SDK's .noInit variables of a file into one group, which two
# files that include them in another order define twice.
#
# wiznet_host_dual_target(<target> <board directory> <uc_log directory> <sanitizer> <source>...)
if(NOT CMAKE_CXX_COMPILER_ID MATCHES "Clang")
    return()
endif()
find_package(Threads REQUIRED)
set_source_files_properties(${CMAKE_CURRENT_SOURCE_DIR}/../src/main.cpp PROPERTIES COMPILE_DEFINITIONS "main=core0Main")
function(wiznet_host_dual_target target board uc_log sanitizer)
    add_executable(${target} ${ARGN} dual/Cores.cpp dual/tsan_suppressions.cpp ../src/main.cpp)
    target_include_directories(
        ${target} PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/dual ${board} ${CMAKE_CURRENT_SOURCE_DIR}/shims ${uc_log}
                          ${CMAKE_CURRENT_SOURCE_DIR}/../src ${KVASIR_ROOT}/src)
    target_link_libraries(${target} PRIVATE kvasir::net slook::slook Threads::Threads)
    target_compile_definitions(${target} PRIVATE USE_DUAL_CORE=1 WIZNET_ADMIN_ALLOW="${WIZNET_ADMIN_ALLOW}"
                                                 WIZNET_ADMIN_TOKEN="${WIZNET_ADMIN_TOKEN}")
    kvasir_host_test_flags(${target})
    target_compile_options(${target} PRIVATE -O1 -D_GLIBCXX_ASSERTIONS
                                             -D_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_DEBUG)
    target_link_options(
        ${target}
        PRIVATE
        LINKER:--defsym=_LINKER_stack_start_=wiznetHostCore0Stack
        LINKER:--defsym=_LINKER_stack_end_=wiznetHostCore0Stack+$<TARGET_PROPERTY:${target},CORE0_STACK_BYTES>
        LINKER:--defsym=_LINKER_stack1_start_=wiznetHostCore1Stack
        LINKER:--defsym=_LINKER_stack1_end_=wiznetHostCore1Stack+$<TARGET_PROPERTY:${target},CORE1_STACK_BYTES>)
    target_compile_options(${target}
                           PRIVATE -fsanitize-ignorelist=${CMAKE_CURRENT_SOURCE_DIR}/dual/sanitizer_ignorelist.txt)
    if(sanitizer STREQUAL "thread")
        target_compile_options(${target} PRIVATE -fno-sanitize=address -fsanitize=thread)
        target_link_options(${target} PRIVATE -fno-sanitize=address -fsanitize=thread)
    else()
        # a frame lies on the thread's stack, where its paint is read
        target_compile_options(${target} PRIVATE -fsanitize-address-use-after-return=never)
    endif()
endfunction()

# The wiring between the cores in a time of its own, once per sanitizer: tests/dual_core_test.cpp.
wiznet_host_dual_target(dual_core_test ${CMAKE_CURRENT_SOURCE_DIR}/tests/dual_core
                        ${CMAKE_CURRENT_SOURCE_DIR}/tests/dual_core address tests/dual_core_test.cpp)
wiznet_host_dual_target(dual_core_test_tsan ${CMAKE_CURRENT_SOURCE_DIR}/tests/dual_core
                        ${CMAKE_CURRENT_SOURCE_DIR}/tests/dual_core thread tests/dual_core_test.cpp)
set_target_properties(dual_core_test dual_core_test_tsan PROPERTIES CORE0_STACK_BYTES 524288 CORE1_STACK_BYTES 786432)

# The same as a process that serves a network in real time, under ThreadSanitizer: scripts/hostcheck.sh --dual, which
# asks for it by name; a plain build leaves it out.
wiznet_host_dual_target(wiznet_host_dual ${CMAKE_CURRENT_SOURCE_DIR}/dual/process ${KVASIR_DEVICES_ROOT}/test/net/shims
                        thread main.cpp)
set_target_properties(
    wiznet_host_dual
    PROPERTIES EXCLUDE_FROM_ALL ON
               CORE0_STACK_BYTES 1048576
               CORE1_STACK_BYTES 2097152)
