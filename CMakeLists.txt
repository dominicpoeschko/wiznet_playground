cmake_minimum_required(VERSION 3.28)

# Kvasir_SDK: KVASIR_ROOT (variable or environment), else the checkout next to this repository, else fetched; the chip
# package and kvasir_devices (which carries the network stack, Kvasir::Net, and its link drivers) the same way
# (kvasir_locate: Kvasir_SDK cmake/kvasir_locate.cmake)
if(NOT KVASIR_ROOT AND DEFINED ENV{KVASIR_ROOT})
    set(KVASIR_ROOT "$ENV{KVASIR_ROOT}")
endif()
if(NOT KVASIR_ROOT AND EXISTS "${CMAKE_CURRENT_LIST_DIR}/../Kvasir_SDK/cmake/kvasir_locate.cmake")
    get_filename_component(KVASIR_ROOT "${CMAKE_CURRENT_LIST_DIR}/../Kvasir_SDK" ABSOLUTE)
elseif(NOT KVASIR_ROOT)
    include(FetchContent)
    FetchContent_Declare(
        kvasir_sdk
        GIT_REPOSITORY https://github.com/kvasir-io/Kvasir_SDK.git
        GIT_TAG master
        GIT_SHALLOW TRUE
        GIT_SUBMODULES "" SOURCE_SUBDIR fetch-only)
    FetchContent_MakeAvailable(kvasir_sdk)
    set(KVASIR_ROOT "${kvasir_sdk_SOURCE_DIR}")
endif()
include("${KVASIR_ROOT}/cmake/kvasir_locate.cmake")
kvasir_locate(USE_ENVIRONMENT SDK_SUBMODULES ALL CHIP chip_rp2350 DEVICES)

include(${KVASIR_ROOT}/cmake/kvasir.cmake)

project(
    "rp2350_template"
    VERSION 0.1.0
    DESCRIPTION "RP2350 firmware template using Kvasir SDK")

include(${KVASIR_ROOT}/cmake/util.cmake)

# Which probe each BOARD is on. This tree builds the images of four boards, each on a probe of its own: the radio
# (wifi_), the T1S board (t1s_), the CH390 board (ch390_) and the W5500 board (the wired images and the dual_ ones). A
# J-Link is named per call (--jlink of devcycle.sh / devcheck.sh, over the tree's JLINK_PROBE cache entry); a Kvasir
# debug probe is named per board, here. The SDK's tree-wide KVASIR_DEBUG_PROBE is refused: it would write every image to
# the one board on that probe. Forms: usb, usb:<serial, 8 hex digits>, net, net:<name or serial>,
# host:<address>[:<port>]; empty: the board is on a J-Link. `just set-probe usb:<serial> t1s`, back with `jlink`.
# usb_tty_ is no board's image (it runs on any): it stays on the tree's J-Link.
set(probes_named "")
foreach(board wifi t1s ch390 w5500)
    string(TOUPPER WIZNET_${board}_DEBUG_PROBE entry)
    set(${entry}
        ""
        CACHE STRING "The ${board} board on this Kvasir debug probe; empty: on a J-Link")
    # as keywords of kvasir_executable_variants: an image's own probe goes before the tree's J-Link
    set(${board}_probe "")
    if(${entry})
        if(${entry} IN_LIST probes_named)
            message(
                FATAL_ERROR
                    "${entry}=${${entry}} names another board's probe too: one probe holds one board, and "
                    "the other's image would go to it. The one that left it first: `just set-probe jlink <board>`")
        endif()
        list(APPEND probes_named "${${entry}}")
        set(${board}_probe KVASIR_DEBUG_PROBE "${${entry}}")
    endif()
endforeach()
if(KVASIR_DEBUG_PROBE)
    message(
        FATAL_ERROR
            "KVASIR_DEBUG_PROBE=${KVASIR_DEBUG_PROBE} would put every image of this tree on one probe, and "
            "the tree holds the images of four boards. Name the board, with -DKVASIR_DEBUG_PROBE= : "
            "`just set-probe ${KVASIR_DEBUG_PROBE} <wifi|t1s|ch390|w5500>`")
endif()

# kvasir_devices: the small drivers and the network stack with its link drivers (Kvasir::Net, kvasir/Net/; the W5500,
# the CYW43439 radio, the LAN8650 MAC-PHY, the CH390), header-only.
add_subdirectory(${KVASIR_DEVICES_ROOT} ${CMAKE_BINARY_DIR}/kvasir_devices_build)

# slook: multicast service discovery (header-only), slook::kvasir_net its adapter onto Kvasir::Net. SLOOK_ROOT (variable
# or environment), else the checkout next to this repository, else fetched.
#
# It must come AFTER util.cmake above, which adds uc_log and with it aglio: slook takes the aglio the project has and
# fetches one only when there is none.
if(NOT SLOOK_ROOT AND DEFINED ENV{SLOOK_ROOT})
    set(SLOOK_ROOT $ENV{SLOOK_ROOT})
endif()
if(NOT SLOOK_ROOT AND IS_DIRECTORY "${CMAKE_CURRENT_LIST_DIR}/../slook")
    get_filename_component(SLOOK_ROOT "${CMAKE_CURRENT_LIST_DIR}/../slook" ABSOLUTE)
elseif(NOT SLOOK_ROOT)
    include(FetchContent)
    FetchContent_Declare(
        slook
        GIT_REPOSITORY https://github.com/dominicpoeschko/slook.git
        GIT_TAG master
        GIT_SHALLOW TRUE
        SOURCE_SUBDIR fetch-only)
    FetchContent_MakeAvailable(slook)
    set(SLOOK_ROOT "${slook_SOURCE_DIR}")
endif()

message(STATUS "slook: SLOOK_ROOT=${SLOOK_ROOT}")
add_subdirectory(${SLOOK_ROOT} ${CMAKE_BINARY_DIR}/slook_build)

# MIN_STACK_SIZE is a TRIPWIRE, not an allocation. The SDK links in two stages: it measures the real sections, then
# hands the stack ALL remaining RAM - which on this image is ~246 KiB. So the stack is not a 246 KiB reservation to be
# reclaimed; it is the leftover, and growing .bss simply shrinks it. What MIN_STACK_SIZE does is fail the LINK if that
# leftover ever falls below this figure.
#
# The default is 4k. Measured peak stack on hardware (2026-08-05, painted stack, see src/StackUsage.hpp) is 16824 B on
# wifi_release_log and 17224 B on wifi_sanitize, both plateauing during boot and never moving again through 22/22
# throughput + 24/24 robustness + 9/9 IPv6 + a full AP/STA cycle. So the default floor was FOUR TIMES SMALLER than
# actual usage: buffers could have grown until the stack no longer fit, the link would still have succeeded, and the
# failure would have arrived at runtime as a corrupted neighbour of .bss. The floor keeps ~1.9x over measurement and
# turns that into a build error.
#
# Measured again on 2026-11-24 (sanitize, the telemetry's "stack: N of M bytes ever used" over a full devcheck battery,
# docs/TODO.md 000020; the post-link's static bound, build/<target>_stack.txt, beside it): wired 20928 B (bound 23156),
# ch390 20472 (23092), t1s 20560 (23180), wifi 29824 (32060), dual core 1 20456 (22792), dual core 0 688 (2480). The
# peak is netMain's own frame - every service is a local of it (16 KiB wired, 25 KiB with the radio's portal, captive
# DNS and AP services) - so it is reached at boot, and release_log's bound is within 0.5 KiB of sanitize's. 32k had
# become 1.07x on the radio image: 40k for the three wired backends, 56k for the radio, each ~1.9x. Re-measure before
# lowering one. HOT_FUNCS ram: net's per-frame code ([[NET_HOT]]: the W5500 driver, frame receive, TCP/IP send, ~29 KiB)
# is copied to SRAM at boot. From flash it did not fit the 16 KiB XIP cache: release_log upload 24.5 -> 35.9 Mbit/s,
# download 22.0 -> 33.5, echo 12.3 -> 19.0, small frames 11.6k -> 22.9k/s (docs/TODO.md 000018). The dual, t1s and wifi
# images use it too (measured at each); usb_tty carries no network stack. main.cpp's netMain is KVASIR_HOT_FUNC as well,
# another 25-33 KiB per image: TCP +3.5-4 % here, +6.5-7 % in the dual image (see there).
kvasir_executable_variants(
    ""
    SOURCES
    src/main.cpp
    LIBRARIES
    kvasir::devices
    slook::kvasir_net
    MIN_STACK_SIZE
    40k
    OPTIMIZATION
    size
    HOT_FUNCS
    ram
    WARM_FUNCS
    ram
    ${w5500_probe})

# The radio's firmware images (kvasir::cyw43_firmware, linked by the wifi images below): fetched from the cyw43-driver
# at a pinned tag (kvasir_devices cmake/cyw43_firmware.cmake), under its licence - Raspberry Pi devices only, the notice
# kept (kvasir_devices docs/Net/NOTICE.md).
kvasir_cyw43_firmware()

# Pico 2 W variant: CYW43439 WLAN (self-written driver, kvasir_devices kvasir/Net/drivers/Cyw43) instead of the W5500.
# Same application, same software TCP/IP stack. WiFi credentials are provided programmatically via eth.connect() in the
# application code. HOT_FUNCS ram (as the wired image, see there; here also the CYW43 driver's gSPI path and net's
# endian helpers, ~30 KiB): measured 2026-11-05, release_log, the board a station on the PC's own access point, 2 rounds
# of 2 x 10 s: upload 26.6 -> 30.6 Mbit/s, download 26.1 -> 28.6, echo 13.9 -> 15.1, UDP download unchanged (31.7, the
# radio's); idle loop passes +35 %. As the access point itself the radio limits it: no change measured, either way.
kvasir_executable_variants(
    "wifi"
    SOURCES
    src/main.cpp
    LIBRARIES
    kvasir::devices
    slook::kvasir_net
    kvasir::cyw43_firmware
    MIN_STACK_SIZE
    56k
    OPTIMIZATION
    size
    HOT_FUNCS
    ram
    WARM_FUNCS
    ram
    ${wifi_probe})

foreach(t wifi_debug wifi_release wifi_release_log wifi_sanitize)
    target_compile_definitions(${t} PRIVATE USE_CYW43=1)
endforeach()

# 10BASE-T1S variant: Microchip LAN8650 MAC-PHY (self-written OPEN Alliance TC6 driver, kvasir_devices
# kvasir/Net/drivers/Tc6) on the same SPI0 wiring as the W5500. Same application, same software TCP/IP stack.
#
# Verified on hardware 2026-08-26: a LAN8651 on a Pico 2 W (GPIO2-7) reaches `tc6: ready (revision 2)`. Not yet verified
# on a segment - no peer has been attached, and PLCA has never been enabled. HOT_FUNCS ram (as the wired image, see
# there; here also the TC6 driver's chunk path, ~27 KiB): measured 2026-11-05, release_log: the segment's 10 Mbit/s is
# the limit (upload 9.25 -> 9.36, download 8.53 -> 8.78, echo unchanged), but idle loop passes +55 % (7112 -> 11022 per
# 500 ms): the CPU headroom and the latency are what it buys here.
kvasir_executable_variants(
    "t1s"
    SOURCES
    src/main.cpp
    LIBRARIES
    kvasir::devices
    slook::kvasir_net
    MIN_STACK_SIZE
    40k
    OPTIMIZATION
    size
    HOT_FUNCS
    ram
    WARM_FUNCS
    ram
    ${t1s_probe})

foreach(t t1s_debug t1s_release t1s_release_log t1s_sanitize)
    target_compile_definitions(${t} PRIVATE USE_LAN8650=1)
endforeach()

# 10/100 Ethernet variant on a WCH CH390 (kvasir_devices kvasir/Net/drivers/Ch390, an Olimex UEXT-CH390 module =
# CH390D): the same application and software TCP/IP stack on a second wired controller, on SPI0 (GPIO16-19) of the Pico
# 2 W that also carries the LAN8651 - see src/HWConfig.hpp. HOT_FUNCS ram as the other wired images.
kvasir_executable_variants(
    "ch390"
    SOURCES
    src/main.cpp
    LIBRARIES
    kvasir::devices
    slook::kvasir_net
    MIN_STACK_SIZE
    40k
    OPTIMIZATION
    size
    HOT_FUNCS
    ram
    WARM_FUNCS
    ram
    ${ch390_probe})

foreach(t ch390_debug ch390_release ch390_release_log ch390_sanitize)
    target_compile_definitions(${t} PRIVATE USE_CH390=1)
endforeach()

# The CH390 runs on a PIO SPI master at clk_sys / 5 = 50 MHz (src/HWConfig.hpp, Ch390PioSpiConfig; chip_rp_common
# PioSpiQueued.hpp), the PL022 (SPI0, 31.25 MHz) is the option. Since 2026-12-20 (dominic): its round trip measured
# 12..24 ns, the sanitize battery clean, +32..36 % over the PL022 at every padding (BOARD_RUNS.md, round eight).
option(WIZNET_CH390_PL022_SPI
       "The ch390_ images drive the CH390 from SPI0 (PL022, 31.25 MHz) instead of the PIO master" OFF)
if(NOT WIZNET_CH390_PL022_SPI)
    foreach(t ch390_debug ch390_release ch390_release_log ch390_sanitize)
        target_compile_definitions(${t} PRIVATE USE_CH390_PIO_SPI=1)
    endforeach()
endif()

# Dual-core wired variant: the same W5500 application with the driver, the TCP/IP stack and every network service on
# core 1, and core 0 keeping the board side (ADC sampling, the log, a heartbeat watch on core 1). The first use of the
# SDK's multicore support outside the display demo it was built on. CORE1_STACK_SIZE is the opt-in: it sizes core 1's
# stack (.stack1) and defines KVASIR_MULTICORE, which switches the atomic shim and Atomic::Queue to their cross-core
# forms. 48k: the whole network loop runs there; Core1::stackHighWater() (the `core1 alive` log line) read 20456 B at
# most over a dual_sanitize battery (2026-11-24; static bound 22792 B) and 40k was set; on 2026-12-21 dual_sanitize's
# limits suite read 31120 of 40960 B used (24.0 % free, the rule wants 25 %), so it is 48k again (dominic). An
# allocation, unlike MIN_STACK_SIZE.
#
# MIN_STACK_SIZE is core 0's tripwire and is small here on purpose: core 0 runs no service in this variant. HOT_FUNCS
# ram (as the wired image, see there; ~28 KiB): measured 2026-11-05, release_log: upload 28.2 -> 37.6 Mbit/s, download
# 25.9 -> 34.8, echo 14.1 -> 19.2, UDP download 39.1 -> 41.5.
kvasir_executable_variants(
    "dual"
    SOURCES
    src/main.cpp
    LIBRARIES
    kvasir::devices
    slook::kvasir_net
    MIN_STACK_SIZE
    16k
    CORE1_STACK_SIZE
    48k
    OPTIMIZATION
    size
    HOT_FUNCS
    ram
    WARM_FUNCS
    ram
    ${w5500_probe})

foreach(t dual_debug dual_release dual_release_log dual_sanitize)
    target_compile_definitions(${t} PRIVATE USE_DUAL_CORE=1)
endforeach()

# The network loop runs from RAM whole: netMain is KVASIR_HOT_FUNC (HOT_FUNCS ram above), and a pass of it the inliner
# leaves out of line is a function of its own in flash, with no warning - the services pass, HostServices::service, ran
# so in every release_log image (9 KiB) until it was pinned. scripts/check_hot_loop.py reads each image that ships
# (release, release_log) after its link and fails the build if a pass of the loop is in flash. clang only: with gcc
# KVASIR_HOT_FUNC is empty and nothing runs from RAM.
if(CMAKE_CXX_COMPILER_ID STREQUAL "Clang")
    foreach(image "" wifi_ t1s_ ch390_ dual_)
        foreach(variant release release_log)
            add_custom_command(
                TARGET ${image}${variant}
                POST_BUILD
                COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/scripts/check_hot_loop.py --objdump
                        ${llvm-objdump} $<TARGET_FILE:${image}${variant}>
                COMMENT "${image}${variant}: the network loop runs from RAM whole (scripts/check_hot_loop.py)"
                VERBATIM)
        endforeach()
    endforeach()
endif()

# USB CDC-ACM exerciser: src/usb_tty_main.cpp, scripts/usb_tty_test.py. Carries no network stack on purpose - see the
# header of the source. Its own MIN_STACK_SIZE: nothing here goes deep. kvasir::devices is where the USB device lives
# (kvasir/Devices/USB); the chip package only has the controller's backend.
kvasir_executable_variants(
    "usb_tty"
    SOURCES
    src/usb_tty_main.cpp
    MIN_STACK_SIZE
    8k
    OPTIMIZATION
    size
    LIBRARIES
    kvasir::devices)

# Who may use the admin port (8083; src/AdminAccess.hpp, kvasir_devices docs/Net/LineCommandServer.md "Who may ask").
# Cache variables, never a header: -DWIZNET_ADMIN_ALLOW=... -DWIZNET_ADMIN_TOKEN=... at configure time.
#
# WIZNET_ADMIN_ALLOW: the prefixes admitted besides link-local (fe80::/10, 169.254/16), comma separated; a source
# outside them is reset unread. The default is this bench's networks: the lab subnets of scripts/wired_lab.sh and
# t1s_lab.sh (W5500 10.42, T1S 10.43 with t1s_two_node.sh's 10.43.9, the radio's access point 10.44, CH390 10.45), the
# board's own access point (main.cpp kApConfig) and the ULAs the suites use (fd42, fd45, fd51, fd6b).
#
# WIZNET_ADMIN_TOKEN: the first line a client must send (scripts/devlib.py sends $WIZNET_ADMIN_TOKEN); empty: none is
# asked. A shared secret in clear text on the wire and in the image, not encryption.
set(WIZNET_ADMIN_ALLOW
    "10.42.0.0/16,10.43.0.0/16,10.44.0.0/16,10.45.0.0/16,192.168.42.0/24,fd00::/8"
    CACHE STRING "Prefixes the admin port admits besides link-local, comma separated")
set(WIZNET_ADMIN_TOKEN
    ""
    CACHE STRING "The admin port's token, the first line a client sends (empty: none)")

# WIZNET_IRQ_LOAD: the admin command `irqload` (src/services/IrqLoadCommand.hpp): interrupts of a length, period and
# priority asked for, or an XIP cache evicted at a rate, for a bounded time, and the network loop's worst turn under
# them. A bench lever for scripts/net_irqload.py, docs/IRQ_LOAD.md - off: whoever reaches the port could stop the device
# with it, and an image without the option holds nothing of it.
option(WIZNET_IRQ_LOAD "The network images carry the admin command irqload (a bench lever)" OFF)

# The radio's networks are no build setting: they are stored on the board at run time (`wifi` on the admin port,
# src/services/WifiSettings.hpp; scripts/wifi_settings.py), so no credential is in the source, the build tree or an
# image (CLAUDE.md: "Secrets never live in a config struct or a build flag").

# src/ on the include path, so the application's own components address each other the same way from anywhere: `#include
# "services/UdpEchoService.hpp"` reads the same in main.cpp and in a sibling component, instead of one of them having to
# say "../".
foreach(
    t
    debug
    release
    release_log
    sanitize
    wifi_debug
    wifi_release
    wifi_release_log
    wifi_sanitize
    t1s_debug
    t1s_release
    t1s_release_log
    t1s_sanitize
    ch390_debug
    ch390_release
    ch390_release_log
    ch390_sanitize
    dual_debug
    dual_release
    dual_release_log
    dual_sanitize
    usb_tty_debug
    usb_tty_release
    usb_tty_release_log
    usb_tty_sanitize)
    # src/rp2350: this build's <Platform.hpp> (what src/NetMain.hpp stands on) and the headers only the board has. The
    # Linux build of the application (host/) has its own directory in that place.
    target_include_directories(${t} PRIVATE ${CMAKE_CURRENT_LIST_DIR}/src ${CMAKE_CURRENT_LIST_DIR}/src/rp2350)
    target_compile_definitions(${t} PRIVATE "WIZNET_ADMIN_ALLOW=\"${WIZNET_ADMIN_ALLOW}\""
                                            "WIZNET_ADMIN_TOKEN=\"${WIZNET_ADMIN_TOKEN}\"")
    if(WIZNET_IRQ_LOAD AND NOT t MATCHES "^usb_tty_")
        target_compile_definitions(${t} PRIVATE WIZNET_IRQ_LOAD=1)
    endif()
endforeach()
