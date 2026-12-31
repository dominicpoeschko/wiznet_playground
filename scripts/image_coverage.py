#!/usr/bin/env python3
"""Which images of this repository were ever judged - and which never were.

    ./scripts/image_coverage.py                  # every image, what judges it; the never-judged ones first
    ./scripts/image_coverage.py --build build_gcc --build build
    ./scripts/image_coverage.py --self-test      # no tree: the readings against made-up files

An image nobody runs a battery on is a configuration nobody tests, and a green devcheck of one image says nothing
about its neighbours: the dual-core image went months without a battery (B096 in plans/net_test_strategy), and the
wired image's devcheck "case" was the `*)` every target without one of its own fell into. This lists:

- every image CMakeLists.txt makes: each `kvasir_executable_variants(<base> ...)` call, one image a variant (the SDK's
  default four, Kvasir_SDK cmake/kvasir_variants.cmake KVASIR_VARIANTS, unless the call names VARIANTS; one more with
  COVERAGE), and every name in a `foreach(<var> ...)` list - each of the two that the other lacks is said;
- the branch of devcheck.sh's `board_of` case each one takes: a pattern of its own (`t1s_*`, `dual_release`), or the
  `*)` that refuses a target no case names - where devcheck looks for the board, not whether it ever ran there
  (devcheck keeps no record);
- its soak records: `<build>/soak/*/config.json`, the image named by the `build` line the device reported when the
  soak began (soak.py writes it), and how many suite runs the record holds (results.jsonl);
- its printer logs, `<build>/rtt_log/<image>/*.rttlog`: the image ran on a board under a printer - not a verdict.

Never judged: no soak record with a run in it - the one verdict of an image this tree keeps. They are printed first,
`*_sanitize`, `dual_*` and `usb_tty_*` before the rest (the sanitizer image is the one that can report undefined
behaviour; the other two are the images that went longest without a battery). The exit status is 0, or 2 when a file
could not be read as expected: this is a report, not a gate - devcheck.sh itself refuses an image without a case.
"""
import argparse
import fnmatch
import json
import pathlib
import re
import sys
import tempfile

REPO = pathlib.Path(__file__).resolve().parent.parent

# Kvasir_SDK cmake/kvasir_variants.cmake: set(KVASIR_VARIANTS debug release release_log sanitize) - what
# kvasir_executable_variants makes without VARIANTS.
DEFAULT_VARIANTS = ("debug", "release", "release_log", "sanitize")


def cmake_calls(text, command):
    """The argument tokens of every `command(...)` in a CMake file: comments taken out, quotes kept off."""
    text = re.sub(r'#[^\n]*', '', text)
    calls = []
    for match in re.finditer(rf'\b{re.escape(command)}\s*\(', text):
        depth, index = 1, match.end()
        while depth and index < len(text):
            depth += {'(': 1, ')': -1}.get(text[index], 0)
            index += 1
        body = text[match.end():index - 1]
        calls.append([token[1:-1] if token.startswith('"') else token
                      for token in re.findall(r'"[^"]*"|[^\s"]+', body)])
    return calls


def images_of(cmake_text):
    """({image: how it is made}, [what does not add up]) of a CMakeLists.txt."""
    made = {}
    for tokens in cmake_calls(cmake_text, 'kvasir_executable_variants'):
        if not tokens:
            continue
        base, rest = tokens[0], tokens[1:]
        variants = list(DEFAULT_VARIANTS)
        if 'VARIANTS' in rest:
            after = rest[rest.index('VARIANTS') + 1:]
            variants = []
            for token in after:
                if token not in DEFAULT_VARIANTS:
                    break
                variants.append(token)
        if 'COVERAGE' in rest:
            variants.append('coverage')
        for variant in variants:
            made[f'{base}_{variant}' if base else variant] = f'kvasir_executable_variants("{base}")'
    listed = set()
    for tokens in cmake_calls(cmake_text, 'foreach'):
        names = tokens[1:]
        if names[:1] == ['IN'] and names[1:2] == ['ITEMS']:
            names = names[2:]
        elif names[:1] == ['IN']:
            continue   # IN LISTS / ZIP_LISTS: names of variables, not of targets
        listed.update(name for name in names if re.fullmatch(
            r'[A-Za-z0-9_]+', name))
    notes = [f'{name}: named in a foreach list, made by no kvasir_executable_variants call'
             for name in sorted(listed - set(made))]
    for name in sorted(listed - set(made)):
        made[name] = 'a foreach list only'
    return made, notes


def devcheck_patterns(script_text):
    """The patterns of the `case "$1" in` in devcheck.sh's board_of(), in order."""
    # the definition, not a mention of it in a comment above
    start = re.search(r'^\s*board_of\(\)\s*\{', script_text, re.M)
    if not start:
        return []
    lines = script_text[start.start():].splitlines()
    patterns, depth = [], 0
    for line in lines:
        stripped = line.strip()
        if stripped.startswith('#'):
            continue
        if re.match(r'case\s.*\sin$', stripped):
            depth += 1
            continue
        if stripped == 'esac':
            depth -= 1
            if depth == 0:
                break
            continue
        # an item: `t1s_*)`, `wifi_*) name=... ;;`, `a | b)` - words without `=` or `$` before the `)`
        item = re.match(
            r'([^\s()|=$]+(?:\s*\|\s*[^\s()|=$]+)*)\s*\)', stripped)
        if depth == 1 and item:
            patterns.extend(word.strip() for word in item.group(1).split('|'))
    return patterns


def devcheck_case(image, patterns):
    """The first pattern that takes `image`, and whether it is one of its own (not the catch-all, which refuses)."""
    for pattern in patterns:
        if fnmatch.fnmatchcase(image, pattern):
            return pattern, pattern != '*'
    return None, False


def soak_records(build):
    """{image: [(record directory name, suite runs in it)]} of `<build>/soak`."""
    records = {}
    for config in sorted((build / 'soak').glob('*/config.json')):
        try:
            status = json.loads(config.read_text()).get(
                'device', {}).get('status', '')
        except (OSError, ValueError):
            continue
        # "build rp2350_template(0.1.0+84b378c.dirty 2026-12-02 15:53:53 ch390_sanitize/size Clang-23.1.5)"
        named = re.search(
            r'^build .*\s([A-Za-z0-9_]+)/[A-Za-z0-9_]+\s', status, re.M)
        if not named:
            continue
        runs = 0
        try:
            with open(config.parent / 'results.jsonl') as results:
                runs = sum(1 for line in results if '"kind": "run"' in line)
        except OSError:
            pass
        records.setdefault(named.group(1), []).append(
            (config.parent.name, runs))
    return records


def printer_logs(build, image):
    """(how many, the newest) of the printer's logs of `image` under `build`."""
    logs = sorted(path.name for path in (
        build / 'rtt_log' / image).glob('*.rttlog'))
    return len(logs), (logs[-1][:10] if logs else '')


def order(image):
    """The never-judged ones that matter most first: the sanitizer images, then dual_* and usb_tty_*."""
    if image == 'sanitize' or image.endswith('_sanitize'):
        return 0, image
    if image.startswith('dual_'):
        return 1, image
    if image.startswith('usb_tty_'):
        return 2, image
    return 3, image


def report(repo, builds, out=sys.stdout):
    """Print the table; the never-judged images, in the order printed."""
    try:
        made, notes = images_of((repo / 'CMakeLists.txt').read_text())
        patterns = devcheck_patterns(
            (repo / 'scripts' / 'devcheck.sh').read_text())
    except OSError as error:
        print(f'image_coverage: {error}', file=sys.stderr)
        return None
    if not made or not patterns:
        print('image_coverage: no image in CMakeLists.txt or no case in devcheck.sh board_address()',
              file=sys.stderr)
        return None
    soaks, logs = {}, {}
    for build in builds:
        for image, found in soak_records(build).items():
            soaks.setdefault(image, []).extend(found)
        for image in made:
            count, newest = printer_logs(build, image)
            had = logs.get(image, (0, ''))
            logs[image] = (had[0] + count, max(had[1], newest))
    rows = []
    for image in made:
        pattern, own = devcheck_case(image, patterns)
        judged_soaks = [(name, runs)
                        for name, runs in soaks.get(image, []) if runs]
        case = f'own case {pattern})' if own else 'refused, no case' if pattern else 'no case'

        soak = (f'{len(judged_soaks)} soak(s), {sum(runs for _, runs in judged_soaks)} suite runs, last '
                f'{max(name for name, _ in judged_soaks)[:15]}' if judged_soaks else 'no soak record')
        count, newest = logs.get(image, (0, ''))
        board = f'{count} printer logs, last {newest}' if count else 'no printer log'
        # A case of its own is where devcheck would look for the board, not a run there: no verdict.
        rows.append((image, bool(judged_soaks), case, soak, board))
    never = sorted(
        (row for row in rows if not row[1]), key=lambda row: order(row[0]))
    judged = sorted(
        (row for row in rows if row[1]), key=lambda row: order(row[0]))
    print(f'{len(made)} images in CMakeLists.txt; devcheck.sh board_of() cases: {", ".join(patterns)}; '
          f'soak records under {", ".join(str(build / "soak") for build in builds)}', file=out)
    for note in notes:
        print(f'  note: {note}', file=out)
    print(
        f'\nnever judged - no soak record with a run ({len(never)}):', file=out)
    for image, _, case, soak, board in never:
        print(f'  {image:22} devcheck: {case:24} {soak:48} {board}', file=out)
    print(f'\njudged - a soak record with a run ({len(judged)}):', file=out)
    for image, _, case, soak, board in judged:
        print(f'  {image:22} devcheck: {case:24} {soak:48} {board}', file=out)
    return [row[0] for row in never]


def self_test():
    failures = []

    def expect(what, got, wanted):
        if got != wanted:
            failures.append(f'{what}: {got!r}, expected {wanted!r}')

    cmake = '''
kvasir_executable_variants(
    ""          # the wired image
    SOURCES src/main.cpp)
kvasir_executable_variants("radio" SOURCES src/main.cpp VARIANTS release sanitize COVERAGE)
kvasir_executable_variants(
    "dual"
    SOURCES
    src/main.cpp)
foreach(t radio_release radio_sanitize)
    target_compile_definitions(${t} PRIVATE USE_RADIO=1)
endforeach()
foreach(t IN ITEMS ghost_release)
endforeach()
foreach(name IN LISTS SOMETHING)
endforeach()
'''
    made, notes = images_of(cmake)
    expect('the images', sorted(made), sorted(['debug', 'release', 'release_log', 'sanitize', 'radio_release',
                                               'radio_sanitize', 'radio_coverage', 'dual_debug', 'dual_release',
                                               'dual_release_log', 'dual_sanitize', 'ghost_release']))
    expect('what does not add up', notes,
           ['ghost_release: named in a foreach list, made by no kvasir_executable_variants call'])

    devcheck = '''
    # board_of() below says which board each image runs on.
    case "$TARGET" in
    radio_*) BOARD_MAC=x ;;
    esac
    board_of() {
        case "$1" in
        radio_* | ghost_*)
            echo "radio radio"
            ;;
        # a comment) that looks like an item
        dual_debug) echo "w5500 dual" ;;
        *)
            echo "no board for target '$1'" >&2
            return 1
            ;;
        esac
        case "$1" in
        usb_*) never=read ;;
        esac
    }
'''
    patterns = devcheck_patterns(devcheck)
    expect('the cases of board_of', patterns, [
           'radio_*', 'ghost_*', 'dual_debug', '*'])
    expect('a pattern of its own', devcheck_case(
        'radio_sanitize', patterns), ('radio_*', True))
    expect('the catch-all that refuses',
           devcheck_case('dual_release', patterns), ('*', False))

    with tempfile.TemporaryDirectory(prefix='image_coverage_') as directory:
        repo = pathlib.Path(directory)
        (repo / 'scripts').mkdir()
        (repo / 'CMakeLists.txt').write_text(cmake)
        (repo / 'scripts' / 'devcheck.sh').write_text(devcheck)
        build = repo / 'build'
        status = 'ipv4 10.42.0.65\nbuild rp2350_template(0.1.0+abc 2026-12-02 15:53:53 {}/size Clang-23.1.5)\nend'
        for stamp, image, runs in (('20261201_000000_dual_sanitize', 'dual_sanitize', 3),
                                   ('20261202_000000', 'dual_sanitize', 2),
                                   ('20261203_000000_release_log', 'release_log', 0)):
            record = build / 'soak' / stamp
            record.mkdir(parents=True)
            (record / 'config.json').write_text(json.dumps(
                {'device': {'status': status.format(image)}}))
            (record / 'results.jsonl').write_text(''.join(json.dumps({'kind': kind}) + '\n'
                                                          for kind in ['run'] * runs + ['cycle']))
        (build / 'rtt_log' / 'debug').mkdir(parents=True)
        (build / 'rtt_log' / 'debug' / '2026-11-05T19:13:55.167Z.rttlog').write_text('')
        shown = []

        class Lines:
            def write(self, text):
                shown.append(text)

        never = report(repo, [build], out=Lines())

        def row(image):
            return next((line for line in ''.join(shown).splitlines() if line.startswith(f'  {image} ')), '')

        # release_log's soak record holds no run: it judged nothing. dual_sanitize's two do. The radio images,
        # ghost_release and dual_debug have a case of their own (radio_*, ghost_*, dual_debug): where devcheck would
        # look for their board, no verdict.
        expect('never judged, in order', never,
               ['radio_sanitize', 'sanitize', 'dual_debug', 'dual_release', 'dual_release_log', 'debug',
                'ghost_release', 'radio_coverage', 'radio_release', 'release', 'release_log'])
        expect('a case of its own is no verdict',
               'own case radio_*)' in row('radio_release'), True)
        expect('the soaks of dual_sanitize', '2 soak(s), 5 suite runs, last 20261202_000000' in row('dual_sanitize'),
               True)
        expect('a soak record without a run',
               'no soak record' in row('release_log'), True)
        expect('a printer log is no verdict', ('refused, no case' in row('debug'),
                                               '1 printer logs, last 2026-11-05' in row('debug')), (True, True))

    for line in failures:
        print(f'image_coverage: {line}')
    print(f'image_coverage: {"FAILED" if failures else "ok"}')
    return 1 if failures else 0


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--repo', type=pathlib.Path, default=REPO,
                        help='the repository (default: this one)')
    parser.add_argument('--build', action='append', type=pathlib.Path, metavar='DIR',
                        help='a build tree whose soak records and printer logs count (repeat it; default: build)')
    parser.add_argument('--self-test', action='store_true',
                        help='the readings against made-up files; no tree')
    options = parser.parse_args()
    if options.self_test:
        return self_test()
    builds = [build if build.is_absolute() else options.repo / build
              for build in (options.build or [pathlib.Path('build')])]
    return 0 if report(options.repo, builds) is not None else 2


if __name__ == '__main__':
    sys.exit(main())
