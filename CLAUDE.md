# wiznet_playground

RP2350 firmware: a header-only network stack over four interchangeable link backends (W5500, CYW43 radio, LAN8651
10BASE-T1S, CH390). Read `docs/WORKFLOW.md` before proposing work - it is the real onboarding document; this file
deliberately does not restate it.

## The one command

```
./scripts/devcheck.sh <target>            # with a board attached; bare = the W5500 image, whose board is a probe now: not that one
./scripts/run_host_checks.sh --skip coverage   # without
./scripts/hostcheck.sh --quick            # without, and the device suites: the application as a Linux process
```

`devcheck.sh` builds, flashes, then *proves* the running image by matching `status`'s `build` field against the
identity string in the freshly linked `.elf`, so a green result cannot come from a stale image. Use it, not the steps
by hand. `docs/WORKFLOW.md` §3.

## Hard rules

- **All twenty-four targets build warning-free**: `{debug, release, release_log, sanitize}` × `{wired, wifi_, t1s_,
  ch390_, dual_, usb_tty_}`; a warning is a failure. Per change build the targets it touches; `just build-all` (exactly
  that set) runs once, at the very end, with dominic (root CLAUDE.md, "Test on a small subset"). `docs/WORKFLOW.md` §4.
- **Never vendor third-party driver code.** Vendor sources are protocol documentation only; firmware blobs are the
  accepted exception.
- **Secrets never live in a config struct or a build flag.** WiFi credentials come programmatically through the API.
- **Modern C++26 throughout** - enum classes, concepts, `std::span`, serializer structs; not C-with-classes. Built
  `-fno-exceptions -fno-rtti`; the host test suite mirrors that on purpose.
- **Comments explain *why* and cite the measurement or RFC.** Several exist because the obvious alternative was tried
  and failed. Keep that history.
- **Headers must be self-contained.** Header-only stack and sorted `main.cpp` includes: a header leaning on include
  order is one rename from breaking. `scripts/clangd_check.py` catches it.
- **A soak comes last, on dominic's go, and its target is not built while it runs** (dominic, 2026-11-26). The log
  printer follows `build/<target>.elf`: rebuilt under a soak it loses the device log and resets the board through
  the reset line - two 20 h soaks were void that way. A change gets `devcheck.sh` of the images it touches.

## Layout

Work spans sibling checkouts under `~/repos/kvasir_work`; editing `kvasir_devices` (the stack and its link drivers,
`src/kvasir/Net`) and `chip_rp2350` is normal. The build takes the sibling `chip_rp2350` unless `CHIP_ROOT` names
another tree; which one a build used: `compile_commands.json`.

`src/NetMain.hpp` is the application (ports, services, the loop). What it stands on is `<Platform.hpp>`, one a build:
`src/rp2350/` for the firmware, `host/` for the Linux build (`host/CMakeLists.txt`, a project of its own; docs/TESTING.md
"Without a board").

`just build-all` here, or `just wiznet::build-all` from `~/repos/kvasir_work`. `just doctor` at the tree root reports
anything the move left broken. The stack and its host test suite live in kvasir_devices (`src/kvasir/Net`, `test/net`, `test/net_fuzz`;
ctest label `net`); `scripts/run_host_checks.sh` runs them (`just net` there).

## Where to look

| | |
|---|---|
| `docs/WORKFLOW.md` | layout, the one command, building, flashing, traps, house rules |
| `docs/NET_API.md` | the socket API as a service sees it: the nine rules and the shapes. Read before writing a service |
| `docs/TODO.md` | the engineering log - what was tried, what was falsified, with the numbers. Read before re-deriving anything |
| `docs/TESTING.md` | the test catalogue and what each direction actually proves |
| skill kvasir-net | the rules that are easy to get wrong here (measurement, test authoring, the device cycle, traits) and the net stack's notebook; lives in kvasir_work's `.claude/skills/` like every skill |
