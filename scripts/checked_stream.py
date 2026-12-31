#!/usr/bin/env python3
"""The byte stream the transfer tests check: one table, over and over, from a connection's first byte.

The device's TCP source sends it (src/services/TcpSourceService.hpp has the same generator, and its first bytes as
a compile-time check against the ones asserted below), and the host sends it where the device echoes or digests
what it gets. Two properties make a check of it worth something:

- **The table is 2039 bytes, a prime.** A stream that repeats every N bytes reads the same after a run of N * k bytes
  went missing, came twice or changed places with another one. The stream this replaces repeated every 256 bytes
  (`(i * 31 + 7) & 0xFF`, whatever the length of its table), so a whole queue block of 1024 or 2048 bytes could do
  any of the three unseen. No buffer, block or segment of the device is a multiple of 2039.
- **No shift of the table looks like the table** (xorshift32's top byte; the self-test bounds the longest run any
  shift shares with it), so a displaced stream is wrong within a few bytes of where it was displaced, not somewhere
  in the next 2039.

    python3 checked_stream.py        # the self-test: exit 0, or 1 with a line a failure
"""
import sys

TABLE_LEN = 2039


def make_table():
    """xorshift32 (Marsaglia, "Xorshift RNGs", 2003: the triple 13, 17, 5) from 0x9E3779B9, a state's top byte."""
    state = 0x9E3779B9
    table = bytearray()
    for _ in range(TABLE_LEN):
        state ^= (state << 13) & 0xFFFFFFFF
        state ^= state >> 17
        state ^= (state << 5) & 0xFFFFFFFF
        table.append(state >> 24)
    return bytes(table)


TABLE = make_table()


def slab(count):
    """Enough of the stream that `count` bytes from any offset are one slice of it (see cut)."""
    return TABLE * (2 + count // TABLE_LEN)


def cut(a_slab, offset, count):
    """`count` bytes of the stream from stream offset `offset` on, out of a slab made for at least `count`."""
    start = offset % TABLE_LEN
    return a_slab[start:start + count]


_CHECK_SLAB = slab(65536)


def first_wrong(chunk, offset):
    """Check `chunk` against the stream from stream offset `offset` on.

    Returns the index of the first wrong byte, or -1 if all match.
    """
    global _CHECK_SLAB
    if len(_CHECK_SLAB) < TABLE_LEN + len(chunk):
        _CHECK_SLAB = slab(len(chunk))
    expect = cut(_CHECK_SLAB, offset, len(chunk))
    # bytes against bytes: one memcmp. A download is checked at the rate it arrives, and a check that is slower
    # than the link is what the test then measures (a byte-by-byte loop held it at 200 Mbit/s).
    if bytes(chunk) == expect:
        return -1
    for index, byte in enumerate(chunk):
        if byte != expect[index]:
            return index
    return -1


def self_test():
    failures = []

    def expect(what, got, wanted):
        if got != wanted:
            failures.append(f'{what}: {got}, expected {wanted}')

    # The generator, by its first bytes: src/services/TcpSourceService.hpp asserts the same four at compile time.
    expect('the first bytes of the table', TABLE[:4].hex(), '51e07b01')
    expect('the length of the table', len(TABLE), TABLE_LEN)

    # The stream is the table from its first byte, and goes on with the table's first byte after its last.
    expect('the stream\'s first bytes', cut(slab(8), 0, 8), TABLE[:8])
    expect('the stream across the table\'s end', cut(
        slab(6), TABLE_LEN - 3, 6), TABLE[-3:] + TABLE[:3])
    expect('the stream a table further on', cut(
        slab(8), 5 * TABLE_LEN + 100, 8), TABLE[100:108])

    stream = cut(slab(70000), 0, 70000)
    expect('a clean stream', first_wrong(stream, 0), -1)
    expect('a clean stream read from the middle',
           first_wrong(stream[5000:9000], 5000), -1)

    flipped = bytearray(stream)
    flipped[31337] ^= 0x01
    expect('one bit wrong', first_wrong(bytes(flipped), 0), 31337)

    # A run missing, doubled, or two runs that changed places - of every size a queue or a segment of the device
    # has, and of the 256 the old stream could not see. Each must be wrong where it happens.
    at = 10000
    for run in (256, 1024, 1220, 1440, 1460, 2048, 4096, 8192):
        missing = stream[:at] + stream[at + run:]
        expect(f'a run of {run} missing', first_wrong(missing, 0), at)
        doubled = stream[:at + run] + stream[at:]
        expect(f'a run of {run} twice', first_wrong(doubled, 0), at + run)
        swapped = stream[:at] + stream[at + run:at + 2 * run] + \
            stream[at:at + run] + stream[at + 2 * run:]
        expect(f'two runs of {run} that changed places',
               first_wrong(swapped, 0), at)

    # Read in pieces, as a socket hands it over: the offset is the caller's, and a displacement is found in the
    # piece it happens in.
    missing = stream[:at] + stream[at + 2048:]
    offset = 0
    found = None
    for size in (1, 7, 1460, 2039, 4096, 65536):
        piece = missing[offset:offset + size]
        wrong = first_wrong(piece, offset)
        if wrong >= 0:
            found = offset + wrong
            break
        offset += len(piece)
    expect('a run of 2048 missing, read in pieces', found, at)

    # No shift of the table agrees with the table for long: a displaced stream is wrong at once.
    longest = 0
    doubled_table = TABLE + TABLE
    for shift in range(1, TABLE_LEN):
        run = 0
        for index in range(TABLE_LEN):
            if TABLE[index] == doubled_table[index + shift]:
                run += 1
                longest = max(longest, run)
            else:
                run = 0
    if longest > 3:
        failures.append(
            f'a shift of the table agrees with it over {longest} bytes in a row, expected at most 3')

    for line in failures:
        print(f'checked_stream: {line}')
    print(
        f'checked_stream: {"FAILED" if failures else "ok"} (table of {TABLE_LEN}, longest shared run {longest})')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(self_test())
