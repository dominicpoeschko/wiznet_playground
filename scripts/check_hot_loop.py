#!/usr/bin/env python3
"""Does the network loop of an image still run from RAM whole - the services pass inside it?

    ./scripts/check_hot_loop.py --objdump llvm-objdump build/release_log.elf ...
    ./scripts/check_hot_loop.py --self-test

`netMain` (src/NetMain.hpp) is KVASIR_HOT_FUNC: with an image's HOT_FUNCS ram it runs from RAM, with every pass the
compiler inlined into it (CMakeLists.txt: TCP +3.5-7 % for it). A pass the inliner leaves out of line is a function of
its own, and one without KVASIR_HOT_FUNC/NET_HOT lands in flash - the loop then calls out of RAM into it each turn and
nothing says so: the build is warning-free and the image runs, a little slower. It happened to the stack's services
pass (`HostServices::service`, ~9 KiB in a release_log image): the mDNS querier made it too large for the inliner, and
.data shrank while .text grew. This check is run after the link of every image whose loop is in RAM (CMakeLists.txt,
POST_BUILD) and fails the build:

  - the image has its `netMain`, and outside the flash code section `.text` (its HOT_FUNCS ram took);
  - none of the passes netMain is built from - the Node's poll, the service group's poll and the host services'
    pass (PASSES below) - is a function of its own anywhere but in netMain's section: inlined into netMain (no symbol)
    or a RAM function of its own (NET_HOT) are both fine, a flash copy is not.

What it reads: the symbol table, demangled (`objdump -t -C`: address, section and name of every function).
Exit status 0 if every image passes, 1 if one does not, 2 on a usage error or an image it cannot read.
"""

import argparse
import subprocess
import sys

# The passes of netMain's loop, as (the class template, the member): Kvasir::Net's Node::poll() -> ServiceGroup::poll()
# -> HostServices::service() (kvasir_devices src/kvasir/Net/Node.hpp, ServiceGroup.hpp, HostServices.hpp).
PASSES = (
    ("Kvasir::Net::Node<", "poll"),
    ("Kvasir::Net::ServiceGroup<", "poll"),
    ("Kvasir::Net::HostServices<", "service"),
)
LOOP = "void netMain<"
FLASH_CODE = ".text"


def member_of(name, klass):
    """The member name of `klass<...>::member(...)` when `name` is a member function of that class template (its
    template arguments balanced), else None. A name that only MENTIONS the class in its arguments is not one."""
    if not name.startswith(klass):
        return None
    depth, i = 1, len(klass)
    while i < len(name) and depth:
        depth += {"<": 1, ">": -1}.get(name[i], 0)
        i += 1
    # Unbalanced, the walk ends at the end of the name, where no "::" follows.
    if not name.startswith("::", i):
        return None
    rest = name[i + 2:]
    return rest.split("(", 1)[0] if "(" in rest else None


def functions(table):
    """(section, size, name) of every function symbol of `objdump -t -C` output: `addr flags F section size name`."""
    for line in table.splitlines():
        # The flag columns are seven characters, blanks where a flag is not set ("l     F"): split at the function
        # flag, which comes right before the section, rather than at blanks.
        if " F " not in line:
            continue
        parts = line.split(" F ", 1)[1].split(None, 2)
        if len(parts) < 3:
            continue
        section, size, demangled = parts
        try:
            yield section, int(size, 16), demangled
        except ValueError:
            continue


def check(table):
    """The problems of one image's symbol table: [] when its loop runs from RAM with every pass inside."""
    syms = list(functions(table))
    loops = [(section, size)
             for section, size, name in syms if name.startswith(LOOP)]
    if not loops:
        return ["no netMain: not a network image of this repository (or its symbols are stripped)"]
    section = loops[0][0]
    problems = []
    if section == FLASH_CODE:
        problems.append(
            f"netMain is in {FLASH_CODE}: the image does not run its loop from RAM (HOT_FUNCS ram?)")
    for klass, member in PASSES:
        for where, size, name in syms:
            if member_of(name, klass) == member and where != section:
                problems.append(f"{klass}...>::{member} is a function of its own in {where} ({size} B), "
                                f"outside netMain's {section}: the loop calls out of RAM for it each turn")
    return problems


def symbol_table(objdump, elf):
    got = subprocess.run([objdump, "-t", "-C", elf],
                         capture_output=True, text=True)
    if got.returncode != 0:
        raise OSError(
            f"{objdump} -t -C {elf}: {got.stderr.strip() or got.returncode}")
    return got.stdout


def self_test():
    """The reading of made-up symbol tables, in `llvm-objdump -t -C`'s columns."""
    def row(addr, section, size, name):
        return f"{addr:08x} l     F {section}\t{size:08x} {name}"

    loop = "void netMain<AdcSampler<X>>(AdcSampler<X>&)"
    host = "Kvasir::Net::HostServices<W5500Raw<Clock, Spi<A, B>>>::service(Kvasir::Net::Tick<Clock> const&)"
    node = "Kvasir::Net::Node<W5500Raw<Clock>>::poll()"
    group = "Kvasir::Net::ServiceGroup<Kvasir::Net::Node<W5500Raw<Clock>>, Echo>::poll()"
    # Named after HostServices in its arguments only - a command of the application, in flash: no pass.
    mention = "ServicesCommand<W5500Raw<Clock>, Kvasir::Net::HostServices<W5500Raw<Clock>>>::service(Tick const&)"
    helper = "Kvasir::Net::HostServices<W5500Raw<Clock>>::pointResolver()"
    thunk = "void Kvasir::Net::FunctionRef<Mode ()>::bind<void netMain<X>(X&)::'lambda'()>(void*)"
    cases = [
        ("inlined, in RAM", [row(0x2003ecfc, ".data", 0x53cc, loop), row(0x10016736, ".text", 0x36, mention),
                             row(0x1000c4b8, ".text", 0x16c, helper), row(0x10001000, ".text", 0x40, thunk)], 0),
        ("the services pass out of line, in flash", [row(0x2003ecfc, ".data", 0x53cc, loop),
                                                     row(0x1000a05c, ".text", 0x2300, host)], 1),
        ("the node's poll out of line, in flash", [row(0x2003ecfc, ".data", 0x53cc, loop),
                                                   row(0x10002000, ".text", 0x80, node)], 1),
        ("the group's poll out of line, in flash", [row(0x2003ecfc, ".data", 0x53cc, loop),
                                                    row(0x10002000, ".text", 0x80, group)], 1),
        ("a pass of its own, in RAM (NET_HOT)", [row(0x2003ecfc, ".data", 0x53cc, loop),
                                                 row(0x20040000, ".data", 0x2300, host)], 0),
        ("the loop itself in flash", [
         row(0x10003000, ".text", 0x53cc, loop)], 1),
        ("no loop", [row(0x10003000, ".text", 0x10, helper)], 1),
    ]
    failed = 0
    for what, rows, want in cases:
        problems = check("\n".join(["", "SYMBOL TABLE:"] + rows + [""]))
        if len(problems) != want:
            failed += 1
            print(
                f"check_hot_loop self-test: {what}: {len(problems)} problem(s), want {want}: {problems}")
    assert member_of(mention, "Kvasir::Net::HostServices<") is None
    assert member_of(host, "Kvasir::Net::HostServices<") == "service"
    print(
        f"check_hot_loop self-test: {len(cases) - failed}/{len(cases)} passed")
    return 1 if failed else 0


def main():
    p = argparse.ArgumentParser(
        description="the network loop of an image runs from RAM, its passes inside")
    p.add_argument("elf", nargs="*", help="linked images (.elf, with symbols)")
    p.add_argument("--objdump", default="llvm-objdump",
                   help="an objdump that reads the images (-t -C)")
    p.add_argument("--self-test", action="store_true",
                   help="the reading of made-up symbol tables")
    args = p.parse_args()
    if args.self_test:
        return self_test()
    if not args.elf:
        p.error("no image given")
    status = 0
    for elf in args.elf:
        try:
            problems = check(symbol_table(args.objdump, elf))
        except OSError as error:
            print(f"check_hot_loop: {error}", file=sys.stderr)
            return 2
        for problem in problems:
            print(f"check_hot_loop: {elf}: {problem}", file=sys.stderr)
        status = 1 if problems else status
    return status


if __name__ == "__main__":
    sys.exit(main())
