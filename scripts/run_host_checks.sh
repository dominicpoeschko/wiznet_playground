#!/usr/bin/env bash
# Run the network stack's host checks from the firmware repo.
#
#   ./scripts/run_host_checks.sh                 # the checked stream's self-test, unit tests, fuzz replay,
#                                                # docs/counters checks, coverage floor
#   ./scripts/run_host_checks.sh --skip coverage # without the coverage floor (its own instrumented tree, minutes)
#
# The stack (Kvasir::Net), its unit tests, its fuzz targets and its documentation checker live in kvasir_devices
# (src/kvasir/Net, test/net, test/net_fuzz, docs/Net) - but this is the repo the work happens in, and "the tests are in
# the other checkout" is how a suite stops being run. Everything below is a call into kvasir_devices' justfile: `just
# net` (ctest label net, clang tree) and `just net-coverage`.
#
# For the checks that need the board, see ./scripts/devcheck.sh (flash, verify, and prove the image under test is the
# one that was flashed) and ./scripts/run_all.sh (every device suite against one device). Nothing here replaces those.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "${HERE}/.." && pwd)"

SKIP=""
while [[ $# -gt 0 ]]; do
    case "$1" in
    --skip)
        SKIP="$2"
        shift 2
        ;;
    -h | --help)
        sed -n '2,14p' "${BASH_SOURCE[0]}" | sed 's/^# \?//'
        exit 0
        ;;
    *)
        echo "unknown argument: $1" >&2
        exit 2
        ;;
    esac
done

# The same order CMakeLists.txt resolves it in (kvasir_locate DEVICES): an explicit override wins, then the sibling
# checkout - and it is worth saying which was used, because testing the wrong checkout looks exactly like testing this
# one.
for candidate in "${KVASIR_DEVICES_ROOT:-}" "${REPO}/../kvasir_devices"; do
    [[ -n "$candidate" && -f "${candidate}/test/net/CMakeLists.txt" ]] || continue
    DEVICES="$(cd "$candidate" && pwd)"
    break
done
if [[ -z "${DEVICES:-}" ]]; then
    echo "kvasir_devices not found. Tried \$KVASIR_DEVICES_ROOT and ${REPO}/../kvasir_devices." >&2
    exit 1
fi

# The transfer tests' own check: a stream with a block missing, doubled or swapped must be found.
python3 -B "${HERE}/checked_stream.py"
# ... and the scenario suite's echoes on it: a block echoed from an old period (or 64 KiB) too early, or a connection's
# bytes from the one before, must fail them,
python3 -B "${HERE}/net_scenarios.py" --self-test
# ... lossy-link's helper: the board's address loses and is delayed, another one is not, and nothing stays behind
# (real packets in a user namespace, where one may be made),
python3 -B "${HERE}/netem_self_test.py"
# ... the fault suite's judgement: a fault counted twice, a stream damaged across it, a radio restart without broadcast,
python3 -B "${HERE}/net_faults.py" --self-test
# ... the waiting for the device's log (a printer that writes on is no dead one), the reading of the counter table (part
# of one is none), a T1S segment that cannot be switched (a failure, not a note),
python3 -B "${HERE}/device_log.py" --self-test
python3 -B "${HERE}/net_metrics.py" --self-test
python3 -B "${HERE}/net_t1s.py" --self-test
# ... the USB sink's payloads: packets lost and others sent twice must change the sum the device answers,
python3 -B "${HERE}/usb_tty_test.py" --self-test
# ... the reading of the known failures (an entry that expired, has no date, or whose case runs now),
bash "${HERE}/expect.sh" self-test
# ... devcheck.sh's own steps for a target on a Kvasir probe and on a J-Link: what the device's log since the flash is,
# that no printer is killed for a flash, that every flash of a run goes to the probe the call names,
bash "${HERE}/devcheck.sh" self-test
# ... whose address a target's suites are given, of several boards that answer: the one that runs its image,
python3 -B "${HERE}/find_board.py" --self-test
# ... and of which images were ever judged (CMakeLists.txt, devcheck.sh's cases, the soak records).
python3 -B "${HERE}/image_coverage.py" --self-test
# ... the reply reader every suite uses, against replies cut into segments at awkward places, and its count of what
# left the host (a qdisc that drops part of a blast, in a user namespace where one may be made),
python3 -B "${HERE}/devlib.py"
# ... the robustness suite's pool-drain, which counts what left the host, not what send() took,
python3 -B "${HERE}/net_robustness.py" --self-test
# ... the raw suite's floods: a frame this host's own queue refuses is offered again and named, not held against the device,
python3 -B "${HERE}/net_rawtest.py" --self-test
# ... the radio's networks from a credentials file: the file's checks (mode 600, the firmware's limits), the settings
# cell against kvasir_devices' layout, the admin lines it sends, and that nothing it prints names a value,
python3 -B "${HERE}/wifi_settings.py" --self-test --kvasir-devices "${DEVICES}"
# ... the soak's statistics and verdict (what fails a soak, what only costs coverage),
python3 -B "${HERE}/soak.py" --self-test
# ... the mixed load's own judgement (an upload that stands, a connection that breaks, what UDP loses),
python3 -B "${HERE}/net_soak.py" --self-test
# ... and the soak's judge, against made-up soaks: it decides which failed run is the firmware's.
python3 -B "${HERE}/soak_judge.py" --self-test
# ... what an injected fault explains of the counters that moved, against the measured cases,
python3 -B "${HERE}/fault_excuses.py"
# ... that no network's name gets into a log, and the run of all images against made-up boards and tools,
python3 -B "${HERE}/redact.py"
python3 -B "${HERE}/soak_all.py" --self-test
# ... that a file of tests called by its own name runs them: one without an entry checks nothing and exits 0,
for file in "${HERE}"/*_test.py; do
    grep -q "^if __name__ == ['\"]__main__['\"]:" "${file}" && continue
    echo "${file}: runs nothing when it is called" >&2
    exit 1
done
# ... the weather list: which counters may move on a clean run, by how much, and its dates (known/weather.txt),
python3 -B "${HERE}/weather.py" self-test --kvasir-devices "${DEVICES}"
# ... the throughput matrix's cells and commands (a mixed cell's upload beside download-4),
python3 -B "${HERE}/thr.py" --self-test
# ... the transmit verdict a failed suite prints: refusals while frames leave are backpressure, not the wedge,
python3 -B "${HERE}/device_health.py" --self-test
# ... and the wording of "whose is a ping that went unanswered", from the device's counters.
python3 -B "${HERE}/echo_blame.py"
# ... and the reading of "how long was the board unreachable around a roam" (a radio board's probe).
python3 -B "${HERE}/roam_probe.py" --self-test
# ... the steps of "a wrong passphrase, and the way back" on a made-up board and host (the test itself moves the host's
# WiFi and needs a board: not from here),
python3 -B "${HERE}/net_wrong_passphrase.py" --self-test
# ... the DHCP client's checks on a cable: against a made-up device with a fault each, that only the two boards' ports are
# taken, and that the port's former profile is back on every way out - an error, a signal, the run after a killed one,
python3 -B "${HERE}/net_dhcp_client_wired.py" --self-test
# ... and which throughput floor a run is judged by: per link, and beside another load (the mixed cells' --beside).
python3 -B "${HERE}/net_test.py" --self-test
# ... the reading of an image's symbols that keeps the network loop's passes in RAM (every shipped image's post-link),
python3 -B "${HERE}/check_hot_loop.py" --self-test
# ... who holds the names the services suite asks the device to look up: avahi, or its own responder (and when),
python3 -B "${HERE}/net_services.py" --self-test
# ... the loads in an interrupt (irqload): its transfers and its judge, against a made-up device with a fault each,
python3 -B "${HERE}/net_irqload.py" --self-test
# ... and hostcheck.sh's reading of a machine with avahi and without it (only mdns-lookup is left out then).
bash "${HERE}/hostcheck.sh" --self-test

echo "kvasir_devices: ${DEVICES}"
just --justfile "${DEVICES}/justfile" net clang
if [[ ",${SKIP}," != *",coverage,"* ]]; then
    just --justfile "${DEVICES}/justfile" net-coverage
fi
