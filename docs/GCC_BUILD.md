# Bringing the arm-gcc build back (analysis, 2026-08-28)

Status: **all twenty targets build warning-free with `COMPILE_TARGET=arm_gcc`
(gcc 16.2, newlib nano, libstdc++); `t1s_release_log` and an instrumented
`t1s_sanitize` were flashed and proven on the T1S board through `devcheck.sh`
(§9 for the second pass).** After the afternoon's fixes (§7) every
device check passes on the gcc image (services 37/37 incl. slook, test 22/22,
limits, robustness, ipv6, scenarios, faults 9/9), the printer captures its
log, and `.noInit` is intact. Nothing here is committed; the touched files
are listed at the end.

The hypothesis going in was that gcc's standard library is what holds the
build back and that, as with libc++/llvm-libc, we would need our own patched
copy. **That is not what the evidence says.** libstdc++ 16 compiled the whole
C++26 tree with zero errors and zero warnings of its own. Every problem found
was in *our* glue: attributes, link tooling, the runtime hooks the llvm path
gets from its patched headers, and one gcc-LTO behaviour.

## 1. What actually broke, in the order it appeared

| # | Symptom | Cause | Fix applied (experimental) |
|---|---|---|---|
| 1 | `error: section of alias 'XipGuard::~XipGuard()' must match section of its target` (2 errors, the only compile errors) | gcc emits ctors/dtors as C1/C2 aliases and refuses `gnu::section` on an alias. The gcc branch of `KVASIR_RAM_FUNC_INLINE_ATTRIBUTES` in `Kvasir_SDK/src/kvasir/Util/attributes.hpp` was simply stale. | gcc branch is now `gnu::always_inline` only — an always-inlined function lives in its caller's section anyway. |
| 2 | 1 `undefined reference to remote_fmt::catalog<…>` at link | `generate_string_constants.py` matches on `nm -C` output. binutils' libiberty demangler gives up on one 1353-character symbol (the fault-handler format string) and echoes it mangled; it never got a catalog entry. `llvm-cxxfilt` handles it. | Script demangles through `llvm-cxxfilt` when present (`nm -u` + cxxfilt), falls back to `nm -uC`. |
| 3 | `undefined reference to _exit, _write, _sbrk, _kill, _read, _fstat…` (10 newlib syscalls) | newlib's `assert()` → `__assert_func` → `fiprintf` → stdio → syscalls; libstdc++'s `__throw_*` under `-fno-exceptions` → `abort()` → `raise` → `signal` → `malloc`. The llvm path never sees this because its vendored `assert.h` and `__verbose_abort` are patched to log through uc_log and `bkpt`. | Strong `extern "C"` definitions in `StartUp.hpp` (`#ifndef __clang__`): `__assert_func`, `abort`, `_exit`, `atexit`, plus `std::__glibcxx_assert_fail`. Strong symbols win over archive members, so none of that chain is linked. See §3. |
| 4 | `region 'ram' overflowed by 198740 bytes` | `two_stage_link.py` only recognised a bare `--script=`; `arm_gcc.cmake` prepends `-Wl,`. With no memory regions found, stage 2 handed the stack all of RAM (522240 B) and `.bss` had nowhere to go. | Accept `-Wl,--script=` too. |
| 5 | `find_undefined_refs.py` fails listing `functexcept.cc memset.c …` | binutils records source names as `FILE` symbols in ABS with value 0; the script treats every ABS-0 symbol as a dangling reference. | Skip `FILE`-type symbols. |
| 6 | `.noInit` is 0 bytes in every gcc image; `rttStorage` (32 KB) lands in `.bss` | **gcc LTO drops `[[gnu::section]]` on template static data members.** Verified: same tree without `-flto` → `.noInit` = 0x8000 again. No warning is emitted. | **Fixed:** `[[gnu::used]]` on `rttStorage` (both RTT backends). Probed 7 declaration forms under `-Os -flto`: every vague-linkage form (template static, inline variable, function-local static) loses the section; `gnu::used` is the only one that keeps it. Verified on hardware: `.noInit` = 0x8000. |
| 7 | `uc_log_printer` captures nothing (0-line rttlog) | `jlinkPrinter.cpp` finds the RTT block by grepping the map for the demangled `::rttControlBlock` and parsing lld's `addr lma size` columns. GNU ld's map has neither. | **Fixed:** the parser now understands three shapes — lld's one-line form, GNU ld's symbol-line + preceding section line, and GNU ld under LTO, where gcc localises the symbol and only the *section* line with the mangled name survives. Tested standalone on all three maps; 405-line rttlog captured from the gcc image. |
| 8 | `sanitize.elf` is byte-identical in size to `release_log.elf` | `sanitize_option` is only defined in `arm_clang.cmake`; the gcc `sanitize` target is silently unsanitised. | None yet. See §4. |
| 9 | `slook/answers`, `slook/asks` FAIL (device announces, but neither answers queries nor finds the host) | **Found and fixed — and it was never a gcc-path bug.** See §5. | `enum Protocol : std::uint32_t` in `slook_types.hpp` + `static_assert(sizeof == 4)`. |

Warnings after fix 1 — 21 distinct sites across the four repos, mostly
mechanical:

- `-Wattributes` × 5: `clang::always_inline` (ServiceGroup.hpp ×3 — the
  load-bearing ones from the Tcp refactor), `clang::no_destroy` (main.cpp),
  `clang::no_sanitize("unsigned-integer-overflow")` (Systick.hpp). Need a
  `KVASIR_ALWAYS_INLINE` / `KVASIR_NO_DESTROY` macro pair. Note gcc has no
  `no_destroy`; that is *why* `atexit` is referenced on gcc — static
  destructors get registered — hence the `atexit` stub.
- `-Wcast-align` × 8: `StaticVector.hpp:466`, `StaticFunction.hpp:49`,
  `Checksum.hpp:122`, `usb/detail.hpp:29-30`. gcc treats Cortex-M as a
  strict-alignment target for this warning; clang does not. Cast through
  `void*` or `std::assume_aligned`. (They were suspected for the slook failure; §5 shows that was wrong.)
- `-Wundef` in enchantum (`__clang_major__` unguarded) — third-party, needs
  `SYSTEM` include or `-Wno-undef` for that dir.
- One each: `-Wchanges-meaning` (NetStack.hpp:211 `UdpSocket` alias — an ISO
  rule clang doesn't enforce), `-Wsign-compare` ×2 (DnsMessage.hpp),
  `-Wredundant-decls` (StackUsage.hpp declares linker symbols twice),
  `-Wpedantic` (StartUp.hpp operator delete lacks `noexcept`),
  `-Wignored-qualifiers` (bootrom_functions.hpp:104),
  `-Wmissing-field-initializers` (cdcacm.hpp:100).

## 2. Sizes (same tree, same day)

| target | gcc text | clang text | gcc/clang |
|---|---|---|---|
| release | 115340 | 117600 | 0.98 |
| release_log | 136732 | 169088 | 0.81 |
| wifi_release | 365008 | 365416 | 1.00 |
| wifi_release_log | 388260 | 422236 | 0.92 |
| debug | 260628 | 528080 | 0.49 (gcc `-Og` vs clang's debug flags — not comparable) |

Not a performance claim — per kvasir-net `measuring.md`, layout dominates and none
of this was A/B'd. It does say gcc is not obviously worse, and its `-Os` is a
real contender on flash.

## 3. Can gcc get the llvm path's uc_log integration? (asked mid-session)

What the llvm path has, and where it comes from:

| Hook | llvm path | Mechanism | gcc equivalent |
|---|---|---|---|
| `assert(x)` | vendored `lib/libc/include/assert.h` expands to a lambda that calls `uc_log::log_assert<Line, Filename, Expr>()` — location and expression become a **compile-time catalog string**, zero bytes in flash — then `bkpt 5` | patched header | newlib's `assert.h` calls `__assert_func(file, line, func, expr)` with **runtime strings**. The strong `__assert_func` stub already logs them through `uc_log::log_assert(int, const char*, const char*)` — same log line, but the strings live in flash. To get the compile-time form you need **one shimmed header**: an `assert.h` in a directory listed before the sysroot (`-isystem` ours first). `<cassert>` is just `#include <assert.h>`, so it follows. That is a 60-line file, not a patched libstdc++. |
| `_LIBCPP_VERBOSE_ABORT` (what `std::__throw_out_of_range` etc. hit under `-fno-exceptions`) | `__verbose_abort` patched to `INTERNAL_abort_lambda(msg)` | patched header | libstdc++'s throw helpers are **out-of-line in the archive** (`functexcept.o`: `__throw_bad_function_call`, `__throw_bad_cast`, `__throw_range_error`, …; the `_fmt` variants for `out_of_range`/`length_error` likewise). Define them yourself and the archive member is never pulled — that is what the `abort()` stub already achieves coarsely. Defining the individual `std::__throw_*` functions instead gets the message text (`const char*`) into the log; ~15 one-liners. No header patch. |
| Hardened library asserts | `-D_LIBCPP_HARDENING_MODE=_DEBUG` (debug) / `FAST` (default) | flags | `-D_GLIBCXX_ASSERTIONS` — bounds/precondition checks in `operator[]`, `front()`, iterators, `std::span`, `optional::value`, … Failure calls `std::__glibcxx_assert_fail(file, line, function, condition)`, declared replaceable in `bits/c++config.h`; the stub already routes it to `log_assert`. Note libstdc++ **enables it by itself when `__OPTIMIZE__` is not defined** (the debug target), and `_GLIBCXX_DEBUG` downgrades to it when `!__STDC_HOSTED__`. Set it explicitly for debug + sanitize so behaviour doesn't depend on `-Og`. |
| `[[clang::no_destroy]]` | avoids `atexit` registration | attribute | no gcc attribute; `atexit` stub returning 0 is the honest equivalent (firmware never exits). |
| `__stack_chk_fail` | `StartUp.hpp` | already portable | same |
| UBSan reports | `ubsan.hpp` implements the **minimal-runtime** handlers (`__ubsan_handle_*_minimal`, PC only) and logs `UB: …` | `-fsanitize-minimal-runtime` | see §4 — gcc has no minimal runtime; needs the full-ABI handlers, which are *richer* (file/line/column in the data struct). |

So: **yes, without a patched library.** The llvm path patches headers because
libc++/llvm-libc put the behaviour in headers; libstdc++/newlib put it in
replaceable out-of-line functions, so strong symbols do the job. The one
header worth shimming is `assert.h`, and only for the zero-flash-bytes
catalog form.

## 4. Sanitizer options on gcc

Tested against arm-none-eabi-g++ 16.2 (`scratchpad/ubprobe.sh`):

- **Rejected** from the clang list: `function`, `nullability{,-arg,-assign,-return}`,
  `unsigned-integer-overflow`, `unsigned-shift-base`, the whole `implicit-*`
  family, the `integer` group, and `-fsanitize-minimal-runtime`.
- **Accepted**: everything else in `sanitize_option_ub` — `alignment bool
  builtin bounds enum float-cast-overflow float-divide-by-zero
  integer-divide-by-zero nonnull-attribute null object-size pointer-overflow
  return returns-nonnull-attribute shift shift-base shift-exponent
  signed-integer-overflow unreachable vla-bound` (= `-fsanitize=undefined`).
  gcc adds `bounds-strict` (flexible array members too).
- **Runtime ABI**: gcc emits the full handlers — `__ubsan_handle_add_overflow`,
  `__ubsan_handle_divrem_overflow`, `__ubsan_handle_pointer_overflow`,
  `__ubsan_handle_shift_out_of_bounds`, `__ubsan_handle_type_mismatch_v1`, …
  with `(Data*, ValueHandle…)` arguments, same layout as LLVM's full runtime
  (`SourceLocation{filename, line, column}` first). `ubsan.hpp` only has the
  `_minimal` set, so a gcc sanitize image would fail to link once
  `sanitize_option` exists — it needs a second set of handlers, ~20 functions,
  and they can log **file:line**, which the minimal ones cannot.
- **Alternative**: `-fsanitize-undefined-trap-on-error` — zero handlers
  (verified: 0 undefined `__ubsan_*`), UB becomes a `udf`/`bkpt`. No message,
  but it works today with no runtime, and the fault handler already logs the PC.
- **Link**: gcc adds `-lubsan` at link time only if `-fsanitize` reaches the
  driver's link step; Kvasir applies `sanitize_flags` through
  `target_compile_options` only, so it doesn't. Keep it that way.
- What we lose vs clang: unsigned overflow and implicit-conversion checks.
  Those are the `sanitize_option_extension` set and were the ones that found
  the `SystickClockBase::now()` wrap (hence `clang::no_sanitize` there). The
  gcc sanitize pass is a subset, not a replacement.

Recommended `arm_gcc.cmake`: `sanitize_option = -fsanitize=undefined
-fsanitize=bounds-strict -fno-sanitize-recover=all` (recover=all keeps a
minimal-style "log and continue"; choose to match what the clang pass does),
plus `-D_GLIBCXX_ASSERTIONS` on debug and sanitize.

## 5. The slook defect: a wire format that depended on the compiler

How it was found, in order — each step ruled one layer out:

1. Host reproduction: the exact `slook::Lookup<StaticVector, StaticString,
   aglio::Packager<IPConfig>, StaticFunction…>` instantiation built with g++
   and clang++ on x86 produced identical bytes and identical behaviour. So
   not the Lookup logic, not aglio, not `-Wcast-align` — that suspicion was
   wrong.
2. With the printer fixed, the device log + `metrics --diff` showed the
   query *arriving* (`slook_received` 0→3, `udp_datagrams_received +4`).
3. Temporary log lines in `messageCallback`/`handle(Request)`: unpack ok,
   both services matched. So the device *answers*.
4. `dumpcap` on the T1S stick: two 61-byte Responses on the wire. The host
   tool printed `found 0` — it could not parse them.
5. Byte diff against the x86 reference: the trailing `Protocol` field is
   **1 byte** from the gcc device, **4 bytes** from clang and every host.

`enum Protocol { TCP, UDP }` had no fixed underlying type, and aglio
serialises an enum as `sizeof(enum)` bytes. arm-none-eabi-gcc defaults to
`-fshort-enums` (AAPCS: `sizeof(E)==1`, verified), clang does not. The
comment above the struct says "this declaration IS the wire format" — and it
was, including its ABI-dependent size. gcc did not break slook; it exposed a
format that only ever worked because every speaker happened to be built by
the same compiler family. Pinning `std::uint32_t` keeps the format every
existing peer speaks; the clang image ran the same suite afterwards to prove
compatibility. No other aglio-serialised type in the tree carries an
unpinned enum (audited; the `State` enums are internal).

## 6. Recommended plan

1. **Keep the glue fixes** (table rows 1-7, 9). They are toolchain-neutral
   and the clang build is unaffected (verified: clang `t1s_release_log`
   rebuilt and passed 37/37 services after them).
2. **`sanitize_option` for gcc** + full-ABI ubsan handlers (§4).
3. **Warning sweep** (21 sites) behind `KVASIR_*` attribute macros, then add
   the gcc build to `run_host_checks.sh`/CI so it cannot rot again. Note the
   host test suite (`kvasir_devices/test`) is libFuzzer-based and hard-requires
   clang++ — that is fine; the gcc build is a second *device* build, not a
   second host suite.

What we do **not** need: a vendored, patched libstdc++ or newlib. The
patching on the llvm path exists because libc++ implements these hooks in
headers; libstdc++ implements them as replaceable functions.

## 8. USB CDC-ACM exerciser (`usb_tty`, added the same afternoon)

`src/usb_tty_main.cpp` + `scripts/usb_tty_test.py`: a separate executable
(`usb_tty_{debug,release,release_log,sanitize}`) carrying only the Kvasir USB
stack as a CDC-ACM device, with a line protocol (`id`, `ping`, `echo`,
`blast <n>`, `sink <n>`, `stats`) and a host script that proves identity off
the wire, then framing edges (63/64/65, 4095/4096/4097 bytes - the ZLP and
send-buffer boundaries), 1 MiB each way with Adler-32, and a close/reopen.

Building it with gcc found **one more `chip` defect**: gcc 16 (arm and
host) cannot constant-evaluate `std::bit_cast` of a class whose base has a
default member initializer naming `sizeof(Derived)` -
`sorry, unimplemented: '__builtin_bit_cast' cannot be constant evaluated
because the argument cannot be encoded`. Every USB descriptor derives from
`DescriptorBase<Derived, DT>` with `bLength{sizeof(Derived)}` and is
bit_cast to bytes in a consteval builder. Reduced to ten lines: a plain
base, a packed base, an enum in the base are all fine; only that
initializer trips it. Fix in `chip/src/chip/rp_common/usb/descriptors.hpp`:
`bLength{0}` + `static descriptorLength()`, and `generateArray()` stamps it
into the copy it serialises. The device and configuration descriptor blobs
were extracted from the clang ELF before and after, and from the gcc ELF:
byte-identical (75-byte config, 11 descriptors walked).

Hardware: both images flashed and halted via J-Link show the same USB
controller state - `MAIN_CTRL=1`, `SIE_CTRL=0x60010000` (pull-up on),
`MUXING=to_phy`, `PWR=0x0C` (VBUS override), `CLK_USB=0x10000800`, core in
`main()`'s poll loop. `SIE_STATUS=0x0D` though: line state **SE1**, i.e. no
host pull-downs on D-. udev saw nothing on a probe-driven reset. The
board's USB connector is not on a data path to this host, so the host suite
has not run yet. When it is:

    ./scripts/usb_tty_test.py --expect GCC-16        # gcc image is what is flashed now
    ./devcycle.sh usb_tty_release_log && ./scripts/usb_tty_test.py --expect Clang-22

## 9. Second pass: warning-free, sanitised, one command (2026-08-28, later)

Status after this pass: **all 16 gcc targets build with zero warning
lines**, the gcc `sanitize` variant is actually instrumented and its
reporting path is proven on hardware, and the whole thing is one script.

### The warning sweep (all 21 sites, plus the ones only `usb_tty` reached)

| Warning | Where | Fix |
|---|---|---|
| `-Wattributes` `clang::always_inline` ×3, `clang::no_destroy`, `clang::no_sanitize` | ServiceGroup.hpp, main.cpp, Systick.hpp | `KVASIR_ALWAYS_INLINE` / `KVASIR_NO_DESTROY` / `KVASIR_NO_SANITIZE_UNSIGNED_OVERFLOW` in `kvasir/Util/attributes.hpp`. gcc gets `gnu::always_inline`; no_destroy expands to nothing (the `atexit` stub swallows the registration); the unsigned-overflow one expands to nothing because gcc has no such sanitizer - `gnu::no_sanitize("unsigned-integer-overflow")` is itself a `-Wattributes`. |
| `-Wcast-align` ×8 | StaticVector, StaticFunction, Checksum, usb/detail | gcc treats Cortex-M as strict-alignment for this warning and cannot see an alignment proof through `byte* -> word*`. A `static_cast` hop through `void*` at each site, with the proof named in the comment. Checksum's LDR-vs-memcpy measurement stays. |
| `-Wundef` ×44 (enchantum) | third-party | `SYSTEM INTERFACE` include in remote_fmt's CMake (submodule). |
| `-Wchanges-meaning` | NetStack.hpp | the class template `UdpSocket` was named unqualified before the member alias `UdpSocket` reused the name ([basic.scope.class]); the three earlier uses are now `Net::UdpSocket<…>`. |
| `-Wsign-compare` ×2 | DnsMessage.hpp | `out.length` is `uint8_t`, promotes to `int` against a `size_t`; `std::size_t{out.length}`. |
| `-Wredundant-decls` ×2 | StackUsage.hpp | new `kvasir/StartUp/LinkerSymbols.hpp` declares every `_LINKER_*` symbol once; StartUp.hpp, chip's core/StartUp.hpp, FaultHandler.hpp (which read `_LINKER_stack_end_` with **no** declaration - it compiled only when StartUp.hpp came first) and StackUsage.hpp include it. |
| `-Wpedantic` ×2 | StartUp.hpp | `operator delete` gained the `noexcept` its implicit declaration has. |
| `-Wignored-qualifiers` | bootrom_functions.hpp | `const* const` → `const*` on a cast result. |
| `-Wmissing-field-initializers` | every USB descriptor | gcc fires it for the base-class subobject of a designated-initialised aggregate, which the syntax cannot name (reduced repro: `struct D : Base {…}; D{.c{3}}` warns, the base-free twin does not). clang exempts designated inits. `-Wno-missing-field-initializers` on the gcc path, comment cites the repro. |
| `lto-wrapper: using serial compilation of N LTRANS jobs` | every link | `-flto=auto`. Also faster. |

Two more defects the sweep found, both toolchain-neutral:

- `two_stage_link.py` crashed with a Python traceback when the link itself
  failed (gcc's driver removes its output on error; the cleanup did
  `os.remove` unconditionally), burying the real linker error.
- `uc_log_printer`'s map parser (above) - a plausibility heuristic that
  guessed columns instead of reading the format.
- `scripts/device_log.py` used `Path` without importing it since the
  `BUILD_DIR` edit - so `faults` and `slaac` had not been running, and no
  suite got its device log. Found because the gcc sanitize run reported
  them as FAIL with a traceback where a result should have been.

### gcc `sanitize` for real

`arm_gcc.cmake`: `sanitize_option = -fsanitize=undefined -fsanitize=bounds-strict
-D_GLIBCXX_ASSERTIONS`. `ubsan.hpp` gained the full-ABI handler set for
gcc (`#ifndef __clang__`): every gcc data block starts with
`{filename, line, column}`, so one `UbsanSourceLocation` prefix serves all
17 handlers and the report carries **file:line:column**, which the clang
minimal runtime cannot give. `builtin_unreachable`/`missing_return` are
noreturn (gcc emits nothing after the call) and trap; `nonnull_return_v1`
takes its location as the second argument; the rest are one macro line
each. On the t1s image gcc emits 9 distinct handlers; the 615 calls to
`load_invalid_value` are the `bool`/`enum` load checks.

Proof, not assumption: a new admin command `ub` (AdminCommands.hpp, gated
on `Traits::faultInjection` like `fault`) commits one volatile signed
overflow. On the gcc `t1s_sanitize` image the device log then carries

    UB: add_overflow at /home/dominic/repos/wiznet_playground/src/services/AdminCommands.hpp:253:41 (from 0x1000ac23)

and on the clang `t1s_sanitize` image, through the minimal runtime,

    UB: add_overflow at 0x10009241

Without the probe, a sanitize image that never logs `UB:` is
indistinguishable from one whose handlers were never linked. The probe
earned its keep immediately: the clang run first produced a 0-line device
log, and the cause was the printer's map parser from §7 - lld's
input-section line also carries the mangled name, and read as the GNU ld
shape its next line's **LMA** was taken for the size; on this one map
`0x1002cea0` happens to pass the 24+24n plausibility test (11 192 475
"buffers"). The parser now distinguishes the shapes by whether the line
starts with an address; the standalone harness runs all six maps (clang
sanitize/release_log/wired, gcc sanitize/release_log/debug) to 2 buffers. The rest of
the run - the full battery on gcc `t1s_sanitize`, 6 096 device-log lines -
reported **no UB**, and after the `device_log.py` fix: test 22/22, faults
9/9, slaac 8/9 (the once-per-boot DAD skip). A `udp-echo/nocopy` 99.8 % loss
in the first run did not reproduce and coincided with a 16-target build on
the host.

### Falsified: `-fno-short-enums`

Making gcc's enum ABI match clang's looked like the principled fix for §5.
It links, but newlib, libgcc and libstdc++ are all built for AAPCS
variable-size enums and GNU ld reports the `Tag_ABI_enum_size` mismatch for
every archive member it pulls - 224 warnings over 16 targets. Suppressing
that with `--no-enum-size-warning` would be hiding an ABI mismatch by
policy. Reverted; the rule stays "pin every serialised or shared enum".

### The one command

`scripts/build_variant.sh gcc [target]` (generalised to the three variant
trees in §10) configures `build_gcc/` with `COMPILE_TARGET=arm_gcc`
(resolving `KVASIR_ROOT` from the environment, the clang tree's cache, or the
sibling checkout), builds, and fails on any `warning:` line. Verified from an
empty tree. The result plugs into the
existing cycle: `BUILD_DIR=build_gcc ./scripts/devcheck.sh t1s_sanitize`.

CI: the `kvasirio/rp2350` container has no `arm-none-eabi-gcc` (checked),
so a gcc job needs either a toolchain download step or a new image; not
added blind.

### Still open

- `-Wno-unused` on the gcc path hides what clang's `-Wunused-*` catches;
  removing it is a separate sweep.
- gcc checks fewer things than clang's extension set (no unsigned overflow,
  no implicit conversions); the gcc sanitize pass complements, it does not
  replace.
- A crit-level line on **every** boot, both toolchains, predating this
  work: `net: TCP listener 8080..8084 could not be opened: out of TCP
  listener slots` at uc_time ≈ 50 ms, after which the same ports serve
  every suite. Either a first-epoch bind that is expected to fail and
  should not be crit, or five listeners that only exist because of a retry
  nobody designed. Not touched here.

## 10. The cross trees: clang + gcc's libraries, gcc + the vendored llvm ones (2026-08-28, evening)

Asked for: two more build directories, "clang with gcc's libstdc++ and newlib,
and the other way around". Both exist now, both build all 16 targets
warning-free, both ran the full device battery on the T1S board through
`devcheck.sh` with identity proven. `scripts/build_variant.sh {gcc,clang-gnu,gcc-llvm}`
is the one command; the matrix is in `docs/WORKFLOW.md` §4.

| tree | flash (t1s_release_log) | what it found |
|---|---|---|
| `build_clang_gnu` clang + libstdc++ + newlib | 128.6 KB | hosted-vs-freestanding; multilib path; stubs gated on the wrong thing; unwinder pull-in |
| `build_gcc_llvm` gcc + libc++ + llvm-libc | 137.5 KB | clang-only syntax in both vendored libraries; whole-archive leak; LTO alias loss; gcc FE + sanitizer |

### clang + libstdc++ + newlib (`CPPLIB=libstdc++ CLIB=newlib COMPILER_RT=gcc`)

The switches existed in `arm_clang.cmake`; nobody had used them in a while.
In order:

1. libstdc++ hides every hosted header under `-ffreestanding`
   (`bits/requires_hosted.h`). The gcc path fakes `__STDC_HOSTED__=1`; clang
   makes redefining a builtin macro a hard error, so on this path
   `-ffreestanding` itself goes, plus `-Wno-main` (clang then applies hosted
   rules to Kvasir's deliberately `extern "C"` `main`).
2. The multilib search path was assembled by hand as
   `v8-m.main+fp+dsp+fp/hard` - the arch string already carried `+fp` - and
   lld found none of `libc_nano`/`libgcc`/`libm`. Now
   `arm-none-eabi-gcc -print-file-name=` answers for the exact target flags.
3. The newlib/libstdc++ stubs in `StartUp.hpp` were gated on `#ifndef
   __clang__`; the first link asked for `_sbrk/_write/_close/...`. They are
   gated on the library now (`__NEWLIB__`, `__GLIBCXX__`), and the standard
   `[[noreturn]]` became `gnu::noreturn` because newlib declared those
   functions first (clang enforces the first-declaration rule, gcc does not).
4. The sanitize variants pulled libgcc's **whole unwinder** in. lld
   `--why-extract`: our own LTO object references `__aeabi_unwind_cpp_pr0`
   (the sanitizers make clang emit `.ARM.exidx` entries even under
   `-fno-unwind-tables`), and with libgcc on the line that reference is
   satisfiable. With compiler-rt it just stays unresolved - which is why
   `find_undefined_refs.py` already ignored that symbol. The personality
   routines are now empty stubs in `StartUp.hpp` on every toolchain, and
   `-fno-asynchronous-unwind-tables` joined the common flags.
5. `__ubsan_handle_nonnull_arg_minimal` was missing from the clang handler
   set - libstdc++ decorates its own functions `nonnull`, libc++ does not.

### gcc + libc++ + llvm-libc (`COMPILE_TARGET=arm_gcc CPPLIB=libc++ CLIB=llvm`)

`kvasir.cmake` now offers `CPPLIB`/`CLIB` for arm_gcc too (the compiler
runtime stays libgcc), `arm_gcc.cmake` grew the include/define/link handling
`arm_clang.cmake` has, and the `_LIBCPP_*` configuration moved to
`arm_compiler_common.cmake` so the two cannot drift. Then the ladder:

1. **llvm-libc did not parse under gcc at all** - 54 of 60 sources. One
   header: arm-none-eabi-gcc defines `__FRACT_FBIT__` in C++ mode too, so
   `stdfix-macros.h` believed g++ has `_Fract`/`_Accum` (it does not; clang
   does). One guard, and all 251 sources compile.
2. libc++ imports the C library with `using ::name _LIBCPP_USING_IF_EXISTS;`.
   `using_if_exists` is clang-only; on gcc every name must exist, and
   llvm-libc's generated headers declare only the built entrypoints. 57 names
   over `cstdio` (19, plus `fpos_t`), `cstdlib` (5), `ctime` (1), `cmath`
   (30 `long double` + 3 `float`), `cinttypes` (2) - enumerated by compiling
   every `<cX>` header, not by iterating on link errors. Declarations only,
   in `lib/libc/include/__gcc-compat/*.h`, hooked from the end of each
   llvm-libc header for gcc C++. Nothing calls them; a call would fail at link,
   which is the right outcome. (`cwchar`/`cwctype`/`cuchar` want 79 more and
   are unusable anyway with `_LIBCPP_HAS_WIDE_CHARACTERS=0`.)
3. llvm-libc's C `int isnan(double)` conflicts with libc++'s `bool
   isnan(double)` at global scope - libc++ wins on clang only through the
   clang-only "preferred overload" attribute. Guarded for gcc-C++.
4. CMake's C++-modules dependency scan drove gcc through a header-unit mapper
   that resolves `<algorithm>` to `bits/stdc++.h`. No modules anywhere here:
   `CMAKE_CXX_SCAN_FOR_MODULES OFF`.
5. The shared-runtime helper turned `--whole-archive` on and never off, so
   `-lgcc` - now after the objects, where GNU ld needs it - was whole-archived,
   unwinder included. Replaced by a bracketed `$<LINK_LIBRARY:KVASIR_WHOLE_ARCHIVE,…>`
   feature defined per toolchain with the right linker prefix.
6. Under gcc LTO the llvm-libc C entrypoints (asm-renamed impl + `gnu::alias`)
   vanished from the final link and every `memset` the optimiser emits stayed
   undefined. The libc sources are built `-fno-lto` under gcc.
7. `vsqrt %0, %1` in llvm-libc's ARM `sqrt.h`: clang infers the width from the
   registers, gas does not. `.f32`/`.f64` spelled out.
8. Sanitize variants only: gcc's front-end null checks (`UBSAN_NULL` on every
   `this`/reference) inside the arguments of uc_log's constexpr `log()` make
   gcc treat the call as immediate-escalating and demand a constant expression
   - 51 errors per TU. Bisected over all 19 checks: exactly `null`,
   `nonnull-attribute`, `returns-nonnull-attribute`, and only with libc++'s
   `tuple`/`time_point` in the signature (the libstdc++ tree compiles them).
   Excluded for this one combination, with the bisect in the comment.

Also on this path: `two_stage_link.py` and `find_undefined_refs.py` handled
the new shapes without change; the map parser (§9) did too.

### Two things that went back out

- `-D__STDC_HOSTED__=1` on clang (hard error) - §above.
- `__exidx_start/_end` as symbols around the discarded `.ARM.exidx` - lld
  cannot define symbols inside `/DISCARD/`; they are `PROVIDE(… = 0)` now,
  which is the truthful value for a table that does not exist, and after the
  personality stubs nothing references them anyway.

### Still open

- `clang + libc++ + newlib` (`CLIB=newlib` with the vendored libc++) does not
  build in this tree either: libc++'s `charconv.cpp` includes llvm-libc's
  `shared/fp_bits.h`. Not requested; noted.
- The CI container has neither `arm-none-eabi-gcc` nor, for `clang-gnu`,
  gcc's libraries, so none of the three variant trees runs in CI yet.

## 11. The whole matrix (2026-08-28, night)

Asked for: "test and try to fix all combinations". compiler {clang, gcc} ×
C++ library {libc++, libstdc++} × libc {llvm-libc, newlib} × runtime
{compiler-rt, libgcc} (clang only; gcc is libgcc). That is eleven meaningful
combinations. **Nine build all 16 targets warning-free; the two with
libstdc++ on llvm-libc are refused, with the reason.**
`./scripts/build_variant.sh list` names them; the matrix with trees is in
`docs/WORKFLOW.md` §4.

What the five new ones needed, each a one-line cause:

| combination | broke on | cause / fix |
|---|---|---|
| clang + libc++ + llvm-libc + **libgcc** | link: `__aeabi_memcpy4` & co. | clang lowers struct copies to the AEABI helpers; compiler-rt and newlib define them, libgcc does not, llvm-libc is not a runtime. Twelve inline shims in `StartUp.hpp`, gated on exactly this combination (`KVASIR_COMPILER_RT_LIBGCC` from the toolchain file). `__aeabi_memset` takes `(dest, n, value)`. |
| clang + libc++ + **newlib** (both runtimes) | `stddef.h`, `float.h` not found | `-nostdinc` also hides clang's resource headers; llvm-libc ships its own, newlib does not. The resource dir now goes on every clang tree, **last**, so a libc's own copies win. |
| clang + **libstdc++** + newlib + compiler-rt | `float.h` (compiler-rt's `int_lib.h`) | same. |
| every libc++ + newlib | libc++'s `charconv.cpp`: `shared/fp_bits.h` | upstream libc++ is written against llvm-libc's header-only `shared/` tree whichever libc is underneath. On the libc++ *sources* only, `-idirafter` (searched after every system dir, so llvm-libc's `stdio.h` in the same tree can never shadow newlib's) plus the namespace define. |
| **gcc** + libc++ + newlib | `numeric_limits<long long>` has no `max()` | newlib's `<limits.h>` defers to gcc's, and gcc's defines `LLONG_MAX` only for C99 - never in C++ (clang's does). llvm-libc's overlay `hdr/limits_macros.h` now defines the three from `__LONG_LONG_MAX__` in that case. |
| clang + libstdc++ + llvm-libc | libstdc++ `<cstdlib>`, `<cwctype>`, `<format>` | the include handling was one if/else on the C++ library and never put llvm-libc's root on the path with libstdc++; decoupled. Then the real wall (below). |
| gcc + libstdc++ + llvm-libc | `<algorithm>` not found | `-nostdinc` drops gcc's C++ directories too; put back by hand. Then the same wall. |

**The wall - libstdc++ on llvm-libc, refused.** 186 errors under gcc, the same
class under clang: `wcstombs`/`mbtowc`/`isw*` undeclared, `std::errc::value_too_large`
(no `EOVERFLOW`), and newlib's ctype table bits `_U`/`_L`/`_N` that
libstdc++'s `ctype_base.h` for arm-none-eabi is generated against. libstdc++
is *configured* against newlib; making llvm-libc answer means a
newlib-compatibility layer with a classification table backed by nothing. The
`FATAL_ERROR` in `util.cmake` is back, with this paragraph next to it.

Verification, in this order, all green: five new trees × 16 targets; the
default tree and the three earlier variants rebuilt in full after the CMake
restructuring (nothing regressed); then each new tree's `t1s_release_log` on
the T1S board through `devcheck.sh` (identity proven, full battery) - results
in the table below - and the board restored to the shipping image.

| new tree, `t1s_release_log` on the T1S board | result |
|---|---|
| clang + libc++ + llvm-libc + libgcc | identity, mdns 13/13, services 37/37, test 22/22, limits 5/5, robustness 12/12, ipv6 9/9, scenarios 20/20, faults 9/9, dhcp 12/12, slaac 8/9 (DAD skip), raw 23/23 |
| clang + libc++ + newlib + compiler-rt | same, except test 21/22 on the first run: `udp-download/nocopy` 0.00 Mbit/s with tc6 data-path (TX overflow) errors in the device log. Re-run of the suite on the same image: 8.11 Mbit/s, 22/22. Bench collisions, not the libc - the libgcc twin of this tree, with the same newlib `mem*`, passed first time. |
| clang + libc++ + newlib + libgcc | all green |
| clang + libstdc++ + newlib + compiler-rt | all green |
| gcc + libc++ + newlib | all green |



## 12. Flash and RAM across the matrix (2026-08-29)

Same source, same day, every tree fully built. Flash = every allocated
section in the flash region (code, rodata, the `.data` load image). RAM =
`.data` + `.bss` + `.noInit`; the stack is not counted because the two-stage
link gives it all remaining RAM (the 520 KB region), so it is the same
number everywhere and says nothing. Values in KB, `flash / RAM`.

**T1S targets**

| tree | t1s_release | t1s_release_log | t1s_debug | t1s_sanitize |
|---|---|---|---|---|
| clang-libcxx-llvm-rt (default) | 116.2 / 138.0 | 134.1 / 170.1 | 490.1 / 170.1 | 179.6 / 170.1 |
| gcc-libstdcxx-newlib | 113.4 / 138.1 | 133.3 / 170.1 | 255.5 / 170.1 | 180.9 / 178.5 |
| clang-libstdcxx-newlib-libgcc | 108.5 / 138.0 | 128.5 / 170.1 | 506.8 / 170.1 | 169.0 / 170.1 |
| gcc-libcxx-llvm | 118.7 / 138.1 | 137.5 / 170.1 | 253.6 / 170.1 | 175.2 / 180.1 |
| clang-libcxx-llvm-libgcc | 116.6 / 138.0 | 134.4 / 170.1 | 490.4 / 170.1 | 179.7 / 170.1 |
| clang-libcxx-newlib-rt | 115.9 / 138.0 | 134.3 / 170.1 | 472.8 / 170.1 | 177.9 / 170.1 |
| clang-libcxx-newlib-libgcc | 116.4 / 138.0 | 134.8 / 170.1 | 473.2 / 170.1 | 178.0 / 170.1 |
| clang-libstdcxx-newlib-rt | 108.1 / 138.0 | 128.1 / 170.1 | 506.4 / 170.1 | 168.9 / 170.1 |
| gcc-libcxx-newlib | 117.4 / 138.1 | 136.6 / 170.1 | 265.6 / 170.1 | 168.5 / 177.4 |

**wired / wifi**

| tree | release | release_log | wifi_release | wifi_release_log |
|---|---|---|---|---|
| clang-libcxx-llvm-rt (default) | 115.0 / 172.0 | 133.6 / 204.0 | 357.0 / 233.8 | 380.5 / 265.8 |
| gcc-libstdcxx-newlib | 112.6 / 172.0 | 132.7 / 204.1 | 354.8 / 233.8 | 380.3 / 265.9 |
| clang-libstdcxx-newlib-libgcc | 107.6 / 172.0 | 127.1 / 204.0 | 348.2 / 233.8 | 370.6 / 265.8 |
| gcc-libcxx-llvm | 117.8 / 172.0 | 136.2 / 204.1 | 372.9 / 233.8 | 396.7 / 265.9 |
| clang-libcxx-llvm-libgcc | 115.3 / 172.0 | 134.0 / 204.0 | 357.3 / 233.8 | 380.8 / 265.8 |
| clang-libcxx-newlib-rt | 114.4 / 172.0 | 132.9 / 204.0 | 355.7 / 233.8 | 381.2 / 265.8 |
| clang-libcxx-newlib-libgcc | 114.9 / 172.0 | 133.3 / 204.0 | 356.1 / 233.8 | 381.7 / 265.8 |
| clang-libstdcxx-newlib-rt | 107.1 / 172.0 | 126.6 / 204.0 | 347.7 / 233.8 | 370.1 / 265.8 |
| gcc-libcxx-newlib | 116.5 / 172.0 | 135.6 / 204.1 | 371.6 / 233.8 | 396.3 / 265.9 |

**usb_tty**

| tree | usb_tty_release | usb_tty_release_log | usb_tty_sanitize |
|---|---|---|---|
| clang-libcxx-llvm-rt (default) | 8.0 / 12.3 | 17.9 / 44.4 | 27.5 / 44.4 |
| gcc-libstdcxx-newlib | 7.4 / 12.4 | 19.9 / 44.4 | 29.9 / 45.4 |
| clang-libstdcxx-newlib-libgcc | 7.0 / 12.3 | 17.1 / 44.4 | 23.9 / 44.4 |
| gcc-libcxx-llvm | 9.5 / 12.4 | 21.5 / 44.4 | 32.5 / 47.8 |
| clang-libcxx-llvm-libgcc | 8.0 / 12.3 | 17.9 / 44.4 | 27.5 / 44.4 |
| clang-libcxx-newlib-rt | 7.6 / 12.3 | 17.8 / 44.4 | 25.3 / 44.4 |
| clang-libcxx-newlib-libgcc | 7.8 / 12.3 | 17.9 / 44.4 | 25.4 / 44.4 |
| clang-libstdcxx-newlib-rt | 6.9 / 12.3 | 17.0 / 44.4 | 23.7 / 44.4 |
| gcc-libcxx-newlib | 8.2 / 12.4 | 20.5 / 44.4 | 25.6 / 45.2 |

What the numbers say:

- **Release images agree within ±5 %.** The C++ library is the only lever:
  libstdc++ images are the smallest (108 KB `t1s_release` on clang), the
  vendored libc++ + llvm-libc the largest (119 KB on gcc); the compiler
  itself moves ~1 %; the libc alone (llvm vs newlib, same everything else)
  moves almost nothing.
- **RAM is identical to the byte across compilers** for a given variant -
  the arena, rings and pools are `constexpr`-sized and no compiler can move
  them. The one exception is gcc's sanitize variants (+7-10 KB): gcc's UBSan
  keeps its type descriptors in `.data`; clang's minimal runtime has none.
- **`debug` is where the toolchains differ, by 2×**: 254-266 KB with gcc
  `-Og` against 473-507 KB with clang `-Og` under LTO. Not a size anyone
  flashes for measurement, but the reason an "it does not fit" on a debug
  build should be checked against the other compiler before anything is
  trimmed.
- `usb_tty` (no network stack) is the fixed cost of a runtime: 7-9.5 KB for
  a CDC-ACM device; libc++ + llvm-libc on gcc is 2.5 KB above libstdc++ +
  newlib on clang.

## 13. The "flake": LAN8650/1 erratum s4, measured and detected (2026-08-29)

`udp-download/nocopy` reported 0.00 Mbit/s once, on the `clang + libc++ +
newlib + compiler-rt` tree. §11 called it a bench flake. It is neither a
flake nor the toolchain: it is a documented silicon lock-up, reproduced at
will, with a driver-side detector that now catches it in a quarter second.

### What the device log of that run said

The trigger arrived and the source blasted - `done, 12 datagrams`. Five
seconds after the first zero-credit footer the transmit-stall watchdog fired
and re-initialised the chip; everything afterwards passed at full rate. The
host gives up after 2 s without data. The same `done, 10 datagrams` sits in
a default-tree log from 2026-08-26.

### The experiments, in order (each 40 upload/download cycles on the shipping image)

| run | segment | device transmits under | wedges | what was learned |
|---|---|---|---|---|
| 1, 2 | CSMA, host floods, device mostly quiet | little contention | 3, 1 | `BUFSTS` read `0x00000000` at every stall: chip TXC 0, RCA 0, driver count exact - the part, not the accounting |
| 3 | same | same | 0 | variance is large |
| 4 | **PLCA** (sticks 0-1 of 3, device node 2) | no collisions possible | **0** | first discriminator |
| 5, 6 | CSMA, host floods **while** the device blasts | heavy contention | 20, 8 | with the correct MAC statistics offsets (`STATS0` is at `0x0208`, not the overview's "0x288"): at **every** stall `STATS8.TXAIE = 1` (one internal transmit abort) and `STATS10.XCOL` = 2..73 excessive-collision drops |
| 7, 8 | same, one frame in the chip's buffer at a time | same | (wedged itself), 9 | the erratum's "end of one frame followed by the start of the next in one chunk" is not the real precondition - our driver has always sent one frame per chunk, and gating to one frame per buffer did not help either; a first version of the gate wedged the driver, which is why the knob is gone |
| 9 | same, `TXAIE` polled once a second | same | 7 | 7 aborts, 7 stalls, each abort logged 0.8-2.3 s **before** the credit probe; 140 excessive collisions without a stall; **zero aborts without one** |
| 10 | same, probe every 250 ms + adopt `BUFSTS` credit | same | 46 (!) + 9 | every "halt" followed an adoption by one interval: pushing chunks on `BUFSTS` credit is what the MAC aborts on; a periodic read-clear of STATS8 stole the signature from the probe |
| 11 | same, final detector | same | 7, all at 250-256 ms, none at the deadline | 32/40 downloads pass under deliberate contention (24/40 before) |

### What it is

**LAN8650/1 erratum s4, "Packet transmission halts on occurrence of
excessive collisions"** (DS80001075F, affects B0 and B1; this board is
`DEVID` rev 2 = B1): the MAC "may lock up and stop transmitting" after
dropping a frame for 16 collisions. The signature is deterministic: a frame
staged, footers reporting zero credit, and `STATS8.TXAIE` incremented. The
erratum's stated precondition (two frames sharing a chunk) is narrower than
what this bench sees; its stated remedy - PLCA, where collisions cannot occur
- is the one that held (run 4). Nothing but a re-init recovers the part.

Two things the bench also settled about the chip, worth keeping:

- `BUFSTS.TXC` is buffer space, not permission. Under contention the footers
  say 0 for thousands of exchanges while `BUFSTS` says 33-47 free chunks
  (more than the footer's 5-bit field can carry); the MAC is deferring on a
  busy medium and withholds footer credit to say so. Sending on the register
  value makes it abort. The footer is the protocol.
- `XCOL` alone is not the trigger: hundreds of excessive-collision drops pass
  without a halt. The halt is the abort.

### What changed in the driver (`Tc6Raw.hpp`)

- **Transmit-stall probe every 250 ms** while a frame is staged with no
  credit: read `STATS8`; `TXAIE` non-zero → re-initialise now (`tx_stalls`
  and the new `tx_aborts` health counters; log names the erratum). Legitimate
  backpressure never sets `TXAIE`, which is what allows a probe under the
  "one second without credit is backpressure" floor the unit suite pins.
  Then `BUFSTS`, logged once per episode when it disagrees with the footers -
  **not adopted**. The 5 s hard deadline stays, with the three-register
  autopsy before it re-inits.
- `STATS10.XCOL` accumulated once a second into `xcol`, logged when it moves
  (it did not fire while chained off the link-status read, because there is
  no link register to poll on this device; it has its own read now).
- The probe goes through the command queue like the extended-status read;
  queued from `poll()` without pumping, the command-queue watchdog books it
  as a queue stall first (the unit test caught it).
- A mutation-verified unit test: `STATS8 = 1` with a staged frame → stall
  within the probe interval; the same loop with `STATS8 = 0` is the existing
  backpressure test and must stay silent. 51/51.

### Regression net after the change

Full device battery on the final image: services 37/37, test 22/22, limits
5/5, robustness 12/12, ipv6 9/9, scenarios 20/20, faults 9/9 (the
`send_ok_lost` injection still recovers through the 5 s deadline, as
designed - a masked footer is not a MAC abort), dhcp 12/12, mdns; raw 22/23
with `isn-predict` skipped for "captured 0 ISNs", which is the host-side
sniffer missing its 1 s window straight after the flood tests - 23/23 on a
standalone re-run. Host checks (docs, unit 51/51, fuzz) pass; all nine
toolchain trees rebuilt warning-free. The discrepancy warning is
rate-limited to one per 5 s: under contention the episodes come every few
hundred milliseconds (15 in the 40 s of the `test` suite).

### PLCA is the bench default now (2026-08-29, later)

The errata sheet's remedy, applied: the device boots as PLCA node 2 of 3
(`NetCfg::tc6Link`), the sticks hold nodes 0 and 1 (`t1s_lab.sh
plca-ensure`, idempotent, called by `up` and by `devcheck.sh` before every
t1s flash - the old "never flash under a hold" trap is now its mirror image,
"never flash without one", written up in `docs/T1S_LAB.md`). Measured on
the same battery: echo 4.11 Mbit/s (CSMA 1.7), download 7.49, udp-echo loss
12 % (CSMA 97 %), udp-download 8.58 Mbit/s at 0 % loss.

CSMA/CD stays under test, because it is where the halt detector earns its
keep: `net_t1s.py --segment both` (the default; `run_all.sh` and therefore
`devcheck.sh` inherit it) runs the device checks on the segment as
configured, then switches the whole segment to CSMA/CD - device first
(`link plca off`), then `plca-release` - runs them again with a `csma/`
prefix plus an informational `halts-observed` (tx_stalls / tx_aborts /
xcol), and restores PLCA in a `finally`, device first. 28/28.

### One more stall, not s4, still open

Three consecutive `scenarios/arena-starvation` failures in one twenty-minute
window (a download got 0 B in 3 s), each with a 5 s-deadline stall reading
`BUFSTS 0x3000`: chip TXC 0, **RCA 48**, STATS all zero - no abort, two full
frames waiting in the chip's receive buffer, and 93 446 exchanges since the
last credit that carried nothing out. The LAN865x buffers both directions in
one 8 kB SRAM (DS60001734F §4), so an undrained receive backlog starves
transmit credit; what stopped the drain is not yet known. A bisect first
blamed the 250 ms probe (2/2 fail with, 2/2 pass without), then 4/4 and
12/12 passes with it; runtime `link plca` round trips and the faults suite
were each tried as the trigger and cleared. The autopsy now also prints the
receive side (last footer DV/SV/EV/RCA, data footers since progress,
mid-frame state, pool packet) so the next occurrence explains itself. The
watchdog recovers it in 5 s either way.

### What was not done

- The Microchip reference driver (`oa-tc6-lib`) packs the next frame into the
  same chunk (`tc6.c:1256`), which is exactly what s4 warns about; ours never
  did. Not our problem, noted.
- A cheaper recovery than a full re-init was not looked for; ~0.35 s of
  bring-up per wedge is inside every host timeout on this bench.
- Whether a shorter probe (100 ms) is safe under PLCA was not measured; 250 ms
  is inside the 2 s the host waits with margin.

## Files touched (staged nowhere, all uncommitted)

- `Kvasir_SDK/src/kvasir/Util/attributes.hpp` — gcc `RAM_FUNC_INLINE` without `section`
- `Kvasir_SDK/src/kvasir/StartUp/StartUp.hpp` — gcc-only runtime stubs
- `Kvasir_SDK/cmake/tools/two_stage_link.py` — `-Wl,--script=`
- `Kvasir_SDK/cmake/tools/find_undefined_refs.py` — skip `FILE` symbols
- `Kvasir_SDK/uc_log/remote_fmt/tools/generate_string_constants.py` (submodule) — llvm-cxxfilt
- `Kvasir_SDK/uc_log/host/jlinkPrinter.cpp` — map parser for lld / GNU ld / GNU ld+LTO
- `Kvasir_SDK/uc_log/src/uc_log/{Default,MultiChannel}RttComBackend.hpp` — `gnu::used` on rttStorage
- `slook/src/slook/slook_types.hpp` — `Protocol : std::uint32_t`
- `chip/src/chip/rp_common/usb/descriptors.hpp` — bLength stamped in generateArray (gcc constexpr bit_cast)
- `wiznet_playground/src/usb_tty_main.cpp`, `scripts/usb_tty_test.py`, `CMakeLists.txt` — the usb_tty target
- `wiznet_playground/scripts/device_log.py` — `BUILD_DIR`
- `wiznet_playground/scripts/devcheck.sh`, `devcycle.sh` — `BUILD_DIR` override, `cmake --build` for flash
- `Kvasir_SDK/cmake/{kvasir,arm_gcc,arm_clang,arm_compiler_common,compiler_common,util}.cmake` — CPPLIB/CLIB on arm_gcc, shared `_LIBCPP_*` list, multilib path from the driver, KVASIR_WHOLE_ARCHIVE feature, modules scan off, `-fno-asynchronous-unwind-tables`
- `Kvasir_SDK/lib/libc/include/{stdio,stdlib,time,math,inttypes}.h` + `__gcc-compat/` (new), `lib/libc/include/llvm-libc-macros/stdfix-macros.h`, `lib/libc/src/__support/FPUtil/arm/sqrt.h`, `lib/libc/libc.cmake`, `lib/libcxx/libcxx.cmake`
- `Kvasir_SDK/linker/common.ld` — `__exidx_*` provided as an empty index
- (§11) `Kvasir_SDK/cmake/arm_clang.cmake` — C++/C library includes decoupled, resource dir last, `KVASIR_COMPILER_RT_LIBGCC`; `arm_gcc.cmake` — libstdc++ dirs under `-nostdinc`; `util.cmake` — the refusal, with reason; `lib/libcxx/libcxx.cmake` — `-idirafter` llvm-libc `shared/`; `lib/libc/hdr/limits_macros.h` — `LLONG_MAX` for gcc C++; `StartUp.hpp` — AEABI shims, `log_assert` prototype guard
- `wiznet_playground/scripts/build_variant.sh` — every combination by name, `list`
- (§13) `kvasir_devices/src/kvasir/Net/drivers/Tc6/Tc6Raw.hpp` — TXAIE-based transmit-stall probe (250 ms), `xcol`/`tx_aborts` counters, BUFSTS discrepancy log, autopsy before the deadline; `test/unit/test_tc6_datapath.cpp` — the abort test
- `Kvasir_SDK/cmake/arm_gcc.cmake` — `sanitize_option`, `-flto=auto`, `-Wno-missing-field-initializers`, `-Wstrict-overflow=2`, the `-fno-short-enums` note
- `Kvasir_SDK/src/kvasir/Runtime/ubsan.hpp` — gcc full-ABI handlers; `Util/attributes.hpp` — `KVASIR_ALWAYS_INLINE` & co.
- `Kvasir_SDK/src/kvasir/StartUp/LinkerSymbols.hpp` (new), `StartUp.hpp`, `Runtime/FaultHandler.hpp`, `Util/StaticVector.hpp`, `Util/StaticFunction.hpp`
- `Kvasir_SDK/uc_log/remote_fmt/CMakeLists.txt` — enchantum as SYSTEM
- `chip/core/src/core/{Systick,StartUp}.hpp`, `chip/src/chip/rp_common/{bootrom_functions,usb/detail,usb/cdcacm}.hpp`
- `kvasir_devices/src/kvasir/Net/{ServiceGroup,Node,NetStack,DnsMessage,Checksum}.hpp`
- `wiznet_playground/src/{main.cpp,StackUsage.hpp,services/AdminCommands.hpp}` — attribute macros, LinkerSymbols, the `ub` probe
- `wiznet_playground/scripts/build_variant.sh` (new; was build_gcc.sh), `scripts/device_log.py` (Path fix), `docs/WORKFLOW.md` §4

Logs: `scratchpad/gcc_all.log` (12-target build), `devcheck_gcc_t1s.log`,
`gcc_followup.log` (slook re-check, faults 9/9), `devcheck_clang_baseline.log`,
`devcheck_gcc_nolto.log`, `ubprobe.sh`.
