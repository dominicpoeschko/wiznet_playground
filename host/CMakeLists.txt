# The firmware's application as a Linux process: src/NetMain.hpp - the Node, every service, the admin commands - on
# kvasir_devices' link over a file descriptor instead of a chip. The device suites then run against a program
# (scripts/hostcheck.sh), with ASan and UBSan, and need no board.
#
# cmake -S host -B build/host -G Ninja && cmake --build build/host
#
# A project of its own: no chip, no cross compiler, no SDK build. What it takes from outside this repository is found as
# the sibling checkout, else fetched - a lone checkout builds:
#
# * kvasir_devices: the stack (kvasir::net) and its stand-in for uc_log on a host (test/net/shims);
# * slook, with aglio and glaze behind it: the discovery service;
# * Kvasir_SDK: headers only (attributes.hpp, Util/Static*.hpp, which slook's adapter uses).
cmake_minimum_required(VERSION 3.28)

project(wiznet_host LANGUAGES CXX)

include(FetchContent)

# <variable> = the checkout of <sibling>: the variable when it is set, the directory beside this repository when there
# is one, else a shallow clone.
function(wiznet_host_locate variable sibling repository)
    if(${variable})
        return()
    endif()
    get_filename_component(beside "${CMAKE_CURRENT_LIST_DIR}/../../${sibling}" ABSOLUTE)
    if(IS_DIRECTORY "${beside}")
        set(${variable}
            "${beside}"
            PARENT_SCOPE)
        return()
    endif()
    string(TOLOWER "${sibling}" name)
    FetchContent_Declare(
        ${name}
        GIT_REPOSITORY ${repository}
        GIT_TAG master
        GIT_SHALLOW TRUE
        GIT_SUBMODULES "" SOURCE_SUBDIR fetch-only)
    FetchContent_MakeAvailable(${name})
    set(${variable}
        "${${name}_SOURCE_DIR}"
        PARENT_SCOPE)
endfunction()

wiznet_host_locate(KVASIR_ROOT Kvasir_SDK https://github.com/kvasir-io/Kvasir_SDK.git)
wiznet_host_locate(KVASIR_DEVICES_ROOT kvasir_devices https://github.com/kvasir-io/kvasir_devices.git)
wiznet_host_locate(SLOOK_ROOT slook https://github.com/dominicpoeschko/slook.git)

# kvasir_devices asks for the SDK's header targets by KVASIR_ROOT; slook brings aglio.
add_subdirectory(${KVASIR_DEVICES_ROOT} ${CMAKE_BINARY_DIR}/kvasir_devices_build EXCLUDE_FROM_ALL)
add_subdirectory(${SLOOK_ROOT} ${CMAKE_BINARY_DIR}/slook_build EXCLUDE_FROM_ALL)

# Who may ask the admin port, and with which token: the build's, as in the firmware. The default admits the
# documentation prefixes the test namespace uses (kvasir_devices test/net_live/net_ns.py) and asks for no token.
set(WIZNET_ADMIN_ALLOW
    "192.0.2.0/24,2001:db8::/32"
    CACHE STRING "prefixes that may open the admin port")
set(WIZNET_ADMIN_TOKEN
    ""
    CACHE STRING "the admin port's token (empty: none)")

add_executable(wiznet_host main.cpp)
# This directory: <Platform.hpp> of this build (what src/NetMain.hpp stands on). shims: the stack report, the boot ROM's
# reboot and the version header as a process has them - the board's are in src/rp2350 and in its SDK, and neither is on
# this path.
target_include_directories(
    wiznet_host PRIVATE ${CMAKE_CURRENT_LIST_DIR}/shims ${KVASIR_DEVICES_ROOT}/test/net/shims ${CMAKE_CURRENT_LIST_DIR}
                        ${CMAKE_CURRENT_LIST_DIR}/../src ${KVASIR_ROOT}/src)
target_link_libraries(wiznet_host PRIVATE kvasir::net slook::slook)
target_compile_definitions(wiznet_host PRIVATE WIZNET_ADMIN_ALLOW="${WIZNET_ADMIN_ALLOW}"
                                               WIZNET_ADMIN_TOKEN="${WIZNET_ADMIN_TOKEN}")
# `irqload` (src/services/IrqLoadCommand.hpp), an option of the firmware's build, is always in this program: it is no
# device's image, and here the command and scripts/net_irqload.py are tested without a board.
target_compile_definitions(wiznet_host PRIVATE WIZNET_IRQ_LOAD=1)
# The firmware's warning list and language settings (no exceptions, no RTTI), and on clang ASan and UBSan that stop at
# the first report: a run of the suites against it is a sanitizer run, and a report fails the suite. The standard
# library's bounds checks with it, as in kvasir_devices' own Linux node.
include(${KVASIR_ROOT}/cmake/kvasir_warnings.cmake)
kvasir_host_test_flags(wiznet_host)
target_compile_options(wiznet_host PRIVATE -O1 -D_GLIBCXX_ASSERTIONS
                                           -D_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_DEBUG)
# The dual-core application on two threads: the test of its wiring, and as a program.
include(${CMAKE_CURRENT_LIST_DIR}/dual/dual.cmake)

# scripts/hostcheck.sh gives the program a network with kvasir_devices' net_ns.py: where that is, for the script.
file(WRITE ${CMAKE_BINARY_DIR}/net_ns.path "${KVASIR_DEVICES_ROOT}/test/net_live/net_ns.py\n")

# `irqload`'s bounds, schedule and bookkeeping (src/services/IrqLoad.hpp, IrqLoadCommand.hpp) on a made-up clock.
add_executable(irq_load_test tests/irq_load_test.cpp)
target_include_directories(irq_load_test PRIVATE ${KVASIR_DEVICES_ROOT}/test/net/shims ${CMAKE_CURRENT_LIST_DIR}/../src
                                                 ${KVASIR_ROOT}/src)
target_link_libraries(irq_load_test PRIVATE kvasir::net)
kvasir_host_test_flags(irq_load_test)
target_compile_options(irq_load_test PRIVATE -O1 -D_GLIBCXX_ASSERTIONS
                                             -D_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_DEBUG)

# When the addresses are reported and the groups joined (src/services/AddressWatch.hpp), on a made-up clock.
add_executable(address_watch_test tests/address_watch_test.cpp)
target_include_directories(address_watch_test PRIVATE ${KVASIR_DEVICES_ROOT}/test/net/shims
                                                      ${CMAKE_CURRENT_LIST_DIR}/../src ${KVASIR_ROOT}/src)
target_link_libraries(address_watch_test PRIVATE kvasir::net)
kvasir_host_test_flags(address_watch_test)
target_compile_options(address_watch_test PRIVATE -O1 -D_GLIBCXX_ASSERTIONS
                                                  -D_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_DEBUG)

# The radio's stored networks (src/services/WifiSettings.hpp) in CellStore on a flash in RAM, and the cell
# scripts/wifi_settings.py writes: `wifi_settings_test <region.bin>`, run by scripts/hostcheck.sh. The same flags as the
# program: the firmware's warnings, ASan and UBSan.
add_executable(wifi_settings_test tests/wifi_settings_test.cpp)
target_include_directories(wifi_settings_test PRIVATE ${KVASIR_DEVICES_ROOT}/test/net/shims
                                                      ${CMAKE_CURRENT_LIST_DIR}/../src ${KVASIR_ROOT}/src)
target_link_libraries(wifi_settings_test PRIVATE kvasir::net)
kvasir_host_test_flags(wifi_settings_test)
target_compile_options(wifi_settings_test PRIVATE -O1 -D_GLIBCXX_ASSERTIONS
                                                  -D_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_DEBUG)

# The start of the radio image with stored networks: src/NetMain.hpp itself on the radio's driver, with kvasir_devices'
# model of the chip (test/net/Cyw43Harness.hpp), a flash in RAM and a clock the test moves (tests/wifi_start is this
# build's <Platform.hpp>). The chip's firmware images are fetched, as for the radio image.
kvasir_cyw43_firmware()
add_executable(wifi_start_test tests/wifi_start_test.cpp)
target_include_directories(
    wifi_start_test PRIVATE ${CMAKE_CURRENT_LIST_DIR}/tests/wifi_start ${KVASIR_DEVICES_ROOT}/test/net/shims
                            ${KVASIR_DEVICES_ROOT}/test/net ${CMAKE_CURRENT_LIST_DIR}/../src ${KVASIR_ROOT}/src)
target_link_libraries(wifi_start_test PRIVATE kvasir::net kvasir::cyw43_firmware slook::slook)
target_compile_definitions(
    wifi_start_test PRIVATE USE_CYW43 WIZNET_ADMIN_ALLOW="192.0.2.0/24,198.51.100.0/24,192.168.42.0/24"
                            WIZNET_ADMIN_TOKEN="")
kvasir_host_test_flags(wifi_start_test)
target_compile_options(wifi_start_test PRIVATE -O1 -D_GLIBCXX_ASSERTIONS
                                               -D_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_DEBUG)
