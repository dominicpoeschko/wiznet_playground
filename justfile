# Test and build entry points for wiznet_playground.
#
#   just                 # this list, with examples
#   just check           # host checks - no board needed
#   just wifi            # full cycle on the radio board
#
# Every recipe here is a thin wrapper around scripts/. Nothing open-codes a
# flash: the device recipes all go through devcheck.sh, which proves the
# running image is the one just built by matching `status`'s build field
# against the freshly linked .elf. A green result that came from a stale image
# is the failure this project has had most, so there is deliberately no
# shortcut past it. See CLAUDE.md and docs/WORKFLOW.md §3.
#
# The build tree is configured on demand: every recipe that needs build/ depends
# on `configure`, which is a no-op once the tree exists and wipes it first if the
# checkout has moved. Sibling checkouts are resolved relative to this repository
# and can be pointed anywhere - `just chip_root=/path build` or $CHIP_ROOT.
#
# `just` itself: `sudo pacman -S just` (or `cargo install just`).

# ---------------------------------------------------------------------------
# Board addresses. Override any of these on the command line:
#
#   just wifi_ip=192.168.1.50 suites-wifi
#
# The T1S board is found by its compiled-in MAC instead - see `t1s-ip`.
# ---------------------------------------------------------------------------

# Assignments are evaluated when a recipe uses them: the compiler/library mapping (fw.py config) starts python only
# for a recipe that needs a tree, never for a root recipe that merely loads this module.
set lazy := true

# source_directory()/source_file(), not justfile_directory()/justfile(): those
# name the ROOT justfile when this one is loaded as a module from ../justfile.
root := source_directory()
self := source_file()
tree := parent_directory(root)
# The ARM compiler: clang (the default) or gcc. `just compiler=gcc build-all` here, or KVASIR_COMPILER=gcc in the
# environment (the work tree's `just compiler=gcc build` sets it for every module). A gcc build has trees of its
# own - the clang tree's name with _gcc - so both stay configured side by side.
compiler := env('KVASIR_COMPILER', 'clang')
# The C and C++ libraries: llvm (libc++ + llvm-libc, clang's default) or newlib (libstdc++ + newlib, gcc's default).
# `just libs=newlib build-all` here, or KVASIR_LIBS in the environment (the work tree's `just libs=newlib build`).
# The compiler's own default keeps the tree name above; the other one adds _newlib (clang) or _llvm (gcc): build,
# build_newlib, build_gcc, build_gcc_llvm.
libs := env('KVASIR_LIBS', if compiler == "gcc" { "newlib" } else { "llvm" })
compiler_suffix := shell('python3 -B "$1" config --compiler "$2" --libs "$3" suffix', fw, compiler, libs)
compiler_flag := shell('python3 -B "$1" config --compiler "$2" --libs "$3" cmake-flags', fw, compiler, libs)
build_dir := env('BUILD_DIR', root / 'build' + compiler_suffix)
# No -j on the cmake --build lines: ninja picks its own parallelism (cpus + 2)
# and, under the work tree's `just build`, draws from GNU make's shared job
# pool instead - an explicit -j would opt it out of that pool.

kvasir_root := env('KVASIR_ROOT', tree / 'Kvasir_SDK')
# The shared guard and build-all filter (Kvasir_SDK/tools/fw.py), from the SDK this tree builds with
fw := kvasir_root / "tools" / "fw.py"
chip_root := env('CHIP_ROOT', tree / 'chip_rp2350')
devices_root := env('KVASIR_DEVICES_ROOT', tree / 'kvasir_devices')
slook_root := env('SLOOK_ROOT', tree / 'slook')

# Which J-Link on USB: a serial number or a nickname. No default on purpose: a J-Link on this bench may hold a debug
# probe's own board, and a plain `just flash` must not overwrite it. With two probes on the bus an empty value makes
# JLinkExe fail and the printer refuse to start: name one (`just probe=<name> wired`: for the call, and kept by a tree
# that is configured with it), or put the board on a Kvasir probe (below).
probe := ""
jlink := if probe == "" { "" } else { "--jlink '" + probe + "'" }

# A board on a Kvasir debug probe instead of a J-Link: PER BOARD (wifi, t1s, ch390, w5500), named in the tree's cache
# (CMakeLists.txt: WIZNET_<BOARD>_DEBUG_PROBE) and changed with `just set-probe`. The tree's entries as -D arguments,
# read before the call's first recipe runs (just evaluates assignments first): `clean` takes the cache, and the
# configure behind it puts each board on the same probe.
tree_probes := shell('sed -n "s/^\(WIZNET_[A-Z0-9]*_DEBUG_PROBE\):[A-Z]*=\(..*\)/-D\1=\2/p" "$1/CMakeCache.txt" 2>/dev/null | paste -sd" " || true', build_dir)

# All twenty-four targets CMake generates (CMakeLists.txt, the include-path loop at its end lists them).
targets := "debug release release_log sanitize \
            wifi_debug wifi_release wifi_release_log wifi_sanitize \
            t1s_debug t1s_release t1s_release_log t1s_sanitize \
            ch390_debug ch390_release ch390_release_log ch390_sanitize \
            dual_debug dual_release dual_release_log dual_sanitize \
            usb_tty_debug usb_tty_release usb_tty_release_log usb_tty_sanitize"

wired_ip := "10.42.0.65"
wifi_ip := "192.168.1.186"

# The board the query recipes below (status, health, metrics, soak) talk to.
# It is a variable rather than a recipe argument on purpose: a defaulted
# positional would swallow the first flag, so `just metrics --nonzero` would
# silently drop the address. Point it somewhere else with:
#
#   just host=10.42.0.65 metrics --nonzero
host := wifi_ip

# The radio board usually lives on the home LAN rather than the isolated test
# network, and the DHCP and SLAAC suites only mean anything on the isolated one
# (they need this host to be the DHCP server). Run them anyway with:
#
#   just wifi_skip= wifi
wifi_skip := "dhcp,slaac"

# The radio's networks (mode 600, scripts/wifi_settings.py): `wifi` and `suites-wifi` give the board the file's
# networks and the ap / dhcp-client suites its access point - only when the file is there. Another file:
#
#   just wifi_credentials=/path/to/file wifi
wifi_credentials := home_directory() / ".config/kvasir/wiznet_wifi.conf"
wifi_credentials_arg := if path_exists(wifi_credentials) == "true" {
    "--wifi-credentials " + quote(wifi_credentials)
} else {
    ""
}

# This list, with examples. `just` on its own.
default:
    @just --list --unsorted
    @echo ""
    @echo "EXAMPLES"
    @echo "  just check                       host checks only - no board, ~1 min"
    @echo "  just wifi                        full cycle on the radio board"
    @echo "  just quick wifi_release_log      build, flash, prove, one fast pass"
    @echo "  just only wifi_release_log portal    ... just the portal suite"
    @echo "  just suites-wifi                 rerun every suite, no reflash"
    @echo "  just suite portal {{ wifi_ip }}      one suite against one board"
    @echo "  just metrics --nonzero           counters that moved off zero"
    @echo "  just host={{ wired_ip }} metrics     ... on a different board"
    @echo "  just build-all                   all twenty-four targets, warning-free"
    @echo "  just configure                   (re)configure build/ - implied by the above"
    @echo ""
    @echo "SUITES  t1s services portal switch ap dhcp-client test limits"
    @echo "        robustness ipv6 scenarios irqload faults dhcp slaac raw"
    @echo ""
    @echo "Boards  wired (W5500) {{ wired_ip }}   wifi {{ wifi_ip }}   t1s, ch390: by MAC"
    @echo "        the wired boards' two host ports: just wired-lab"

# ---------------------------------------------------------------------------
# Host checks - docs, unit tests, fuzz replay. No board, no probe.
# ---------------------------------------------------------------------------

# Host checks without coverage. What CI runs on a pull request (~1 min).
check *ARGS:
    ./scripts/run_host_checks.sh --skip coverage {{ ARGS }}

# Host checks INCLUDING coverage. The floor is a ratchet - it never goes down.
check-all *ARGS:
    ./scripts/run_host_checks.sh {{ ARGS }}

# Unit tests only.
unit:
    ./scripts/run_host_checks.sh --only unit

# Fuzz corpus replay only (deterministic, ~10 s).
fuzz:
    ./scripts/run_host_checks.sh --only fuzz

# Documentation drift check only.
docs:
    ./scripts/run_host_checks.sh --only docs

# The device suites against the application as a Linux process (host/): no
# board, no probe, ASan and UBSan. `just hostcheck --quick --only test`.
hostcheck *ARGS:
    ./scripts/hostcheck.sh {{ ARGS }}

# ---------------------------------------------------------------------------
# The full cycle: host checks, build, flash, PROVE the image, run the suites,
# then do it again for the sanitize build. This is the one command.
# ---------------------------------------------------------------------------

# Full cycle on the wired W5500 board.
wired *ARGS: configure
    DEVICE_IP={{ wired_ip }} BUILD_DIR="{{ build_dir }}" ./scripts/devcheck.sh release_log {{ jlink }} {{ ARGS }}

# Full cycle on the radio board. Skips the wifi_skip suites - see top of file.
wifi *ARGS: configure
    DEVICE_IP={{ wifi_ip }} BUILD_DIR="{{ build_dir }}" ./scripts/devcheck.sh wifi_release_log {{ jlink }} \
        {{ if wifi_skip != "" { "--skip " + wifi_skip } else { "" } }} {{ wifi_credentials_arg }} {{ ARGS }}

# Full cycle on the 10BASE-T1S (LAN8651) board. Arms the PLCA hold first.
t1s *ARGS: configure
    BUILD_DIR="{{ build_dir }}" ./scripts/devcheck.sh t1s_release_log {{ jlink }} {{ ARGS }}

# Full cycle on the CH390 (10/100 Ethernet on SPI0, GP16-19, of the Pico 2 W). devcheck finds the board by mDNS.
ch390 *ARGS: configure
    BUILD_DIR="{{ build_dir }}" ./scripts/devcheck.sh ch390_release_log {{ jlink }} {{ ARGS }}

# The target is required: a default here would swallow the first flag.
# Fast inner loop: build, flash, prove, one short pass. e.g. `just quick wifi_release_log`
quick target *ARGS: configure
    BUILD_DIR="{{ build_dir }}" ./scripts/devcheck.sh {{ target }} {{ jlink }} --quick --skip-host {{ ARGS }}

# Fast inner loop against ONE suite. e.g. `just only wifi_release_log portal`
only target suite *ARGS: configure
    BUILD_DIR="{{ build_dir }}" ./scripts/devcheck.sh {{ target }} {{ jlink }} --quick --skip-host --only {{ suite }} {{ ARGS }}

# ---------------------------------------------------------------------------
# Suites against a board that is ALREADY running the image you want.
#
# These do not flash and do not prove identity, so they cannot tell you which
# image answered. Use them to re-run after a suite fails, not to sign off a
# change - that is what the full-cycle recipes above are for.
# ---------------------------------------------------------------------------

# Every suite against one address. e.g. `just suites 10.42.0.65 --only test,ipv6`
suites host *ARGS:
    ./scripts/run_all.sh {{ host }} {{ ARGS }}

# One suite against one address. e.g. `just suite portal 192.168.1.186`
suite name host *ARGS:
    ./scripts/run_all.sh {{ host }} --only {{ name }} {{ ARGS }}

# Every suite against the wired board.
suites-wired *ARGS:
    ./scripts/run_all.sh {{ wired_ip }} {{ ARGS }}

# Every suite against the radio board.
suites-wifi *ARGS:
    ./scripts/run_all.sh {{ wifi_ip }} \
        {{ if wifi_skip != "" { "--skip " + wifi_skip } else { "" } }} {{ wifi_credentials_arg }} {{ ARGS }}

# Every suite against the T1S board.
suites-t1s *ARGS:
    ./scripts/run_all.sh "$(just board-ip de:ad:be:ef:00:03)" {{ ARGS }}

# Every suite against the CH390 board.
suites-ch390 *ARGS:
    ./scripts/run_all.sh "$(just board-ip de:ad:be:ef:00:04)" {{ ARGS }}

# ---------------------------------------------------------------------------
# What the device says about itself
# ---------------------------------------------------------------------------

# A board's address, from the neighbour table by its compiled-in MAC (NetCfg::mac: t1s ...:03, ch390 ...:04).
[private]
board-ip mac:
    #!/usr/bin/env bash
    set -euo pipefail
    ip=$(ip -4 neigh | awk -v mac="{{ mac }}" '$0 ~ mac {print $1; exit}')
    if [[ -z "$ip" ]]; then
        echo "no neighbour with MAC {{ mac }}." >&2
        echo "Is the board up and has the host talked to it?  just bench-status" >&2
        exit 1
    fi
    echo "$ip"

# The device's status over the admin port. Address comes from `host`.
status:
    @printf 'status\n' | timeout 6 nc -q2 {{ host }} 8083

# Reads the device's own log for the current boot and probes the network side.
# Did it reboot? Is it wedged? e.g. `just health --since 30m`
health *ARGS:
    python3 ./scripts/device_health.py --boot --host {{ host }} {{ ARGS }}

# Stack and driver counters. e.g. `just metrics --nonzero`
metrics *ARGS:
    ./scripts/net_metrics.py {{ host }} {{ ARGS }}

# Snapshot the counters before a change.
metrics-save file="before.json":
    ./scripts/net_metrics.py {{ host }} --save {{ file }}

# What moved since the snapshot.
metrics-diff file="before.json":
    ./scripts/net_metrics.py {{ host }} --diff {{ file }}

# ---------------------------------------------------------------------------
# Long runs
# ---------------------------------------------------------------------------

# Cycle every suite for N seconds, watching the fault counters. Default 1 hour.
soak seconds="3600":
    ./scripts/soak_runner.sh {{ host }} {{ seconds }}

# ---------------------------------------------------------------------------
# Builds. Nothing here flashes.
# ---------------------------------------------------------------------------

# Wipe a build tree the checkout outgrew: a moved source directory, a recorded dependency checkout (any *_ROOT in
# the cache) that no longer exists, a tree configured with another generator (every recipe here drives Ninja), or a
# configure that never finished (an interrupted one leaves a CMakeCache.txt without CMAKE_PROJECT_NAME). Without
# this CMake refuses outright: "the current CMakeCache.txt directory ... is different than the directory".
# Kvasir_SDK/tools/fw.py guard.
[private]
guard:
    @python3 -B "{{ fw }}" guard --tree "{{ build_dir }}" --source "{{ root }}"

# Configure build/ if it is not configured yet (no-op afterwards)
configure: guard
    #!/usr/bin/env bash
    set -euo pipefail
    # build.ninja, not CMakeCache.txt: an interrupted configure leaves a cache and no build files.
    [ ! -f "{{ build_dir }}/build.ninja" ] || exit 0
    for d in "{{ kvasir_root }}" "{{ chip_root }}" "{{ slook_root }}"; do
        [ -d "$d" ] || { echo "not a directory: $d" >&2; exit 1; }
    done
    # CC/CXX are for the NATIVE sub-builds (uc_log_printer, svd_converter);
    # the ARM toolchain file is chosen by the SDK from COMPILE_TARGET.
    env CC=clang CXX=clang++ cmake -S "{{ root }}" -B "{{ build_dir }}" -G Ninja \
        {{ compiler_flag }} \
        -DKVASIR_ROOT="{{ kvasir_root }}" \
        -DCHIP_ROOT="{{ chip_root }}" \
        -DKVASIR_DEVICES_ROOT="{{ devices_root }}" \
        -DSLOOK_ROOT="{{ slook_root }}" \
        -DUSE_FORCE_FETCH=ON \
        {{ tree_probes }} \
        {{ if probe == "" { "" } else { "-DJLINK_PROBE='" + probe + "'" } }}

# Put a board - wifi, t1s, ch390 or w5500 (wired, dual_) - on a Kvasir debug probe (usb, usb:<serial>, net, net:<name or serial>, host:<address>[:<port>]) or back on its J-Link (jlink); nothing is wiped
set-probe where board: configure
    #!/usr/bin/env bash
    set -euo pipefail
    case "{{ board }}" in
    wifi | t1s | ch390 | w5500) ;;
    *) echo "unknown board '{{ board }}'; known: wifi t1s ch390 w5500" >&2; exit 1 ;;
    esac
    python3 -B "{{ fw }}" debug-probe --tree "{{ build_dir }}" --variable "WIZNET_{{ uppercase(board) }}_DEBUG_PROBE" \
        --board "the {{ board }} board" --want '{{ where }}' --report

# Wipe build/ and configure it again
reconfigure: clean configure

# One firmware target. e.g. `just build wifi_sanitize`
build target="release_log": configure
    cmake --build "{{ build_dir }}" --target {{ target }}

# All twenty-four targets. Silence is the pass condition - any warning is a failure.
build-all: configure
    @python3 -B "{{ fw }}" build-all --tree "{{ build_dir }}" --ok "all twenty-four targets built warning-free" -- {{ targets }}

# Every target CMake generates, for when a name is not obvious
list-targets: configure
    @cmake --build "{{ build_dir }}" --target help | sed 's/^\.\.\. //' | sort

# Remove build/
clean:
    rm -rf "{{ build_dir }}"

# Remove build/, every build_<variant>/ tree and docker_build/
clean-all:
    #!/usr/bin/env bash
    set -euo pipefail
    rm -rf "{{ build_dir }}" "{{ root }}/docker_build"
    for d in "{{ root }}"/build_*; do [ -d "$d" ] && rm -rf "$d"; done
    echo "build trees removed"

# Another toolchain/library combination. `just variant list` shows them all.
variant name *ARGS:
    ./scripts/build_variant.sh {{ name }} {{ ARGS }}

# ---------------------------------------------------------------------------
# The 10BASE-T1S bench
# ---------------------------------------------------------------------------

# What is on the segment, end to end.
bench-status:
    ./scripts/t1s_lab.sh status

# Host joins the segment as node 0, with PLCA armed (the bench default).
bench-up:
    ./scripts/t1s_lab.sh up

# Host leaves the segment.
bench-down:
    ./scripts/t1s_lab.sh down

# ---------------------------------------------------------------------------
# The two wired lab ports: the W5500 board on 10.42.0.0/24, the CH390 board on 10.45.0.0/24
# ---------------------------------------------------------------------------

# Both ports' NetworkManager connections (wiznet-lab, ch390-lab), idempotent. Other ports: W5500_PORT=, CH390_PORT=.
wired-lab:
    ./scripts/wired_lab.sh

# Which port has which network, and which board holds a lease there. Changes nothing.
wired-lab-status:
    ./scripts/wired_lab.sh status

# ---------------------------------------------------------------------------
# One-time setup. Each needs sudo ONCE, then the suites run without it.
# ---------------------------------------------------------------------------

# Grant the capabilities the raw-packet, netem, T1S and WiFi suites need.
setup:
    #!/usr/bin/env bash
    set -euo pipefail
    echo "Each of these is run-once with sudo; skip any you do not need."
    for s in enable_raw_tests enable_netem_tests enable_t1s_tests enable_wifi_tests; do
        echo
        echo "=== $s"
        sudo "./scripts/$s.sh"
    done

# --- clang-tidy ----------------------------------------------------------------

# Kvasir_SDK/tools/tidy.py with the SDK's .clang-tidy: findings in this repository fail, the libraries' count as
# foreign. `just tidy --changed`, `just tidy --fix`, `--audit <check>`, `--only '<glob>'`. A gcc tree (compiler=gcc)
# is refused: clang-tidy reads clang command lines only.
# clang-tidy over this firmware's clang tree (exit 0 clean, 1 findings)
[positional-arguments]
tidy *args: configure
    python3 -B "{{ kvasir_root }}/tools/tidy.py" --tree "{{ build_dir }}" --repo "{{ root }}" \
        {{ if path_exists(tree / "tools" / "tidy_keep_workspace.toml") == "true" { "--overlay '" + tree / "tools" / "tidy_keep_workspace.toml" + "'" } else { "" } }} "$@"

# The configured clang tree `tidy` reads, if there is one (the workspace's `just tidy` collects them)
tidy-trees:
    #!/usr/bin/env bash
    set -euo pipefail
    d=$(KVASIR_COMPILER=clang KVASIR_LIBS=llvm just --justfile "{{ source_file() }}" --evaluate build_dir)
    [ ! -f "$d/compile_commands.json" ] || echo "$d"
